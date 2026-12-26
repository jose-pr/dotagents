"""Agent registry: base Agent type + per-agent adapters."""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Optional

from dotagents._fs import write_text_lf
from dotagents._scope import _is_windows


def _is_user_store(dest: "str | os.PathLike[str]") -> bool:
    """True if ``dest`` is the user store as ``resolve_user_store`` defines it
    (``$AGENTS_HOME`` → ``~/.agents``), not the literal home path: a custom
    store must still get user-scope treatment."""
    from dotagents._scope import resolve_user_store

    try:
        return Path(dest).expanduser().resolve() == resolve_user_store().resolve()
    except OSError:
        return False


#: A Claude Code `@path` import: `@` at the start of a line or after
#: whitespace, anywhere on the line (list items and prose included), outside
#: code spans and fenced blocks. Not an email address (no space before `@`).
_IMPORT_RE = re.compile(r"(?<!\S)@(\S+)")
_FENCE_RE = re.compile(r"^\s{0,3}(`{3,}|~{3,})")
_CODE_SPAN_RE = re.compile(r"`+[^`]*`+")
#: Claude Code follows imports at most this many hops deep.
_MAX_IMPORT_DEPTH = 4


def _claude_imports(text: str) -> "list[str]":
    """The `@path` imports in ``text`` the way Claude reads them: fenced
    blocks and backtick code spans are skipped."""
    out: "list[str]" = []
    fence = None
    for line in text.splitlines():
        m = _FENCE_RE.match(line)
        if m:
            marker = m.group(1)
            if fence is None:
                fence = marker[0]
            elif marker[0] == fence:
                fence = None
            continue
        if fence is not None:
            continue
        out.extend(_IMPORT_RE.findall(_CODE_SPAN_RE.sub(" ", line)))
    return out


def _git_tracked_or_unignored(path: Path) -> bool:
    """True when ``path`` sits in a git work tree and git does NOT ignore it --
    a file there is (or will be) committed. False outside a repository."""
    import subprocess

    parent = Path(path).parent
    while not parent.exists() and parent != parent.parent:
        parent = parent.parent
    try:
        inside = subprocess.run(
            ["git", "-C", str(parent), "rev-parse", "--is-inside-work-tree"],
            capture_output=True, text=True,
        )
        if inside.returncode != 0 or inside.stdout.strip() != "true":
            return False
        ignored = subprocess.run(
            ["git", "-C", str(parent), "check-ignore", "-q", "--", str(path)],
            capture_output=True, text=True,
        )
    except OSError:
        return False
    return ignored.returncode == 1


def _deploy_hook_script(root: Path, name: str, *, dry_run: bool, logger, harness: str) -> "Optional[bool]":
    """Copy the packaged hook script ``name`` into ``<root>/hooks/``
    (create-or-refresh: the scripts have no user-editable region). Returns
    whether the deployed copy changed, or None -- with a warning -- when the
    package does not carry the script."""
    import shutil

    from dotagents._resources import BASE_ROOT

    src_script = Path(BASE_ROOT) / "dotagents" / "hooks" / name
    if not src_script.is_file():
        if logger:
            logger.warning("%s hook script missing from package: %s", harness, src_script)
        return None
    dest_script = root / "hooks" / name
    changed = not dest_script.is_file() or dest_script.read_bytes() != src_script.read_bytes()
    if changed and not dry_run:
        dest_script.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(str(src_script), str(dest_script))
    return changed


def _claude_includes(entry_file: Path, seen: "set[Path]", depth: int = 0) -> None:
    """Add ``entry_file`` and every file it ``@``-imports (relative to the
    importing file, ``~`` expanded, at most :data:`_MAX_IMPORT_DEPTH` hops) to
    ``seen``."""
    try:
        resolved = entry_file.expanduser().resolve()
    except OSError:
        return
    if resolved in seen or not resolved.is_file():
        return
    seen.add(resolved)
    if depth >= _MAX_IMPORT_DEPTH:
        return
    try:
        text = resolved.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError):
        return
    for ref_text in _claude_imports(text):
        ref = Path(ref_text).expanduser()
        if not ref.is_absolute():
            ref = resolved.parent / ref
        _claude_includes(ref, seen, depth + 1)


class Agent:
    """Base class for dotagents adapters.

    Identity: each adapter declares its ``harness_id`` (the stable ecosystem
    name, e.g. ``claude-code`` -- NOT the short registry ``name``), ``vendor``
    (provider family), and ``model_source_vars`` (the vendor-native env vars to
    read a running model id from, in precedence order). These feed
    ``stamp_identity`` which emits the standardized ``AGENTS_*``/``AGENT`` vars.
    """

    name: str = ""
    context_files: list[str] = []
    harness_loads: list[str] = []
    detect_env_vars: list[str] = []

    #: Set by `init` (`_apply_base`): the scope it writes for, "user" or
    #: "project", and the project root. None when unknown (an adapter called
    #: directly, `init --dest`): the store is then compared with the user
    #: store's resolution. Adapters decide user-vs-project from this, never by
    #: re-deriving it from `$AGENTS_HOME`.
    scope_level: "Optional[str]" = None
    project_root: "Optional[Path]" = None

    def _user_scope(self, dest: Path) -> bool:
        if self.scope_level is not None:
            return self.scope_level == "user"
        return _is_user_store(dest)

    def _project_dir(self, dest: Path) -> Path:
        if self.project_root is not None:
            return Path(self.project_root).expanduser().resolve()
        return Path(dest).expanduser().resolve().parent

    # --- identity mapping ----------------------------------------------
    harness_id: str = ""
    vendor: str = ""
    model_source_vars: list[str] = []

    def detect_env(self, environ: dict[str, str]) -> bool:
        """Return True if this agent's harness is running based on env vars.

        Default: True if any declared marker var is present. Adapters whose
        markers are prefixes (e.g. Codex's ``CODEX_SANDBOX_*``) override this.
        """
        return any(var in environ for var in self.detect_env_vars)

    def resolve_model(self, environ: dict[str, str]) -> "Optional[str]":
        """Return the running model id from the first populated source var, or None."""
        for var in self.model_source_vars:
            val = environ.get(var)
            if val:
                return val
        return None

    #: The harness's own entry file that `init` adds an ``@<store>/AGENTS.md``
    #: include to, as ``(user scope, project scope)``: the first relative to
    #: the home directory, the second to the project root. Empty = the
    #: harness has no include syntax.
    include_entry: "tuple[str, str]" = ()
    #: What `init` says for a harness that gets nothing from it (it reads the
    #: context through `context --write-agent` or `launch`). Empty = nothing.
    base_config_note: str = ""
    #: Why a project entry file carrying the include should stay uncommitted.
    _INCLUDE_NOT_IGNORED = (
        "%s is not gitignored: its include names this machine's .agents/, which is "
        "never committed -- keep the file out of commits (or add it to .gitignore)"
    )

    def _include_file(self, dest: Path) -> "Optional[Path]":
        """The entry file :meth:`write_base_config` includes the store from,
        or None (:attr:`include_entry`)."""
        if not self.include_entry:
            return None
        user, project = self.include_entry
        if self._user_scope(dest):
            return Path.home() / user
        return self._project_dir(dest) / project

    def _include_line(self, dest: Path, entry_file: Path) -> str:
        """The ``@path`` line that makes ``entry_file`` load ``<dest>/AGENTS.md``."""
        return "@" + (Path(dest).expanduser().resolve() / "AGENTS.md").as_posix()

    def write_base_config(self, dest: Path, *, dry_run: bool, logger) -> None:
        """This harness's last mile to the store's AGENTS.md, which `init`
        writes itself: an ``@`` include in the harness's own entry file
        (:attr:`include_entry`), appended as a managed block and skipped when
        the line is already there by hand; else just
        :attr:`base_config_note`."""
        entry = self._include_file(dest)
        if entry is None:
            if logger and self.base_config_note:
                logger.info("%s: %s", self.name, self.base_config_note)
            return
        from dotagents._merge import merge_include_line

        branch = merge_include_line(entry, self._include_line(dest, entry), dry_run=dry_run)
        if logger:
            logger.info("%s: %s (include)", branch, entry)
        if not self._user_scope(dest) and logger and _git_tracked_or_unignored(entry):
            logger.warning(self._INCLUDE_NOT_IGNORED, entry)

    #: The platform gate for Windows-only behaviour, as a seam: tests patch it
    #: on the adapter class (`os.name` cannot be patched -- `pathlib.Path()`
    #: dispatches on it).
    _is_windows = staticmethod(_is_windows)

    #: The harness's own instruction file, relative to the PROJECT ROOT, that
    #: `write_context` merges the assembled context into (as a managed
    #: `dotagents:context` block, never a raw overwrite). Empty = no such file.
    context_target: str = ""

    def write_context(self, project_root: Path, effective_context: str, *, dry_run: bool, logger) -> None:
        """Merge the assembled context into this harness's own instruction file
        under ``project_root`` (:attr:`context_target`), as a managed block.

        ``project_root`` is the project, NOT the store: a store's ``AGENTS.md``
        is a context SOURCE and writing there would re-inline the previous
        run's output. Prefer the SessionStart hook where the harness has one;
        this is the static alternative for a harness without hooks."""
        if not self.context_target:
            if logger:
                logger.info("%s: no native context file to write", self.name)
            return
        from dotagents._merge import merge_context_block

        target = Path(project_root) / self.context_target
        branch = merge_context_block(target, effective_context, dry_run=dry_run)
        if logger:
            logger.info("%s: %s", "would write" if dry_run else branch, target)

    def loaded_paths(self, project_root: Path) -> "list[Path]":
        """Resolved paths this harness loads by itself, so ``context`` never
        double-sends them. The static :attr:`harness_loads` entries: ``~/`` and
        ``/`` forms are absolute, anything else is relative to ``project_root``.
        A harness with an include mechanism overrides this to report what its
        entry files actually include on this machine."""
        out: "list[Path]" = []
        for hl in self.harness_loads:
            try:
                if hl.startswith("~/") or hl.startswith("/"):
                    out.append(Path(hl).expanduser().resolve())
                else:
                    out.append((Path(project_root) / hl).resolve())
            except OSError:
                pass
        return out

    def wire_hooks(
        self, dest: Path, *, dry_run: bool, logger, config_root: "Optional[Path]" = None
    ) -> None:
        """Wire up hooks in the agent's settings, if this adapter supports it.

        A no-op on the base class: the hook schema is harness-specific, so only
        adapters with a *verified* schema override this. `config_root` overrides
        the agent's own config dir (e.g. `~/.claude`) and exists so tests can
        redirect writes away from the real one.
        """
        pass

    def wire_overlay_hooks(
        self, dest: Path, *, dry_run: bool, logger, config_root: "Optional[Path]" = None
    ) -> None:
        """Wire the harness's own hooks to `dotagents hook` for the overlay hooks the overlays
        installed in the store ``dest`` declare (and unwire them when none does). A no-op on the
        base class: only a harness with a verified hook schema overrides it."""
        pass

    def skills_wired(self, dest: Path) -> bool:
        """True when this harness's config dir already carries dotagents'
        wiring for the store ``dest`` -- so ``overlays add``/``sync``/``remove``
        keep its skills dir current (:meth:`link_skills`) without an ``init``.
        False on the base class: nothing to keep current."""
        return False

    def link_skills(
        self, dest: Path, *, dry_run: bool, logger, config_root: "Optional[Path]" = None
    ) -> None:
        """Link ``<dest>/skills/<name>`` into the harness's OWN skills dir, and
        prune what a removed skill left there. A no-op on the base class: only
        a harness that reads a skills dir of its own overrides it."""
        pass

    def detect(self, root: Path) -> bool:
        """Return True if this agent's config is present in the given root."""
        return any((root / f).exists() for f in self.context_files)

    #: The harness's command-line program, for ``dotagents launch``: a bare
    #: name resolved on the PATH the launch exports. Empty = no CLI dotagents
    #: knows how to start (an IDE-only harness); ``launch --command`` overrides.
    launch_command: str = ""

    def launch_context_args(self, context_file: Path) -> "Optional[list[str]]":
        """Argv that hands ``context_file`` (the assembled context, markdown) to
        a fresh session as text APPENDED to the harness's own system prompt.

        ``None`` = the harness has no append mechanism, and ``launch`` falls
        back to :meth:`write_context` (the managed block in
        :attr:`context_target`, which the harness loads by itself). Only a
        documented append flag earns an override: Codex's
        ``model_instructions_file`` and Gemini's ``GEMINI_SYSTEM_MD`` REPLACE
        the built-in prompt, which is not the same thing and is documented to
        degrade the harness."""
        return None


class ClaudeAgent(Agent):
    name = "claude"
    context_files = ["CLAUDE.md"]
    # What Claude Code loads by itself is resolved live by `loaded_paths`, never
    # assumed statically: whatever its entry files `@`-include (the store's
    # AGENTS.md only if an include points at it), and a directory's AGENTS.md
    # only while no CLAUDE file is in play at or above it -- Claude reads
    # AGENTS.md as a FALLBACK (`claude-md-or-agents-md`), and a project-scope
    # `init` creates `.claude/CLAUDE.md`, after which a static "AGENTS.md" here
    # dropped a committed root AGENTS.md from every session.
    harness_loads: "list[str]" = []
    #: Files whose presence at or above a directory stops Claude reading that
    #: directory's AGENTS.md (the user-level `~/.claude/CLAUDE.md` does not).
    _CLAUDE_FILES = ("CLAUDE.md", "CLAUDE.local.md", ".claude/CLAUDE.md")
    #: Seam for tests: stop the upward walk here (None = the filesystem root).
    _walk_stop: "Optional[Path]" = None
    #: Claude Code's entry files, relative to the project root (`~/`-prefixed =
    #: the user-level one). `@path` lines in any of them are includes.
    ENTRY_FILES = ("CLAUDE.md", "CLAUDE.local.md", ".claude/CLAUDE.md")
    context_target = ".claude/CLAUDE.md"
    # Documented markers (code.claude.com/docs/en/env-vars): CLAUDECODE=1 plus the
    # CLAUDE_CODE_* family (CLAUDE_CODE_ENTRYPOINT, ...).
    detect_env_vars = ["CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT"]
    harness_id = "claude-code"
    vendor = "anthropic"
    model_source_vars = ["ANTHROPIC_MODEL"]
    launch_command = "claude"

    def launch_context_args(self, context_file: Path) -> "Optional[list[str]]":
        # The file form, not `--append-system-prompt <text>`: the text is
        # multi-line markdown, and on Windows `claude` is an npm `.cmd` shim
        # that cmd.exe re-parses -- a newline inside an argument ends the
        # command there. Both flags work in interactive and -p mode
        # (code.claude.com/docs/en/cli-reference, system prompt flags).
        return ["--append-system-prompt-file", str(context_file)]

    @staticmethod
    def _user_config_dir() -> Path:
        """Claude Code's user config dir: ``$CLAUDE_CONFIG_DIR`` when set, else
        ``~/.claude`` -- settings, user memory and skills all live there."""
        return Path(os.environ.get("CLAUDE_CONFIG_DIR") or (Path.home() / ".claude")).expanduser()

    def loaded_paths(self, project_root: Path) -> "list[Path]":
        seen: "set[Path]" = set()
        _claude_includes(self._user_config_dir() / "CLAUDE.md", seen)
        # The project root's entry files and every ancestor's: Claude walks up.
        try:
            chain = [Path(project_root).resolve(), *Path(project_root).resolve().parents]
        except OSError:
            chain = [Path(project_root)]
        if self._walk_stop is not None:
            stop = Path(self._walk_stop).resolve()
            chain = [d for d in chain if d == stop or stop in d.parents]
        user_dir = self._user_config_dir().resolve()
        for d in chain:
            for entry in self.ENTRY_FILES:
                if (d / entry).resolve() == user_dir / "CLAUDE.md":
                    continue
                _claude_includes(d / entry, seen)
        seen.update(self._fallback_agents_md(Path(project_root)))
        return super().loaded_paths(project_root) + sorted(seen)

    def _fallback_agents_md(self, project_root: Path) -> "list[Path]":
        """The AGENTS.md files Claude reads by itself: the project root's and
        each ancestor's, each only while no CLAUDE file exists at or above it."""
        try:
            home = Path.home().resolve()
            chain = [project_root.resolve(), *project_root.resolve().parents]
        except OSError:
            return []
        if self._walk_stop is not None:
            stop = Path(self._walk_stop).resolve()
            chain = [d for d in chain if d == stop or stop in d.parents]

        def has_claude(d: Path) -> bool:
            for name in self._CLAUDE_FILES:
                if d == home and name == ".claude/CLAUDE.md":
                    continue  # the user-level file, not a project one
                if (d / name).is_file():
                    return True
            return False

        claude_at = [has_claude(d) for d in chain]
        out = []
        for i, d in enumerate(chain):
            if not any(claude_at[i:]) and (d / "AGENTS.md").is_file():
                out.append(d / "AGENTS.md")
        return out

    def _config_root(self, dest: Path) -> Path:
        """Claude's user config dir (`$CLAUDE_CONFIG_DIR`, else `~/.claude`)
        for the user scope, `<project>/.claude` for a project."""
        if self._user_scope(dest):
            return self._user_config_dir()
        return self._project_dir(dest) / ".claude"

    def _include_line(self, dest: Path, entry_file: Path) -> str:
        """The `@path` line that makes `entry_file` load `<dest>/AGENTS.md`:
        relative when the store sits beside the config dir (`@../.agents/AGENTS.md`
        -- the store stays relocatable), absolute otherwise."""
        target = Path(dest).expanduser().resolve() / "AGENTS.md"
        try:
            rel = Path(os.path.relpath(target, entry_file.parent))
        except ValueError:  # different drives
            rel = None
        if rel is not None and rel.parts.count("..") <= 1:
            return "@" + rel.as_posix()
        return "@" + target.as_posix()

    def _include_file(self, dest: Path) -> "Optional[Path]":
        # The last mile: Claude Code reads `<config>/CLAUDE.md` (user scope,
        # `$CLAUDE_CONFIG_DIR` honoured) or `<project>/.claude/CLAUDE.md`
        # (project scope), never a `<store>/CLAUDE.md`. Without this include
        # the store's AGENTS.md reaches no session at all.
        return self._config_root(dest) / "CLAUDE.md"

    # --- skills --------------------------------------------------------

    def skills_wired(self, dest: Path) -> bool:
        """Claude is wired for ``dest`` when its entry file (``CLAUDE.md`` in
        :meth:`_config_root`) includes the store's AGENTS.md, or its skills
        dir already holds skills linked from this store."""
        from dotagents import _skills

        root = self._config_root(dest)
        if _skills.linked_names(Path(dest) / "skills", root / "skills"):
            return True
        seen: "set[Path]" = set()
        _claude_includes(root / "CLAUDE.md", seen)
        try:
            return (Path(dest).expanduser().resolve() / "AGENTS.md") in seen
        except OSError:
            return False

    def link_skills(
        self, dest: Path, *, dry_run: bool, logger, config_root: "Optional[Path]" = None
    ) -> None:
        """The skills last mile: publishing into `<scope>/skills/` only helps
        if Claude reads that dir, and it never does. So each skill is linked
        PER SKILL into `<config>/skills/<name>` (a user's own skills there are
        never a conflict): a symlink, else (Windows) a junction, else a copy.
        Ownership is recorded beside them, so a stale copy is refreshed and a
        skill the store no longer has is removed; a same-named skill the user
        placed or edited is left alone, with a warning (see
        :func:`dotagents._skills.link_skills_into`)."""
        from dotagents import _skills

        root = Path(config_root) if config_root else self._config_root(dest)
        shared_skills = Path(dest) / "skills"
        target = root / "skills"
        has_skills = shared_skills.is_dir() and any(
            d.is_dir() and not d.name.startswith(".") for d in shared_skills.iterdir()
        )
        if not has_skills and not _skills.linked_names(shared_skills, target) and not target.is_dir():
            if logger:
                logger.info("no skills to link (%s has none)", shared_skills)
            return
        result = _skills.link_skills_into(shared_skills, target, dry_run=dry_run, logger=logger,
                                          exclude=_skills.harness_excluded(Path(dest), self.harness_id))
        if result.copied and logger:
            logger.warning(
                "skill(s) %s were COPIED, not linked (no symlink or junction support "
                "here): a copy is a snapshot -- `dotagents init` and `overlays sync` "
                "refresh it while it is unedited", ", ".join(result.copied),
            )
        # A project's `.claude/` is often committed: links/copies there point
        # teammates at a `.agents/` that never is (the include gets the same care).
        if config_root is None and not self._user_scope(dest) and logger and result.owned:
            exposed = [n for n in result.owned if _git_tracked_or_unignored(target / n)]
            if exposed:
                logger.warning(
                    "%s is not gitignored: skill(s) %s there come from .agents/, which is "
                    "never committed -- keep them out of commits (or add %s to .gitignore)",
                    target, ", ".join(exposed), target,
                )

    # --- hooks ---------------------------------------------------------
    #
    # SessionStart does two things, in one `type: command` hook (SessionStart
    # supports only command/mcp_tool hooks, and env must run before context):
    #
    # 1. `dotagents env --diff` output goes into $CLAUDE_ENV_FILE
    #    (code.claude.com/docs/en/env-vars + hooks.md "Persist environment
    #    variables"): Claude sources that file before each Bash command. It is
    #    set only inside SessionStart/Setup/CwdChanged/FileChanged hook
    #    processes, never in the session's own environment.
    #      * `--into`, not `>>`: the block a previous run wrote is REPLACED
    #        and anything else in the file (another hook's lines) is kept.
    #        SessionStart re-runs on resume, compact and clear; appending
    #        grew the file by the whole env each time, and Claude Code inlines
    #        it into every Bash command's `bash -c` argument, which Git for
    #        Windows' bash truncates at about 8 KB -- every Bash call then
    #        failed with an unterminated quote. PATH is written relative to
    #        the shell's own ($PATH), which keeps the block small.
    #      * Guard on non-empty (`[ -n "$CLAUDE_ENV_FILE" ]`) -- when unset,
    #        `--into ""` has nowhere to write.
    #
    # 2. `dotagents context`: Claude injects a SessionStart hook's stdout into
    #    the session context.
    #
    # The PATH prefix makes the hook self-sufficient: `init` populates
    # `<scope>/bin/`, so the hook finds `dotagents` with no global install and
    # no PATH edit. Project scope comes first so a project's own wrapper wins.
    # The store is `$AGENTS_HOME` when set, `~/.agents` otherwise -- the chain
    # `resolve_user_store` walks. The project entry is ABSOLUTE (`$PWD`, the
    # project dir a hook runs in): `dotagents env` re-emits this PATH into the
    # session, and a relative `.agents/bin` there resolved against whatever
    # directory a later command ran in. `$PWD`, not `$CLAUDE_PROJECT_DIR`: that
    # is a `C:\...` path on Windows, and its colon would split a bash PATH.
    #
    # The wrapper is invoked BY PATH (project's, else the store's, else
    # `dotagents` on PATH), never by splicing its dir into PATH: a Windows
    # `C:/...` AGENTS_HOME split that PATH at the drive colon and the store's
    # bin never got on it (a .pyz install then had no `dotagents` at all).
    _HOOK_DOTAGENTS = (
        'd="${AGENTS_HOME:-$HOME/.agents}/bin/dotagents"; '
        '[ -f "$d" ] || exit 0; '
    )
    SESSION_START_COMMAND = (
        _HOOK_DOTAGENTS
        + 'if [ -n "$CLAUDE_ENV_FILE" ]; then '
        '"$d" env --diff --format export --into "$CLAUDE_ENV_FILE"; '
        "fi; "
        '"$d" context'
    )
    # On `cd` into another project: re-pin AGENTS_PROJECT_ROOT for the rest of
    # the session (the SessionStart pin is only-if-unset). It prints nothing:
    # Claude Code gives the model neither this event's stdout nor its
    # `additionalContext`. `pwd -W` is Git Bash's Windows-native form
    # (`C:/...`) -- a `/c/...` MSYS path would be misread by the Windows Python
    # that runs `dotagents`; elsewhere `pwd -W` fails and plain `pwd` is used.
    # `%q` quotes the path for the bash that sources the file: a `'` in a
    # directory name used to leave an unterminated quote that broke every
    # later source of $CLAUDE_ENV_FILE (and a crafted name ran commands).
    # The file keeps ONE pin, the latest: an earlier `export
    # AGENTS_PROJECT_ROOT=` line is dropped and every other line (another
    # hook's) kept. Appending grew the file by a line per `cd`, and Claude Code
    # inlines it into every Bash command (see SESSION_START_COMMAND). Pure bash,
    # 3.2-compatible (macOS): no mapfile, no external command, so a `cd` stays
    # instant.
    CWD_CHANGED_COMMAND = (
        'if [ -n "$CLAUDE_ENV_FILE" ] && [ -d .agents ]; then '
        "kept=(); "
        'if [ -f "$CLAUDE_ENV_FILE" ]; then '
        'while IFS= read -r line || [ -n "$line" ]; do '
        'case "$line" in "export AGENTS_PROJECT_ROOT="*) ;; *) kept+=("$line") ;; esac; '
        'done < "$CLAUDE_ENV_FILE"; fi; '
        '{ for line in ${kept[@]+"${kept[@]}"}; do printf \'%s\\n\' "$line"; done; '
        "printf 'export AGENTS_PROJECT_ROOT=%q\\n' \"$(pwd -W 2>/dev/null || pwd)\"; "
        '} > "$CLAUDE_ENV_FILE"; fi'
    )
    CWD_CHANGED_STATUS = "Pinning the project"
    #: The label (and, with " (PowerShell)", the second handler) of earlier releases, removed by `init`.
    _OLD_CWD_CHANGED_STATUS = "Checking for AGENTS.md"

    # Windows without Git Bash: hooks.md's `shell` field "defaults to bash, or
    # to powershell on Windows when Git Bash isn't installed", so the bash
    # commands above would be fed to PowerShell and fail to parse. Hence a
    # SECOND SessionStart handler with explicit `shell: "powershell"` and
    # PowerShell-native syntax. Every handler in a matched group runs, so the
    # PowerShell variant SELECTS ITSELF: it runs only when Claude Code would
    # find no Git Bash, or a box with both would inject the context twice.
    #
    # The PowerShell variant is CONTEXT-ONLY: Claude Code sets no
    # `$CLAUDE_ENV_FILE` for a `shell: "powershell"` hook. The PowerShell env
    # gap is covered separately by PRETOOLUSE_POWERSHELL_COMMAND below, which
    # works with or without Git Bash present.
    #
    # The store is `$env:AGENTS_HOME` when set, `$HOME\.agents` otherwise, and
    # the project's own `.agents\bin` wins when present -- the same resolution
    # as the bash variant's.
    # The gate mirrors Claude Code's own Git Bash detection (it never looks for
    # `bash` on PATH): $CLAUDE_CODE_GIT_BASH_PATH, the Program Files installs,
    # or `git` on PATH with `..\..\bin\bash.exe` beside it. `Get-Command bash`
    # missed a default Git install (only `Git\cmd` on PATH) -- both handlers ran
    # -- and found the WSL `bash.exe` stub on a box with no Git Bash.
    _PS_NO_BASH = (
        r'$gb = [bool]($env:CLAUDE_CODE_GIT_BASH_PATH -and (Test-Path $env:CLAUDE_CODE_GIT_BASH_PATH)); '
        r'if (-not $gb) { $gb = (Test-Path "$env:ProgramFiles\Git\bin\bash.exe") -or (Test-Path "${env:ProgramFiles(x86)}\Git\bin\bash.exe") }; '
        r'if (-not $gb) { $g = (Get-Command git -ErrorAction SilentlyContinue).Source; '
        r'if ($g) { $gb = Test-Path (Join-Path (Split-Path (Split-Path $g)) "bin\bash.exe") } }; '
        r'if (-not $gb) { '
    )
    _PS_STORE = r'$(if ($env:AGENTS_HOME) { $env:AGENTS_HOME } else { "$HOME\.agents" })'
    # The store's wrapper, never one found on PATH (PATH may lead with the project's own
    # `.agents\bin`), and nothing when the store has none.
    _PS_DOTAGENTS = (
        r'$d = if (Test-Path "' + _PS_STORE + r'\bin\dotagents.cmd") { "' + _PS_STORE + r'\bin\dotagents.cmd" } '
        r'else { $null }'
    )
    SESSION_START_COMMAND_POWERSHELL = _PS_NO_BASH + _PS_DOTAGENTS + r'; if ($d) { & $d context } }'

    # PowerShell tool gap (Windows only): Claude Code gives a PowerShell tool
    # call the variables of $CLAUDE_ENV_FILE only when every line there is a
    # plain assignment, and none whose value holds `/` or `\`. The SessionStart
    # block extends PATH from the shell's own, so a PowerShell call gets nothing.
    # Closed via a PreToolUse hook (no matcher -- fires for every tool) that,
    # for a PowerShell call specifically, prepends a guarded env-loader to that
    # call's OWN command via `updatedInput`. It states no `permissionDecision`:
    # "allow" would run what the permission system would have asked about.
    #
    # INLINE `-Command`, deliberately NOT a `.ps1` file: a `.ps1` is subject to
    # PowerShell's script execution policy (AllSigned, or a locked-down
    # MachinePolicy/UserPolicy that overrides Claude Code's own
    # `-ExecutionPolicy Bypass`), and dotagents has no signing certificate. An
    # inline `-Command` string is not subject to the policy, and with no
    # nested spawn the hook process's piped stdin is read directly.
    #
    # A single `;`-joined statement chain so it fits in one settings.json hook
    # command, like the Bash hooks above.
    #
    # `env --diff`, not the full env: each PowerShell tool call is its own
    # process (the AGENTS_RUNTIME_SET guard never survives to the next call),
    # so the loader runs on EVERY call; the change set is all it needs. And
    # `--cache`: while the env, cwd and env/lib files are unchanged, `env`
    # replays its previous output instead of re-running every env file (one
    # child process each). The store is `$env:AGENTS_HOME` when set.
    #
    # The loader CAPTURES `env`'s output (`| Invoke-Expression`), and PowerShell
    # decodes captured native output with [Console]::OutputEncoding -- the OEM
    # code page -- so a non-ASCII value arrived as mojibake; it switches to
    # UTF-8 around the call. (Uncaptured output, as in the SessionStart
    # handler, passes through as bytes and needs nothing.)
    #
    # Every literal `\` below MUST be in a raw string (or doubled): a bare `\b`
    # in a normal Python string literal silently becomes a backspace (\x08),
    # corrupting the emitted `\.agents\bin\...` path invisibly.
    PRETOOLUSE_POWERSHELL_COMMAND = (
        r'$h = [Console]::In.ReadToEnd() | ConvertFrom-Json; '
        r'if ($h.tool_name -eq "PowerShell" -and -not $env:AGENTS_RUNTIME_SET -and $h.tool_input.command) { '
        r'$p = '
        r"""'if (-not $env:AGENTS_RUNTIME_SET) { $env:AGENTS_RUNTIME_SET = "1"; $s = if ($env:AGENTS_HOME) { $env:AGENTS_HOME } else { "$HOME\.agents" }; $c = "$s\bin\dotagents.cmd"; if (-not (Test-Path $c)) { $c = (Get-Command dotagents -ErrorAction SilentlyContinue).Source }; if ($c) { $oe = [Console]::OutputEncoding; [Console]::OutputEncoding = [Text.UTF8Encoding]::new($false); try { & $c env --diff --format powershell --cache 2>$null | Invoke-Expression } finally { [Console]::OutputEncoding = $oe } } }; '; """
        r'$u = $h.tool_input.PSObject.Copy(); '
        r'$u.command = $p + $h.tool_input.command; '
        r'@{hookSpecificOutput=@{hookEventName="PreToolUse";updatedInput=$u}} | ConvertTo-Json -Depth 10 -Compress '
        r'}'
    )

    def wire_hooks(
        self,
        dest: Path,
        *,
        dry_run: bool,
        logger,
        config_root: "Optional[Path]" = None,
    ) -> None:
        """Link the shared skills dir into `~/.claude` and merge our two hooks.

        Additive and idempotent: unrelated settings keys and foreign hooks survive,
        and a second run writes nothing.
        """
        from dotagents import _hooks

        # Scope-aware, like the rest of dotagents: a project-scope `init` must not
        # silently edit the user's GLOBAL settings. `dest` is `<scope>/.agents`, so
        # its parent is the project root in project scope; the user store is
        # whatever `resolve_user_store` says (`$AGENTS_HOME`), not literally
        # `~/.agents`.
        is_user_scope = self._user_scope(dest)
        if config_root:
            root = Path(config_root)
            is_user_scope = False
        else:
            root = self._config_root(dest)

        # 1. Skills last mile (`link_skills`; `overlays add/sync/remove` call it too).
        self.link_skills(dest, dry_run=dry_run, logger=logger, config_root=config_root)
        self.wire_overlay_hooks(dest, dry_run=dry_run, logger=logger, config_root=config_root)

        # 2. Hooks. In a project, write `settings.local.json` -- the gitignored
        # personal file. `settings.json` there is checked into source control, and
        # these hooks carry machine-specific paths that must never be committed.
        settings_path = root / (
            "settings.json" if is_user_scope else "settings.local.json"
        )
        settings = _hooks.load_settings(settings_path)
        hooks = settings.get("hooks")
        if not isinstance(hooks, dict):
            hooks = {}
        changed = False

        # Per event, a bash-syntax handler -- and for SessionStart on WINDOWS a
        # second, PowerShell-native one (`shell: powershell`) that selects itself
        # only when `bash` is absent (see the constants above). On POSIX Claude
        # Code runs a `shell: powershell` entry through bash regardless, so the
        # gate is the OS, never "is pwsh installed". A PowerShell entry that is
        # not wanted is RETRACTED, so an existing install converges on the next
        # `init`.
        # Each `merge_hook`/`remove_hook` is keyed by its own `status_message`,
        # so the variants never collide with each other's identity.
        windows = self._is_windows()
        events = (
            ("SessionStart", hooks.get("SessionStart"), self.SESSION_START_COMMAND,
             self.SESSION_START_COMMAND_POWERSHELL, "Loading agent context"),
            ("CwdChanged", hooks.get("CwdChanged"), self.CWD_CHANGED_COMMAND,
             None, self.CWD_CHANGED_STATUS),
        )
        for event, existing, bash_command, ps_command, status in events:
            if event == "CwdChanged":
                for old in (self._OLD_CWD_CHANGED_STATUS, self._OLD_CWD_CHANGED_STATUS + " (PowerShell)"):
                    existing, c = _hooks.remove_hook(existing, old)
                    changed |= c
            entries, c = _hooks.merge_hook(existing, bash_command, status_message=status)
            changed |= c
            if windows and ps_command:
                entries, c = _hooks.merge_hook(
                    entries, ps_command, status_message=status + " (PowerShell)", shell="powershell",
                )
            else:
                entries, c = _hooks.remove_hook(entries, status + " (PowerShell)")
            changed |= c
            hooks[event] = entries

        if windows and self.powershell_env_hook:
            changed |= self._wire_powershell_pretooluse(hooks)
        else:
            pretooluse, c = _hooks.remove_hook(hooks.get("PreToolUse"), self.PRETOOLUSE_STATUS)
            if c:
                changed = True
                if pretooluse:
                    hooks["PreToolUse"] = pretooluse
                else:
                    hooks.pop("PreToolUse", None)

        if not changed:
            if logger:
                logger.info("hooks already wired: %s", settings_path)
            return

        settings["hooks"] = hooks
        wired = "SessionStart + CwdChanged" + (
            " + PreToolUse" if windows and self.powershell_env_hook else ""
        )
        if dry_run:
            if logger:
                logger.info("would wire %s hooks: %s", wired, settings_path)
            return
        _hooks.write_settings(settings_path, settings)
        if logger:
            logger.info("wired %s hooks: %s", wired, settings_path)

    #: Identity (statusMessage) of the PowerShell PreToolUse env-loader entry.
    PRETOOLUSE_STATUS = "Checking PowerShell env"
    #: Opt-in (`init --powershell-env-hook`): the loader states no permission
    #: decision, and Claude Code judges the rewritten command, so a PowerShell
    #: call asks unless the tool as a whole is allowed: a narrow allow rule or
    #: a read-only command no longer matches once the loader leads it.
    #: Off, `init` removes an entry an earlier release wired.
    powershell_env_hook: bool = False

    def _wire_powershell_pretooluse(self, hooks: dict) -> bool:
        """Windows only. Merges a no-matcher `PreToolUse` entry running
        `PRETOOLUSE_POWERSHELL_COMMAND` inline. Returns whether anything changed.

        `shell="powershell"` makes Claude Code spawn PowerShell directly for
        this hook's `command`, so the string is passed as-is with no outer-shell
        quoting layer (it contains both `"` and `'`). No file is written, so
        there is nothing to gate on `dry_run`.
        """
        from dotagents import _hooks

        # `matcher: "PowerShell"`: without it the hook spawned powershell.exe
        # before EVERY tool call (Read, Edit, Grep, ...) just to exit.
        pretooluse, pt_hook_changed = _hooks.merge_hook(
            hooks.get("PreToolUse"),
            self.PRETOOLUSE_POWERSHELL_COMMAND,
            matcher="PowerShell",
            status_message=self.PRETOOLUSE_STATUS,
            shell="powershell",
        )
        hooks["PreToolUse"] = pretooluse

        return pt_hook_changed


    def wire_overlay_hooks(
        self, dest: Path, *, dry_run: bool, logger, config_root: "Optional[Path]" = None
    ) -> None:
        """One entry per Claude Code event an installed overlay has a hook for, each running the
        forwarder (`overlay_hook.py`), which runs `dotagents hook`. A user store writes
        `settings.json`, a project's `settings.local.json`, as :meth:`wire_hooks` does. Entries for
        events no overlay uses any longer are retracted.

        The forwarder and its record live in the **user's** Claude config directory only, whatever
        the store: a project's own files are the agent's to write, and what an entry runs must not
        be among them. The entry text names the interpreter that ran this step, runs it isolated
        (`-I`: no working directory, no `PYTHON*` variables) and holds nothing that changes with the
        overlays (a guard is in the record)."""
        import sys

        from dotagents import _hooks, _overlay_hooks
        from dotagents._scope import resolve_user_store

        is_user_scope = self._user_scope(dest) and not config_root
        root = Path(config_root) if config_root else self._config_root(dest)
        settings_path = root / ("settings.json" if is_user_scope else "settings.local.json")
        forwarder_dir = Path(config_root) if config_root else self._user_config_dir()
        user_store = Path(dest) if self._user_scope(dest) else resolve_user_store()
        harness = _overlay_hooks.CLAUDE
        wanted = _overlay_hooks.wanted_events(dest, harness)
        token = _overlay_hooks.level_token(dest, user_store)
        if not wanted and not settings_path.is_file():
            return
        settings = _hooks.load_settings(settings_path)
        hooks = settings.get("hooks")
        if not isinstance(hooks, dict):
            hooks = {}
        script_changed = False
        if wanted:
            script_changed = bool(_deploy_hook_script(forwarder_dir, _overlay_hooks.FORWARDER, dry_run=dry_run,
                                                      logger=logger, harness="Claude Code"))
            record = _overlay_hooks.forwarder_record(user_store, [e for e, guard in wanted.items() if guard])
            if not dry_run:
                script_changed |= _overlay_hooks.write_record(forwarder_dir, token, record)
        elif not dry_run:
            _overlay_hooks.remove_record(forwarder_dir, token)
        script = (forwarder_dir / "hooks" / _overlay_hooks.FORWARDER).resolve()
        python = Path(os.path.abspath(sys.executable))
        timeout = _overlay_hooks.entry_timeout(user_store)
        windows = self._is_windows()
        changed = False
        for event, native in harness.native.items():
            status = _overlay_hooks.STATUS_PREFIX + native
            existing = hooks.get(native)
            if event not in wanted:
                for label in (status, status + " (PowerShell)"):
                    existing, c = _hooks.remove_hook(existing, label)
                    changed |= c
                if existing:
                    hooks[native] = existing
                else:
                    hooks.pop(native, None)
                continue
            args = " ".join([harness.id, event, token])
            bash = "%s -I %s %s" % (_overlay_hooks.sh_quote(python.as_posix()),
                                    _overlay_hooks.sh_quote(script.as_posix()), args)
            matcher = _overlay_hooks.tool_matcher(dest, harness, event)
            entries, c = _hooks.merge_hook(existing, bash, status_message=status, timeout=timeout,
                                           matcher=matcher)
            changed |= c
            if windows:
                # Windows without Git Bash: the same program under PowerShell, selecting
                # itself as the context handlers above do.
                power = self._PS_NO_BASH + "& %s -I %s %s }" % (_overlay_hooks.ps_quote(str(python)),
                                                              _overlay_hooks.ps_quote(str(script)), args)
                entries, c = _hooks.merge_hook(entries, power, status_message=status + " (PowerShell)",
                                               shell="powershell", timeout=timeout, matcher=matcher)
            else:
                entries, c = _hooks.remove_hook(entries, status + " (PowerShell)")
            changed |= c
            hooks[native] = entries
        if not (changed or script_changed):
            return
        if dry_run:
            if logger:
                logger.info("would wire overlay hooks (%s): %s", ", ".join(sorted(wanted)) or "none", settings_path)
            return
        settings["hooks"] = hooks
        _hooks.write_settings(settings_path, settings)
        if logger:
            logger.info("wired overlay hooks (%s): %s", ", ".join(sorted(wanted)) or "none", settings_path)


class GeminiAgent(Agent):
    name = "gemini"
    context_files = ["GEMINI.md"]
    harness_loads = ["GEMINI.md"]
    context_target = "GEMINI.md"
    # Documented marker: GEMINI_CLI=1, set by Gemini CLI in every child process
    # it spawns (google-gemini.github.io/gemini-cli, run_shell_command docs).
    # GEMINI_API_KEY is a credential, not a marker.
    detect_env_vars = ["GEMINI_CLI"]
    harness_id = "gemini-cli"
    launch_command = "gemini"
    vendor = "google"
    model_source_vars = ["GEMINI_MODEL"]
    # Gemini CLI resolves `@path` imports in GEMINI.md.
    include_entry = (".gemini/GEMINI.md", "GEMINI.md")

class AntigravityAgent(Agent):
    name = "antigravity"
    # Documented convention (antigravity.google/docs/rules-workflows): a
    # project-level rules FOLDER, ".agents/rules/", not a single root file.
    # `write_context` places dotagents' own file inside that folder.
    context_files = [".agents/rules/dotagents.md"]
    # Global rules load from "~/.gemini/GEMINI.md", shared with GeminiAgent's
    # own file, and from the config dir's AGENTS.md, which the docs leave out.
    GLOBAL_RULES = ".gemini/config/AGENTS.md"
    harness_loads = ["~/" + GLOBAL_RULES, "~/.gemini/GEMINI.md", ".agents/rules/dotagents.md"]
    # The rules-folder file is OURS (nothing else writes it), so the whole file
    # is the managed block -- `merge_context_block` creates/refreshes it.
    context_target = ".agents/rules/dotagents.md"
    # No env-var detection marker is documented (hooks, rules-workflows,
    # getting-started, plugins pages), so none is guessed: `detect_env` always
    # returns False and Antigravity is explicit-`--agents antigravity`-only
    # (writes touching an agent's own config must be asked for, D87/D90).
    detect_env_vars = []
    harness_id = "antigravity"
    vendor = "google"
    # No documented model-source env var either; left empty rather than
    # guessed (GEMINI_MODEL is GeminiAgent's, a different product's var).
    model_source_vars = []

    # --- hooks ---------------------------------------------------------
    #
    # Antigravity has no SessionStart-equivalent event (antigravity.google/
    # docs/hooks: PreToolUse, PostToolUse, PreInvocation, PostInvocation, Stop).
    # PreInvocation is the closest analog but fires on EVERY model turn; the
    # hook script gates on `invocationNum == 0` itself so this behaves like a
    # SessionStart: full context once, a cheap no-op every later turn.
    #
    # PreInvocation's documented output is a bare `{"injectSteps": [...]}` (no
    # `hookSpecificOutput` wrapper); `ephemeralMessage` is the field for
    # injected text.
    #
    # CONTEXT ONLY: Antigravity's PreToolUse is allow/deny/ask with no
    # `updatedInput`-equivalent, so there is no way to inject env into a
    # `run_command` call the way the Claude/Codex PreToolUse hooks do.
    #
    # No `shell`/`commandWindows`-equivalent field is documented, so ONE
    # command string must work everywhere. It emits `python "<path>"`: that is
    # the name that works on Windows (`python3` there is commonly the Store
    # app-execution-alias stub), so a POSIX box that ships only `python3` gets
    # a hook that cannot start. Known gap, no fix available inside the hook
    # entry itself.
    PREINVOCATION_HOOK_SCRIPT = "preinvocation_antigravity_context.py"

    def write_base_config(self, dest: Path, *, dry_run: bool, logger) -> None:
        """Take a managed block out of :attr:`GLOBAL_RULES`: the hook brings the
        context, and nothing refreshes a block there, so it would contradict the
        store. A file that is the store's own AGENTS.md (a link) is left alone."""
        super().write_base_config(dest, dry_run=dry_run, logger=logger)
        if not self._user_scope(dest):
            return
        from dotagents._merge import remove_block

        rules, store = Path.home() / self.GLOBAL_RULES, Path(dest) / "AGENTS.md"
        try:
            if rules.samefile(store):
                return
        except OSError:
            pass
        if remove_block(rules, dry_run=dry_run) == "removed" and logger:
            logger.info("%s: the stale dotagents block in %s", "would remove" if dry_run else "removed", rules)

    def wire_hooks(
        self, dest: Path, *, dry_run: bool, logger, config_root: "Optional[Path]" = None
    ) -> None:
        """Deploys the context-injection script and wires it as a
        `PreInvocation` handler in `<config_root|~/.gemini/config>/hooks.json`.

        The global file (`~/.gemini/config/hooks.json`) is written for the
        user scope only: a project-scope `init` must not turn dotagents on in
        every workspace. Run as the absolute interpreter that ran `init` -- a
        bare `python` is missing on a POSIX box that ships only `python3`.
        """
        import sys

        from dotagents import _hooks

        if config_root is None and not self._user_scope(dest):
            if logger:
                logger.info(
                    "skipped Antigravity hooks: its hooks.json is global; run `init -g "
                    "--agents antigravity` to wire it"
                )
            return
        root = Path(config_root) if config_root else (Path.home() / ".gemini" / "config")

        script_changed = _deploy_hook_script(
            root, self.PREINVOCATION_HOOK_SCRIPT, dry_run=dry_run, logger=logger,
            harness="Antigravity",
        )
        if script_changed is None:
            return
        dest_script = root / "hooks" / self.PREINVOCATION_HOOK_SCRIPT

        hooks_path = root / "hooks.json"
        data = _hooks.load_settings(hooks_path)
        # dotagents' own top-level key, matching the docs' shape of named
        # entries (`{"<name>": {"PreInvocation": [...]}}`), not a bare
        # top-level "hooks" object like Claude/Codex's schema.
        entry = data.get("dotagents")
        if not isinstance(entry, dict):
            entry = {}

        script_path = dest_script.resolve()
        command = '"%s" "%s"' % (Path(sys.executable).as_posix(), script_path.as_posix())
        preinvocation, pi_changed = _hooks.merge_hook(
            entry.get("PreInvocation"),
            command,
            status_message="Loading agent context",
        )
        entry["PreInvocation"] = preinvocation
        data["dotagents"] = entry

        if not (script_changed or pi_changed):
            if logger:
                logger.info("hooks already wired: %s", hooks_path)
            return

        if dry_run:
            if logger:
                logger.info("would wire PreInvocation hook: %s", hooks_path)
            return
        _hooks.write_settings(hooks_path, data)
        if logger:
            logger.info("wired PreInvocation hook: %s", hooks_path)


class CodexAgent(Agent):
    name = "codex"
    context_files = ["AGENTS.md"]
    harness_loads = ["AGENTS.md"]
    context_target = "AGENTS.md"
    # Codex ships no dedicated runtime marker (openai/codex). Detect via the
    # sandbox vars it sets for child processes (CODEX_SANDBOX, any
    # CODEX_SANDBOX_* -- matched by prefix in detect_env below). CODEX_HOME is
    # NOT a marker: it is the user's state-dir override, typically exported from
    # a shell profile, so it is present in every harness's sessions on that box.
    # `_config_root` still honours it as the config location.
    detect_env_vars = ["CODEX_SANDBOX"]
    harness_id = "codex"
    launch_command = "codex"
    vendor = "openai"
    # Codex has no dedicated model var, so read the OpenAI one.
    model_source_vars = ["OPENAI_MODEL"]

    def detect_env(self, environ: "dict[str, str]") -> bool:
        # Exact markers plus any CODEX_SANDBOX_* variant (prefix match).
        if any(var in environ for var in self.detect_env_vars):
            return True
        return any(k.startswith("CODEX_SANDBOX") for k in environ)

    # --- hooks ---------------------------------------------------------
    #
    # Codex's hooks JSON (learn.chatgpt.com/docs/hooks) is structurally
    # identical to Claude's -- `hooks.<Event>` is a list of matcher-objects
    # each holding its own `hooks` list -- so `_hooks` merges it unchanged.
    #
    # Context half only: Codex's SessionStart adds "plain text on stdout ... as
    # extra developer context". No env half: Codex has no CLAUDE_ENV_FILE
    # equivalent -- nothing persists exports back into the session.
    #
    # Target `hooks.json`, not `config.toml`: Codex reads either, and a
    # dedicated file means never rewriting the user's main TOML config. Codex
    # warns at startup if one layer has both, so a user with inline [hooks]
    # should pass --no-hooks.
    # Same PATH prefix as Claude's hook, for the same reason: `<scope>/bin/`
    # holds the wrapper `init` wrote.
    # SessionStart is a SCRIPT (`sessionstart_codex_context.py`), not a shell
    # line: Codex runs hook commands through the platform shell, which on native
    # Windows is PowerShell. Both hooks run under the absolute interpreter
    # `init` ran with -- a bare `python`/`python3` may be missing or the
    # Microsoft Store alias stub.
    SESSION_START_HOOK_SCRIPT = "sessionstart_codex_context.py"

    # PreToolUse gives Codex the LIVE env half SessionStart cannot: its
    # PreToolUse supports `updatedInput.command` with the same JSON shape as
    # Claude Code's. `matcher: "Bash"` targets Codex's one shell-execution
    # tool, so no runtime tool_name check is needed inside the script.
    #
    # Shipped as a FILE (`<codex-home>/hooks/pretooluse_codex_env.py`), the
    # form Codex's docs show for every hook; a Python script has no
    # execution-policy concern.
    PRETOOLUSE_HOOK_SCRIPT = "pretooluse_codex_env.py"

    # Earlier releases wrote a static `[shell_environment_policy]` snapshot of
    # the env into the user's config.toml between these markers. It pinned one
    # project's paths into the global config and could produce invalid TOML;
    # the PreToolUse hook below supplies the live env per command instead.
    # `wire_hooks` removes a block an earlier `init` left behind.
    ENV_BLOCK_BEGIN = "# dotagents:begin"
    ENV_BLOCK_END = "# dotagents:end"

    def _config_root(self, config_root: "Optional[Path]" = None) -> Path:
        if config_root:
            return Path(config_root)
        # CODEX_HOME is Codex's own documented state-dir override.
        return Path(os.environ.get("CODEX_HOME") or (Path.home() / ".codex"))

    def remove_env_block(
        self, *, dry_run: bool, logger, config_root: "Optional[Path]" = None
    ) -> None:
        """Remove the static env block an earlier ``init --agents codex``
        wrote into ``config.toml``; the rest of the file is untouched."""
        from dotagents._merge import remove_block

        config_path = self._config_root(config_root) / "config.toml"
        branch = remove_block(
            config_path, dry_run=dry_run,
            begin_marker=self.ENV_BLOCK_BEGIN, end_marker=self.ENV_BLOCK_END,
        )
        if branch == "removed" and logger:
            logger.info(
                "%s the old static env block from %s (the PreToolUse hook supplies the env)",
                "would remove" if dry_run else "removed", config_path,
            )

    def wire_hooks(
        self, dest: Path, *, dry_run: bool, logger, config_root: "Optional[Path]" = None
    ) -> None:
        """Merge SessionStart + PreToolUse into `<codex-home>/hooks.json`, and
        deploy the PreToolUse env-loader script alongside it."""
        from dotagents import _hooks

        if config_root is None and not self._user_scope(dest):
            if logger:
                logger.info(
                    "skipped Codex hooks: its config is global; run `init -g --agents "
                    "codex` to wire it"
                )
            return
        root = self._config_root(config_root)

        self.remove_env_block(dry_run=dry_run, logger=logger, config_root=root)
        self.wire_overlay_hooks(dest, dry_run=dry_run, logger=logger, config_root=config_root)
        script_changed = False
        for name in (self.SESSION_START_HOOK_SCRIPT, self.PRETOOLUSE_HOOK_SCRIPT):
            script_changed |= bool(_deploy_hook_script(
                root, name, dry_run=dry_run, logger=logger, harness="Codex",
            ))

        hooks_path = root / "hooks.json"
        data = _hooks.load_settings(hooks_path)
        hooks = data.get("hooks")
        if not isinstance(hooks, dict):
            hooks = {}

        # Absolute interpreter and script, quoted for a possible space: this
        # hooks.json is machine-local config written on the machine it runs on.
        # `commandWindows` is Codex's documented Windows-only override.
        ss_command, ss_command_windows = self.hook_commands(root, self.SESSION_START_HOOK_SCRIPT)
        session_start, ss_changed = _hooks.merge_hook(
            hooks.get("SessionStart"),
            ss_command,
            status_message="Loading agent context",
            command_windows=ss_command_windows,
        )
        if ss_changed and _hooks.has_hook(hooks.get("SessionStart"), "Loading agent context") and not dry_run:
            self._warn_trust(logger, "SessionStart")
        hooks["SessionStart"] = session_start

        pt_command, pt_command_windows = self.hook_commands(root, self.PRETOOLUSE_HOOK_SCRIPT)
        pretooluse, pt_changed = _hooks.merge_hook(
            hooks.get("PreToolUse"),
            pt_command,
            matcher="Bash",
            status_message="Loading agent env",
            command_windows=pt_command_windows,
        )
        if pt_changed and _hooks.has_hook(hooks.get("PreToolUse"), "Loading agent env") and not dry_run:
            self._warn_trust(logger, "PreToolUse")
        hooks["PreToolUse"] = pretooluse

        if not (ss_changed or pt_changed or script_changed):
            if logger:
                logger.info("hooks already wired: %s", hooks_path)
            return

        data["hooks"] = hooks
        if dry_run:
            if logger:
                logger.info("would wire SessionStart + PreToolUse hooks: %s", hooks_path)
            return
        _hooks.write_settings(hooks_path, data)
        if logger:
            logger.info("wired SessionStart + PreToolUse hooks: %s", hooks_path)

    def wire_overlay_hooks(
        self, dest: Path, *, dry_run: bool, logger, config_root: "Optional[Path]" = None
    ) -> None:
        """As :meth:`ClaudeAgent.wire_overlay_hooks`, into `<codex-home>/hooks.json`, for the
        user store only (Codex's configuration is global). Codex runs the entry through
        PowerShell on Windows, hence `commandWindows`. Codex trusts a hook by a hash of its entry,
        which is Codex's own prompt to answer and is never written here: the entry text is
        therefore kept the same (no guard flag, no overlay names), and when it has to change a
        warning says that Codex will ask for trust again."""
        import sys

        from dotagents import _hooks, _overlay_hooks

        if not self._user_scope(dest):
            return
        root = self._config_root(config_root)
        harness = _overlay_hooks.CODEX
        wanted = _overlay_hooks.wanted_events(dest, harness)
        hooks_path = root / "hooks.json"
        if not wanted and not hooks_path.is_file():
            return
        data = _hooks.load_settings(hooks_path)
        hooks = data.get("hooks")
        if not isinstance(hooks, dict):
            hooks = {}
        token = "user"
        script_changed = False
        if wanted:
            script_changed = bool(_deploy_hook_script(root, _overlay_hooks.FORWARDER, dry_run=dry_run,
                                                      logger=logger, harness="Codex"))
            record = _overlay_hooks.forwarder_record(dest, [e for e, guard in wanted.items() if guard])
            if not dry_run:
                script_changed |= _overlay_hooks.write_record(root, token, record)
        elif not dry_run:
            _overlay_hooks.remove_record(root, token)
        script = (root / "hooks" / _overlay_hooks.FORWARDER).resolve()
        python = Path(os.path.abspath(sys.executable))
        timeout = _overlay_hooks.entry_timeout(dest)
        changed = False
        for event, native in harness.native.items():
            status = _overlay_hooks.STATUS_PREFIX + native
            existing = hooks.get(native)
            if event not in wanted:
                existing, c = _hooks.remove_hook(existing, status)
                changed |= c
                if existing:
                    hooks[native] = existing
                else:
                    hooks.pop(native, None)
                continue
            args = " ".join([harness.id, event, token])
            command = "%s -I %s %s" % (_overlay_hooks.sh_quote(python.as_posix()),
                                       _overlay_hooks.sh_quote(script.as_posix()), args)
            windows = "& %s -I %s %s; exit $LASTEXITCODE" % (_overlay_hooks.ps_quote(str(python)),
                                                            _overlay_hooks.ps_quote(str(script)), args)
            entries, c = _hooks.merge_hook(existing, command, status_message=status, command_windows=windows,
                                           timeout=timeout)
            if c and _hooks.has_hook(existing, status) and not dry_run:
                self._warn_trust(logger, native, " for overlay hooks")
            changed |= c
            hooks[native] = entries
        if not (changed or script_changed):
            return
        if dry_run:
            if logger:
                logger.info("would wire overlay hooks (%s): %s", ", ".join(sorted(wanted)) or "none", hooks_path)
            return
        data["hooks"] = hooks
        _hooks.write_settings(hooks_path, data)
        if logger:
            logger.info("wired overlay hooks (%s): %s", ", ".join(sorted(wanted)) or "none", hooks_path)

    @staticmethod
    def _warn_trust(logger, event: str, what: str = "") -> None:
        """Codex trusts a hook by a hash of its entry, so one that changed stops running until the
        user has answered Codex's own prompt."""
        if logger:
            logger.warning("the Codex %s hook entry%s changed: Codex will ask you to trust it again "
                           "(review it in Codex before answering) -- until then it does not run", event, what)

    @staticmethod
    def hook_commands(root: Path, script_name: str) -> "tuple[str, str]":
        """``(command, commandWindows)`` running the deployed ``script_name``
        under the absolute interpreter running ``init``. Codex gives ``commandWindows`` to PowerShell,
        where a quoted path is a string unless `&` calls it, and the script's status is lost
        unless it is passed on."""
        import sys

        from dotagents._overlay_hooks import ps_quote

        script = (Path(root) / "hooks" / script_name).resolve()
        python = Path(sys.executable)
        return (
            '"%s" "%s"' % (python.as_posix(), script.as_posix()),
            "& %s %s; exit $LASTEXITCODE" % (ps_quote(str(python)), ps_quote(str(script))),
        )


class CursorAgent(Agent):
    name = "cursor"
    # cursor.com/docs/context/rules: project rules are `.cursor/rules/*.mdc`
    # (frontmatter `alwaysApply: true` loads one in every session), and Cursor
    # reads the project's AGENTS.md itself. `.cursorrules` is legacy: kept as a
    # detect() signal only.
    context_files = [".cursorrules", ".cursor/rules"]
    harness_loads = ["AGENTS.md", ".cursor/rules/dotagents.mdc"]
    context_target = ".cursor/rules/dotagents.mdc"
    # Documented marker: CURSOR_AGENT=1 (cursor.com/docs/cli). It is not always
    # propagated to spawned bash (forum.cursor.com/t/.../132427), so config-file
    # detect() remains the fallback.
    detect_env_vars = ["CURSOR_AGENT"]
    harness_id = "cursor"
    launch_command = "cursor-agent"
    vendor = "cursor"
    model_source_vars = ["CURSOR_DEFAULT_MODEL"]

    def write_context(self, project_root: Path, effective_context: str, *, dry_run: bool, logger) -> None:
        """The managed block in `.cursor/rules/dotagents.mdc`, created with the
        `alwaysApply: true` frontmatter a rule needs to load every session."""
        target = Path(project_root) / self.context_target
        if not target.exists() and not dry_run:
            write_text_lf(
                target,
                "---\ndescription: dotagents assembled context\nalwaysApply: true\n---\n",
            )
        super().write_context(project_root, effective_context, dry_run=dry_run, logger=logger)

    base_config_note = "reads the context via `context --write-agent` or `launch`"


class CopilotAgent(Agent):
    name = "copilot"
    context_files = [".github/copilot-instructions.md"]
    # Copilot reads the nearest AGENTS.md as well as its instructions file
    # (docs.github.com, repository custom instructions).
    harness_loads = ["AGENTS.md", ".github/copilot-instructions.md"]
    context_target = ".github/copilot-instructions.md"
    # Copilot ships no runtime marker var (request open: microsoft/vscode#311734).
    # COPILOT_MODEL / COPILOT_HOME are config, not "am I running" markers, so
    # detection falls back to config-file detect().
    detect_env_vars = []
    harness_id = "copilot"
    launch_command = "copilot"
    vendor = "github"
    model_source_vars = ["COPILOT_MODEL"]

    base_config_note = "reads the context via `context --write-agent` or `launch`"


class PiAgent(Agent):
    """pi (pi.dev; npm ``@earendil-works/pi-coding-agent``; the ``pi`` command).

    Documented conventions (packages/coding-agent/README.md and
    docs/environment-variables.md in badlogic/pi-mono):

    * Context files: ``AGENTS.md`` / ``CLAUDE.md`` (``AGENTS.override.md``
      replaces both in its directory), read from the config dir
      (``~/.pi/agent``, ``$PI_CODING_AGENT_DIR`` overrides) first, then every
      parent of the cwd, then the cwd. No include syntax.
    * System prompt: ``--system-prompt <text>`` replaces, ``--append-system-prompt
      <text>`` appends; the file forms are ``SYSTEM.md`` (replaces) and
      ``APPEND_SYSTEM.md`` (appends), in ``<project>/.pi/`` or the config dir.
    * Markers in every process its tools run: ``PI_CODING_AGENT=true``,
      ``AI_AGENT=pi``; ``PI_MODEL`` / ``PI_PROVIDER`` name the selected model.
      pi is multi-provider, so it has no vendor of its own.
    """
    name = "pi"
    # The project-level files only pi writes or reads -- AGENTS.md alone would
    # make every repo with one look like a pi project (Codex owns that guess).
    context_files = [".pi/APPEND_SYSTEM.md", ".pi/SYSTEM.md"]
    # What pi loads by itself under the project root; the config dir's files
    # are added by `loaded_paths` (their location is an env var, not static).
    harness_loads = ["AGENTS.md", "CLAUDE.md", ".pi/APPEND_SYSTEM.md"]
    # The append file: pi adds its whole content to the system prompt, which
    # is exactly what the assembled context is for.
    context_target = ".pi/APPEND_SYSTEM.md"
    #: The project store's pointer block in :attr:`context_target`.
    POINTER_BEGIN_MARKER = "<!-- dotagents:pointer:begin -->"
    POINTER_END_MARKER = "<!-- dotagents:pointer:end -->"
    detect_env_vars = ["PI_CODING_AGENT"]
    harness_id = "pi"
    launch_command = "pi"
    vendor = ""
    model_source_vars = ["PI_MODEL"]

    @staticmethod
    def _config_dir() -> Path:
        """``$PI_CODING_AGENT_DIR``, else ``~/.pi/agent`` (the documented default)."""
        return Path(os.environ.get("PI_CODING_AGENT_DIR") or (Path.home() / ".pi" / "agent")).expanduser()

    def loaded_paths(self, project_root: Path) -> "list[Path]":
        out = super().loaded_paths(project_root)
        for name in ("AGENTS.md", "CLAUDE.md", "APPEND_SYSTEM.md"):
            try:
                out.append((self._config_dir() / name).resolve())
            except OSError:
                pass
        return out

    def write_base_config(self, dest: Path, *, dry_run: bool, logger) -> None:
        from dotagents._merge import BEGIN_MARKER, END_MARKER, merge_block

        # The last mile: pi has no include syntax, so a managed block POINTING
        # at the store's AGENTS.md -- not a copy of it, which would reach a
        # launched session twice (once from pi's own file, once as the context
        # `launch` appends). For the user store that block goes in
        # `<config dir>/AGENTS.md`, which pi reads in every session. pi reads a
        # project's ROOT AGENTS.md, never `<project>/.agents/AGENTS.md`, so a
        # project store's pointer goes in `<project>/.pi/APPEND_SYSTEM.md`,
        # which pi appends to its system prompt in that project.
        store_agents = Path(dest).expanduser().resolve() / "AGENTS.md"
        begin, end = BEGIN_MARKER, END_MARKER
        if self._user_scope(dest):
            entry = self._config_dir() / "AGENTS.md"
            where, what = store_agents.as_posix(), "the global agent configuration"
        else:
            # Markers of its own: the same file carries `write_context`'s
            # context block, whose text (the store's AGENTS.md) holds plain
            # `dotagents:begin`/`end` lines a plain merge would take for ours.
            begin, end = self.POINTER_BEGIN_MARKER, self.POINTER_END_MARKER
            project = self._project_dir(dest)
            entry = project / self.context_target
            try:
                # Relative to the project root (pi's cwd): no machine path in a
                # file that may be committed.
                where = store_agents.relative_to(project).as_posix()
            except ValueError:
                where = store_agents.as_posix()
            what = "this project's agent configuration"
        pointer = (
            "%s\n# dotagents\n\n"
            "Read `%s` before anything else: it is %s "
            "`dotagents init` manages (the always-on rules and the routing to "
            "on-demand files).\n%s\n" % (begin, where, what, end)
        )
        # pi's own file is the user's: block-merged even under `--force`,
        # like Claude's include, so their text around the block survives.
        branch = merge_block(entry, pointer, dry_run=dry_run, begin_marker=begin, end_marker=end)
        if logger: logger.info("%s: %s (pointer to the store)", branch, entry)
        if not self._user_scope(dest) and logger and _git_tracked_or_unignored(entry):
            logger.warning(
                "%s is not gitignored: its pointer names .agents/, which is never "
                "committed -- keep the file out of commits (or add it to .gitignore)", entry,
            )

    def launch_context_args(self, context_file: Path) -> "Optional[list[str]]":
        # `--append-system-prompt <text>` is the documented append; there is no
        # file form. On Windows `pi` is an npm `.cmd` shim that cmd.exe
        # re-parses, and a newline inside an argument ends the command there,
        # so the multi-line context takes the static route instead
        # (`.pi/APPEND_SYSTEM.md`, which pi appends by itself).
        if self._is_windows():
            return None
        return ["--append-system-prompt", context_file.read_text(encoding="utf-8")]


# Registry of agents
_REGISTRY: dict[str, type[Agent]] = {
    "claude": ClaudeAgent,
    "gemini": GeminiAgent,
    "antigravity": AntigravityAgent,
    "codex": CodexAgent,
    "cursor": CursorAgent,
    "copilot": CopilotAgent,
    "pi": PiAgent,
}

def get_agent(name: str) -> Optional[Agent]:
    cls = _REGISTRY.get(name)
    return cls() if cls else None

def get_all_agents() -> list[Agent]:
    return [cls() for cls in _REGISTRY.values()]

def _harness_alias(value: str) -> "Optional[str]":
    """Map an $AGENTS_HARNESS value (registry name OR harness_id) to a name."""
    if value in _REGISTRY:
        return value
    for name, cls in _REGISTRY.items():
        if cls.harness_id == value:
            return name
    return None


def detect_runtime_agent(
    environ: dict[str, str], explicit: Optional[str] = None
) -> "Optional[Agent]":
    """The agent actually driving this process, from runtime signals only:
    explicit name > ``$AGENTS_HARNESS`` > env-var markers. ``None`` in a plain
    shell -- config files in the tree say which tools a repo is set up for, not
    that one of them is running."""
    if explicit and explicit in _REGISTRY:
        return _REGISTRY[explicit]()
    stamped = environ.get("AGENTS_HARNESS")
    if stamped:
        alias = _harness_alias(stamped)
        if alias:
            return _REGISTRY[alias]()
    for cls in _REGISTRY.values():
        agent = cls()
        if agent.detect_env(environ):
            return agent
    return None


def resolve_active_agent(
    environ: dict[str, str],
    explicit: Optional[str] = None,
    root: Optional[Path] = None,
) -> Agent:
    """Resolve the active agent by precedence.

    Precedence: explicit (--agents) > $AGENTS_HARNESS (registry name or
    harness_id) > env-var detection (detect_env) > config-file detection
    (detect(root)) > default (claude).

    ``root`` is where config-file detect() looks (default: cwd). The TARGET
    picker for ``context`` / ``launch``; identity uses
    :func:`detect_runtime_agent` alone.
    """
    runtime = detect_runtime_agent(environ, explicit=explicit)
    if runtime is not None:
        return runtime

    # Config-file fallback: which agent's config is present in the tree?
    detect_root = root if root is not None else Path.cwd()
    for name, cls in _REGISTRY.items():
        agent = cls()
        try:
            if agent.detect(detect_root):
                return agent
        except OSError:
            pass

    return ClaudeAgent()


def stamp_identity(
    environ: dict[str, str],
    explicit: Optional[str] = None,
    root: Optional[Path] = None,
) -> dict[str, str]:
    """Return the standardized ``AGENTS_*`` / ``AGENT`` identity vars (the AOS session variables).

    Emits ``AGENTS_HOST`` (``dotagents``, unless a host already named itself, even
    for an explicit agent), ``AGENTS_HARNESS`` (the harness_id, e.g. ``claude-code`` -- NOT the
    short name), ``AGENTS_VENDOR``, ``AGENT`` (= AGENTS_HARNESS, the ecosystem
    marker used by Goose/Amp; agentsmd/agents.md#136), and, when derivable,
    ``AGENTS_MODEL`` (from the adapter's vendor model var).

    Never emits a var it cannot source (no empty ``AGENTS_MODEL=``). Does NOT
    clobber a value already set in ``environ`` -- an explicit user/harness value
    wins -- UNLESS ``explicit`` names the agent: then the identity describes
    THAT agent and overrides whatever ``environ`` carries, since a base-env
    identity is the *running* harness's (the env-loader hook exports
    ``AGENT=claude-code`` into every command a Claude session runs), not a pin.

    ``AGENTS_AGENT`` (a named persona) is not emitted; nothing may branch on it.
    ``AGENTS_ACCOUNT`` (the label of the account the session runs under, never
    a secret) is not emitted either: no harness names its account in a variable
    or file that can be read without opening its credentials, so a host that
    runs the harness (Canoa) sets it.

    Runtime signals only (:func:`detect_runtime_agent`): in a plain shell --
    no explicit name, no ``$AGENTS_HARNESS``, no harness marker -- nothing is
    emitted. Config-file detection stamped ``AGENT=codex`` into any shell that
    sourced ``env`` in a repo with an AGENTS.md, telling other tools an agent
    was driving it. ``root`` is accepted for compatibility and unused.
    """
    active = detect_runtime_agent(environ, explicit=explicit)
    if active is None:
        return {}
    # Only a KNOWN explicit name overrides: an unknown one falls through to
    # detection above, and the detected identity must not clobber a pin.
    override = explicit is not None and explicit in _REGISTRY

    identity: dict[str, str] = {}

    def _set(key: str, value: "Optional[str]") -> None:
        if value and (override or not environ.get(key)):
            identity[key] = value

    _set("AGENTS_HARNESS", active.harness_id or active.name)
    _set("AGENTS_VENDOR", active.vendor)
    _set("AGENT", active.harness_id or active.name)
    _set("AGENTS_MODEL", active.resolve_model(environ))
    # The consumer that builds the environment. An outer host's own value (Canoa's session running dotagents) stays, even
    # for an explicit agent: it names who set the session up, which `explicit` does not change.
    if not environ.get("AGENTS_HOST"):
        identity["AGENTS_HOST"] = "dotagents"

    return identity
