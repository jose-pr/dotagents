"""The session environment: overlays' declared environment (AOS) and the
stores' chained env files (contract B).

Overlays contribute only what their manifest declares
(:mod:`dotagents._aos`): after the root variables, each active overlay in
composition order applies its ``env_files``, ``env`` and ``paths``, then its
``env_scripts`` when its store enabled them (:func:`_apply_declarations`).
Nothing in an overlay is put on a search path, executed or sourced because of
its file name. An overlay whose declarations cannot be applied (an
unresolved secret, a missing env file) contributes nothing, and says so.

The stores (system, user, project) keep contract B, the sequence
:func:`get_environment` performs after the overlays:

  1. **Bins onto PATH**. Each store's ``bin`` dir (contract-A precedence
     order, *except* project-root) is prepended to ``PATH``, and ahead of
     them the active venv's launcher dir (:func:`_launcher_path`). **Libs go on
     ``PYTHONPATH`` the same way**: each store's ``lib`` dir that EXISTS is
     prepended to ``PYTHONPATH``; it and every directory an overlay declares
     on ``PYTHONPATH`` (:func:`get_lib_paths`) are listed,
     ``os.pathsep``-joined, in ``AGENTS_PYTHONPATH`` -- so an ``env.py``, a
     skill script, a launcher and everything they start can ``import`` an
     agent library, including another overlay's. The price: such a module
     comes before site-packages and the stdlib, so a lib must not reuse a
     package name it does not mean to replace.
  2. **Two tiers, in order**: ALL ``pre.env.py`` / ``pre.env`` / ``pre.local.env``
     first, THEN ALL ``env.py`` / ``env`` / ``local.env`` -- the concatenation of
     two contract-A resolutions (:func:`resolve_env_files`) over the stores,
     never an overlay. The project-root level resolves NOTHING: a checkout's
     own top-level ``env.py`` / ``env`` / ``local.env`` is never executed or
     sourced.
  3. **Within each tier**, files are in the store order: system, user, project.
  4. **Chained, later-overrides-earlier**: each file is evaluated against the
     ACCUMULATED environment of every file before it; the result also
     accumulates. Later files win on conflicting keys.
  5. **``.py`` files are EXECUTED** (:func:`get_env_from_py` runs the script as
     ``env.py --level <level> [--global]`` and reads back its env changes as
     JSON -- one object, or one object per line merged in order, so
     overlay-managed blocks appended to one ``env.py`` can each print their
     own); plain files are **sourced** (:func:`get_env_from_file`, via bash:
     an ``env -0`` snapshot before and after the ``source``, in one process).
  6. :func:`get_diff` returns only the vars that differ from the caller's base
     environment; :func:`get_environment` returns the full change set. Both
     are an :class:`EnvChanges`: the vars set, plus ``removed`` -- the base
     vars a layer unset (an ``env.py`` printing ``null`` for a key, a plain
     file running ``unset``) and no later layer set again.

An ``env.py`` value must be a JSON string, or ``null`` to unset the variable;
any other JSON type is skipped with a warning naming the key (it used to be
``str()``-coerced: ``false`` became ``False``, an array its Python repr).

The identity/proxy model is wired into the output around the file chain:

  * **Identity** (:func:`dotagents._agents.stamp_identity`) is seeded BEFORE the
    file chain, so env files can branch on ``AGENTS_HARNESS`` and override the
    stamped ``AGENTS_MODEL`` etc. (chained: a later file wins). Never clobbers a
    value already present in the base env -- unless ``explicit`` names the
    agent, in which case the identity is that agent's regardless (``launch``
    starts a harness from inside another one).
  * **Roots** are seeded right after identity, also before the chain. The two
    scope roots ``AGENTS_HOME`` / ``AGENTS_PROJECT_ROOT`` name the stores this
    walk actually used, as absolute paths: an inherited value naming the same
    directory holds, any other is replaced (in a user-scope walk, which walks
    no project, ``AGENTS_PROJECT_ROOT`` is only-if-unset). Only-if-unset: the
    interpreter ``AGENTS_PYTHON`` (``sys.executable`` -- the Python the CLI
    is running under, a default any shim or helper can trust) and
    ``PYTHONPYCACHEPREFIX`` (outside every overlay root). Always: one
    ``<NAME>_OVERLAY_ROOT`` per active overlay (:attr:`Scope.overlays`, the
    same set :func:`get_overlay_roots` lists, named by
    :attr:`_overlays.Overlay.root_var` -- the same name ``dotagents context``
    expands as a placeholder), and ``<NAME>_OVERLAY_STATE`` for one with a
    state directory. ``AGENTS_PYLIB``
    (:data:`PYLIB_VAR`) names the ``.pyz`` when dotagents runs from one --
    where its own libraries (duho, pathapi) import from for an overlay
    built on them; never put on ``PYTHONPATH``.
  * **Proxy** is normalized AFTER the file chain: ``AGENTS_PROXY`` is seeded if
    unset (from ``AGENTS_WEBFETCH_PROXY_URL`` else the global
    HTTPS/HTTP/ALL_PROXY, either case); any proxy var that *already exists* is
    mirrored into BOTH cases (never creating one that was not set).
    ``AGENTS_PROXY`` is NOT fanned out into the global ``HTTP_PROXY``.
    Mirroring ``HTTP_PROXY`` into ``http_proxy`` is the opposite of the
    httpoxy mitigation, which is for a CGI handler to IGNORE the upper-case
    name (a ``Proxy:`` request header arrives as ``HTTP_PROXY``). An agent
    session is not a CGI handler, so there the upper-case var is the user's
    own setting; the chain is not meant to run inside one.

Trust model: ``env.py`` runs arbitrary code, from every store the walk
visits -- the system store (only when administrators alone can write it), the
user store, and the project's ``<project>/.agents``; an overlay's env scripts
run only where its store enabled them, and are reported each time. A
project's ``.agents/`` is trusted like a harness's own ``.claude/settings.json``:
opening a session in a repo trusts it. The project ROOT outside ``.agents/``
never contributes code. Security (Leakage rule): never log the
resulting ``DOTAGENTS_*``/``AGENTS_*`` secret VALUES -- callers that print the
diff must treat it as sensitive; this module logs var NAMES only.
"""

from __future__ import annotations

import copy
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Iterable, Optional

from dotagents._vendor import coqui_aos

from dotagents import _activate, _aos
from dotagents._scope import Scope, project_root_default

#: Names the ``.pyz`` dotagents runs from (unset for an installed dotagents,
#: whose libraries are in ``AGENTS_PYTHON``'s site-packages): an overlay built
#: on duho appends it to ``sys.path`` when ``import duho`` fails.
PYLIB_VAR = "AGENTS_PYLIB"


class EnvChanges(dict):
    """A change set: the vars set (``dict[str, str]``, as before) plus
    :attr:`removed`, the vars a layer unset.

    A plain ``dict`` subclass, so a caller that treats the result as the vars
    to set keeps working; one that also honours removals reads ``removed``
    (empty unless an ``env.py`` printed ``null`` for a key or a plain env file
    ran ``unset``). A key is never in both."""

    def __init__(self, *args, removed: "Iterable[str]" = (), **kwargs):
        super().__init__(*args, **kwargs)
        #: Names to unset.
        self.removed: "set[str]" = set(removed)

    def __repr__(self) -> str:
        return "EnvChanges(%s, removed=%r)" % (dict.__repr__(self), sorted(self.removed))


# OS-bootstrap vars a spawned interpreter needs to even start (Windows
# CreateProcess wants SystemRoot; POSIX loaders want the temp dir). These are
# backfilled from the real environment ONLY when the accumulated env lacks them,
# so a child env.py always launches -- without leaking user config the chain did
# not itself set.
_SPAWN_BOOTSTRAP_VARS = (
    "SYSTEMROOT",
    "SystemRoot",
    "COMSPEC",
    "PATHEXT",
    "WINDIR",
    "TEMP",
    "TMP",
    "TMPDIR",
    "LD_LIBRARY_PATH",
)


def _spawn_env(child_env: "dict[str, str]") -> "dict[str, str]":
    """Backfill OS-bootstrap vars so a spawned process can start (see above)."""
    out = dict(child_env)
    for var in _SPAWN_BOOTSTRAP_VARS:
        if var not in out and var in os.environ:
            out[var] = os.environ[var]
    return out


# --------------------------------------------------------------------------- #
# Output-format aliases + calling-shell detection (D83).
# --------------------------------------------------------------------------- #

#: Alias -> canonical output format. `_format_env` normalizes through this so the
#: renderer only ever sees a canonical name. `auto` is resolved earlier (by the
#: caller, via :func:`detect_shell_format`) and is NOT a renderer format.
FORMAT_ALIASES = {
    "export": "export",
    "posix": "export",
    "sh": "export",
    "bash": "export",
    "dotenv": "dotenv",
    "env": "dotenv",
    "powershell": "powershell",
    "pwsh": "powershell",
    "ps": "powershell",
    "cmd": "cmd",
    "bat": "cmd",
    "batch": "cmd",
    "fish": "fish",
    "json": "json",
    "ini": "ini",
    "yaml": "yaml",
}

#: Every value `--format` accepts on the CLI (aliases + `auto`).
KNOWN_FORMATS = tuple(sorted(set(FORMAT_ALIASES) | {"auto"}))

#: Shell-exe basename (lowercased, no extension) -> canonical output format.
_SHELL_EXE_FORMAT = {
    "powershell": "powershell",
    "pwsh": "powershell",
    "cmd": "cmd",
    "bash": "export",
    "sh": "export",
    "zsh": "export",
    "dash": "export",
    "ksh": "export",
    "fish": "fish",
}


def _win_ppid_exe_map():  # pragma: no cover - exercised only on win32
    """pid -> (parent_pid, exe_basename_lower_noext) via a Toolhelp snapshot.

    Pure stdlib ctypes against kernel32. Any failure returns ``{}`` so the caller
    degrades to the OS default rather than raising. Reads only process names.
    """
    import ctypes
    from ctypes import wintypes

    TH32CS_SNAPPROCESS = 0x00000002
    MAX_PATH = 260

    class PROCESSENTRY32(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.POINTER(ctypes.c_ulong)),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", ctypes.c_long),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", ctypes.c_char * MAX_PATH),
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    INVALID = wintypes.HANDLE(-1).value
    snap = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if not snap or snap == INVALID:
        return {}
    try:
        entry = PROCESSENTRY32()
        entry.dwSize = ctypes.sizeof(PROCESSENTRY32)
        result = {}
        ok = kernel32.Process32First(snap, ctypes.byref(entry))
        while ok:
            name = entry.szExeFile.decode("ascii", "replace").lower()
            if name.endswith(".exe"):
                name = name[:-4]
            result[int(entry.th32ProcessID)] = (
                int(entry.th32ParentProcessID),
                name,
            )
            ok = kernel32.Process32Next(snap, ctypes.byref(entry))
        return result
    finally:
        kernel32.CloseHandle(snap)


def _detect_shell_format_win():  # pragma: no cover - exercised only on win32
    """Walk the parent-process chain on Windows; first shell exe wins.

    Returns a canonical format, defaulting to ``"powershell"`` when no shell is
    found in the chain (the common Windows case). Never raises.

    A ``cmd.exe`` whose OWN parent is another shell is skipped: that is the
    `dotagents.cmd` wrapper `_wrappers.py` writes (a batch file cannot `exec`,
    so the chain from PowerShell is `python <- cmd.exe <- pwsh`, and stopping
    there would hand a PowerShell user `set "K=v"` lines). A `cmd` whose
    parent is not a shell (Windows Terminal, explorer, a scheduler) is a real
    interactive cmd and still wins.
    """
    try:
        pmap = _win_ppid_exe_map()
        if not pmap:
            return "powershell"
        pid = os.getpid()
        for _ in range(10):
            entry = pmap.get(pid)
            if entry is None:
                break
            parent_pid, name = entry
            fmt = _SHELL_EXE_FORMAT.get(name)
            if fmt is not None:
                if fmt == "cmd":
                    grand = pmap.get(parent_pid)
                    if grand is not None and grand[1] in _SHELL_EXE_FORMAT:
                        pid = parent_pid
                        continue  # the batch wrapper; keep walking
                return fmt
            if parent_pid == pid or parent_pid == 0:
                break
            pid = parent_pid
    except Exception:  # noqa: BLE001 - detection must never crash
        return "powershell"
    return "powershell"


def _posix_parent_comm(ppid: int) -> str:
    """Parent-process command name on POSIX, via layered fallbacks.

    ``/proc`` is Linux-only (absent on macOS/OpenBSD), so this tries in order and
    each layer is guarded so a failure falls through to the next, never raising:

      1. ``/proc/<ppid>/comm`` -- Linux/WSL, fast.
      2. ``ps -o comm= -p <ppid>`` -- POSIX-standard; works on macOS, OpenBSD,
         and Linux. Basename of the output is taken.
      3. ``$SHELL`` basename -- last resort.

    Returns a lowercased basename with any ``.exe`` suffix stripped, or ``""``.
    """
    # 1. Linux /proc
    try:
        with open("/proc/%d/comm" % ppid, "r", encoding="ascii", errors="replace") as fh:
            comm = fh.read().strip()
        if comm:
            return _norm_comm(comm)
    except Exception:  # noqa: BLE001 - fall through to the next layer
        pass
    # 2. POSIX `ps -o comm=` (macOS / OpenBSD / any POSIX)
    try:
        out = subprocess.run(
            ["ps", "-o", "comm=", "-p", str(ppid)],
            capture_output=True, text=True, check=False,
        ).stdout.strip()
        if out:
            return _norm_comm(out)
    except Exception:  # noqa: BLE001 - fall through to $SHELL
        pass
    # 3. $SHELL basename
    try:
        shell = os.environ.get("SHELL", "")
        if shell:
            return _norm_comm(shell)
    except Exception:  # noqa: BLE001
        pass
    return ""


def _norm_comm(name: str) -> str:
    """Lowercase basename of a command/path, ``.exe`` suffix stripped, and the
    leading ``-`` that marks a login shell dropped (macOS ``ps`` reports a
    login fish as ``-fish``)."""
    base = os.path.basename(name.strip()).lower().lstrip("-")
    if base.endswith(".exe"):
        base = base[:-4]
    return base


def _detect_shell_format_posix():
    """Detect the calling shell on POSIX; default ``"export"``. Never raises.

    Uses :func:`_posix_parent_comm` (layered ``/proc`` -> ``ps -o comm=`` ->
    ``$SHELL``) so it works on Linux/WSL, macOS, and OpenBSD alike.
    """
    try:
        comm = _posix_parent_comm(os.getppid())
        return _SHELL_EXE_FORMAT.get(comm, "export")
    except Exception:  # noqa: BLE001 - detection must never crash
        return "export"


def detect_shell_format() -> str:
    """Best-effort detection of the calling shell's output format.

    Walks the parent-process chain (Windows: a stdlib-ctypes Toolhelp snapshot;
    POSIX: ``/proc/<ppid>/comm`` else ``$SHELL``) and returns the canonical
    format for the first shell found. Any failure degrades to the OS default
    (``"powershell"`` on win32, ``"export"`` elsewhere) and NEVER raises. Reads
    process names only -- no environment values.
    """
    if sys.platform == "win32":
        return _detect_shell_format_win()
    return _detect_shell_format_posix()


# --------------------------------------------------------------------------- #
# File evaluators.
# --------------------------------------------------------------------------- #


#: Vars bash itself sets in the child that sources a plain env file. They are
#: bash's, not the file's, and must not be reported as the file's changes:
#: `_`, `PWD` (in POSIX `/c/...` form -- emitted into a PowerShell session it
#: is simply wrong), `OLDPWD`, `SHLVL`, and MSYS2's `MSYSTEM*` family.
_BASH_OWN_VARS = frozenset({"_", "PWD", "OLDPWD", "SHLVL"})
_BASH_OWN_PREFIXES = ("MSYSTEM", "MINGW_", "MSYS2_")


def _is_bash_own_var(key: str) -> bool:
    return key in _BASH_OWN_VARS or key.startswith(_BASH_OWN_PREFIXES)


def _parse_env_entries(entries: "Iterable[bytes]") -> "dict[str, str]":
    """``KEY=value`` entries (``env -0`` records) into a dict; bash's own vars
    and entries without ``=`` are skipped. Bytes that are not valid UTF-8 are
    kept via ``surrogateescape`` rather than aborting the whole assembly on
    one odd value (Python's own ``os.environ`` uses the same trick on POSIX)."""
    out: "dict[str, str]" = {}
    for entry in entries:
        if not entry or b"=" not in entry:
            continue
        key, value = entry.split(b"=", 1)
        name = key.decode("utf-8", "surrogateescape")
        if _is_bash_own_var(name):
            continue
        out[name] = value.decode("utf-8", "surrogateescape")
    return out


def _changed_env(env_dump: bytes, base_env: "dict[str, str]") -> "dict[str, str]":
    """Parse a NUL-delimited ``env -0`` dump into the vars that changed vs base."""
    sourced = _parse_env_entries(env_dump.split(b"\0"))
    return {
        k: v for k, v in sourced.items() if k not in base_env or base_env[k] != v
    }


#: Section markers in the sourcing script's output. Each is printed as its own
#: NUL-terminated record and has no ``=``, so no ``env -0`` record can equal it.
_SNAP_AFTER = b"@@dotagents:after@@"
_SNAP_NATIVE = b"@@dotagents:native@@"

#: The script :func:`get_env_from_file` runs as ``bash -c <script> bash <file>``.
#:
#: Both snapshots come from ONE bash process, so whatever bash itself does to
#: the environment at startup cancels out: MSYS2 / Cygwin rewrite PATH, HOME,
#: TEMP/TMP, SHELL, ORIGINAL_PATH into POSIX form, Git's ``bin/bash.exe``
#: prepends its own dirs to PATH, and an x64 bash on ARM64 reports another
#: PROCESSOR_ARCHITECTURE. Only a key whose value the FILE changed differs.
#:
#: Under MSYS2 / Cygwin the ``env`` and ``cygpath`` there are addressed as
#: ``/usr/bin/...`` (``usr/bin/bash.exe`` started from a Windows PATH does not
#: have them on it), and every ``*PATH`` variable the file changed is converted
#: back to Windows form by ``cygpath -w -p`` -- after (``A:``) and, when it
#: existed, before (``B:``) -- so the caller can splice the file's additions
#: onto the Windows value it passed in. A value already in Windows form
#: (``;``, ``\``, or a drive prefix) is left for the caller as it is.
_SOURCE_SCRIPT = r"""
__da_env=env
__da_msys=
case "$OSTYPE" in msys*|cygwin*) __da_msys=1; __da_env=/usr/bin/env ;; esac
if [ -n "$__da_msys" ]; then
  for __da_n in $(compgen -e); do
    case "$__da_n" in *PATH) printf -v "__da_b_$__da_n" '%s' "${!__da_n}" ;; esac
  done
fi
"$__da_env" -0 || exit 1
set -a
source "$1" >/dev/null 2>&1 || exit 1
set +a +e +u
printf '%s\0' '@@dotagents:after@@'
"$__da_env" -0 || exit 1
IFS=$' \t\n'
if [ -n "$__da_msys" ]; then
  printf '%s\0' '@@dotagents:native@@'
  for __da_n in $(compgen -e); do
    case "$__da_n" in *PATH) ;; *) continue ;; esac
    __da_b=__da_b_$__da_n
    if [ -n "${!__da_b+x}" ] && [ "${!__da_b}" = "${!__da_n}" ]; then continue; fi
    case "${!__da_n}" in *\;*|*\\*|[A-Za-z]:*) continue ;; esac
    printf 'A:%s=%s\0' "$__da_n" "$(/usr/bin/cygpath -w -p -- "${!__da_n}")"
    if [ -n "${!__da_b+x}" ]; then
      case "${!__da_b}" in
        *\;*|*\\*|[A-Za-z]:*) ;;
        *) printf 'B:%s=%s\0' "$__da_n" "$(/usr/bin/cygpath -w -p -- "${!__da_b}")" ;;
      esac
    fi
  done
fi
exit 0
"""


def _env_lookup(env: "dict[str, str]", key: str) -> "Optional[str]":
    """``env[key]``, case-insensitively on Windows (MSYS2 reports ``Path`` as
    ``PATH``)."""
    if key in env:
        return env[key]
    if os.name == "nt":
        folded = key.upper()
        for k, v in env.items():
            if k.upper() == folded:
                return v
    return None


def _splice_native(
    native_after: str, native_before: "Optional[str]", original: "Optional[str]"
) -> str:
    """The file's new ``*PATH`` value in Windows form, keeping the caller's
    original value verbatim where the file kept it.

    ``native_before`` / ``native_after`` are bash's own view converted by
    ``cygpath``; the before view may carry dirs bash added at startup (Git's
    launcher prepends ``/mingw64/bin:/usr/bin``). When the file only added
    around the old value (``PATH=/x:$PATH``), the old block is found in the
    new one and replaced by ``original`` -- so neither the launcher's dirs
    nor a round-trip through ``cygpath`` leak into the result. Anything else
    (the file rewrote the value) is returned as converted."""
    after = [s for s in native_after.split(";") if s]
    if native_before is not None and original is not None:
        before = [s for s in native_before.split(";") if s]
        n = len(before)
        if n:
            for i in range(len(after) - n + 1):
                if after[i:i + n] == before:
                    parts = after[:i] + ([original] if original else []) + after[i + n:]
                    return ";".join(parts)
    return ";".join(after)


def interpreter(osenv: "dict[str, str]") -> str:
    """The Python to run env-layer scripts with: a pinned ``AGENTS_PYTHON`` that
    names an existing file, else the interpreter running this code. The pin is
    what ``env`` exports for shims, so dotagents honours it for its own
    subprocesses too -- otherwise a user who pins 3.12 because the CLI's venv
    is 3.9 gets their helpers on 3.12 and their ``env.py`` on 3.9."""
    pinned = osenv.get("AGENTS_PYTHON")
    if pinned and Path(pinned).is_file():
        return pinned
    return sys.executable


def get_env_from_py(
    env_py: Path,
    base_env: "dict[str, str]",
    *,
    level: str = "",
    global_scope: bool = False,
    logger=None,
) -> EnvChanges:
    """Execute an ``env.py`` and read back its JSON object(s) of env changes.

    The script runs as ``<python> env.py --level <level> [--global]``:
    ``<level>`` is the contract-A level it was found at (``system``, ``user``,
    ``project``, or an overlay's name) and ``--global`` says the project tiers
    are skipped. ``--agent <level>`` is passed as well -- the old name of
    ``--level`` (it never named an agent), kept for scripts that read it.

    The script runs as a child with ``base_env`` (the accumulated environment)
    and prints its changes to stdout as JSON: ONE object, or one object PER
    LINE, merged in order (a later line wins on a key), so a script made of
    independent sections can let each print its own object instead of
    merging them itself. (An overlay ships its own ``env.py`` at its root
    rather than editing the store's.) A non-zero exit or unparseable output
    contributes nothing and is logged by NAME only -- never abort assembly,
    and never echo the child's stdout (it may carry secret values).

    The child runs with ``PYTHONIOENCODING=utf-8`` and its stdout is decoded as
    UTF-8 with ``surrogateescape``, so no byte it prints can fail the read. A
    key that cannot be an environment variable (empty, or containing ``=`` or
    NUL, or bytes that are not UTF-8) and a value containing NUL or bytes that
    are not UTF-8 are dropped with a warning naming the key (escaped): applied,
    they would crash the next spawn instead.

    A value must be a JSON string; ``null`` unsets the variable (it lands in
    the result's :attr:`EnvChanges.removed`); any other type is skipped with
    a warning naming the key, never the value.
    """
    args = [interpreter(base_env), str(env_py), "--level", level, "--agent", level]
    if global_scope:
        args.append("--global")
    spawn = _spawn_env(base_env)
    spawn["PYTHONIOENCODING"] = "utf-8"
    # The overlay libs lead the child's PYTHONPATH even when an earlier env
    # layer rewrote PYTHONPATH in the chain.
    libs = [p for p in base_env.get("AGENTS_PYTHONPATH", "").split(os.pathsep) if p]
    if libs:
        updated = _prepended_path_var(spawn, "PYTHONPATH", list(reversed(libs)))
        if updated is not None:
            spawn["PYTHONPATH"] = updated
    try:
        proc = subprocess.run(args, capture_output=True, check=False, env=spawn)
    except (OSError, ValueError) as e:  # interpreter missing / unusable env
        if logger:
            logger.warning("env.py could not run: %s (%s)", env_py, type(e).__name__)
        return EnvChanges()
    if proc.returncode != 0:
        if logger:
            logger.warning("env.py failed (exit %s): %s", proc.returncode, env_py)
        return EnvChanges()
    try:
        parsed = _parse_env_json(proc.stdout.decode("utf-8", "surrogateescape"))
    except (json.JSONDecodeError, ValueError) as e:
        if logger:
            logger.warning("env.py output not JSON: %s (%s)", env_py, e)
        return EnvChanges()
    out = EnvChanges()
    for key, value in parsed.items():
        if not _is_valid_env_key(key) or not _is_utf8(key):
            if logger:
                logger.warning("env.py %s: skipped a key that is not a valid variable name", env_py)
            continue
        if value is None:
            out.pop(key, None)
            out.removed.add(key)
            continue
        if not isinstance(value, str):
            if logger:
                logger.warning(
                    "env.py %s: skipped %s (value is a JSON %s, not a string)",
                    env_py, key, type(value).__name__,
                )
            continue
        if "\0" in value:
            if logger:
                logger.warning("env.py %s: skipped %s (value contains NUL)", env_py, key)
            continue
        if not _is_utf8(value):
            if logger:
                logger.warning("env.py %s: skipped %s (value is not UTF-8)", env_py, key)
            continue
        out.removed.discard(key)
        out[key] = value
    return out


def _is_utf8(text: str) -> bool:
    """False for a str holding ``surrogateescape``-decoded bytes that were not
    UTF-8: such a str cannot be encoded back for a child's environment."""
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _is_valid_env_key(key: object) -> bool:
    """A name the OS accepts as an environment variable: a non-empty str with
    no ``=`` and no NUL."""
    return isinstance(key, str) and bool(key) and "=" not in key and "\0" not in key


def _parse_env_json(stdout: str) -> "dict[str, object]":
    """One JSON object, or one JSON object per non-blank line merged in order.

    Raises ``json.JSONDecodeError`` / ``ValueError`` when any line is not an
    object, so a partly-broken script still contributes nothing (the caller
    warns by name) rather than a half-applied change set."""
    text = stdout.strip()
    if not text:
        return {}
    try:
        whole = json.loads(text)
    except json.JSONDecodeError:
        whole = None
    if whole is not None:
        if not isinstance(whole, dict):
            raise ValueError("env.py must output a JSON object")
        return whole
    merged: "dict[str, object]" = {}
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        obj = json.loads(line)
        if not isinstance(obj, dict):
            raise ValueError("env.py must output a JSON object per line")
        merged.update(obj)
    return merged


#: The resolved bash (``None`` = none found), once per process; see find_bash.
_BASH_RESOLVED: "list[Optional[str]]" = []
_BASH_WARNED: "list[bool]" = []


def _windows_bash_candidates() -> "list[str]":
    """Where a Windows bash that runs POSIX shell lives, most specific first:
    beside the ``git`` on PATH (``<root>/cmd/git.exe``,
    ``<root>/<mingw>/bin/git.exe``: ``<root>/bin/bash.exe`` then
    ``<root>/usr/bin/bash.exe``), then the standard install dirs, then
    whatever ``bash`` PATH names -- LAST, because on a stock Windows PATH that
    is ``WindowsApps\\bash.exe`` (or System32's), the WSL launcher."""
    candidates: "list[str]" = []
    found = shutil.which("git", path=os.environ.get("PATH"))
    if found:
        here = Path(found).resolve().parent
        for root in (here.parent, here.parent.parent, here.parent.parent.parent):
            candidates += [str(root / "bin" / "bash.exe"), str(root / "usr" / "bin" / "bash.exe")]
    dirs = [os.environ.get("ProgramFiles"), os.environ.get("ProgramW6432")]
    if os.environ.get("LOCALAPPDATA"):
        dirs.append(os.path.join(os.environ["LOCALAPPDATA"], "Programs"))
    for base in dirs:
        if base:
            candidates += [
                os.path.join(base, "Git", "bin", "bash.exe"),
                os.path.join(base, "Git", "usr", "bin", "bash.exe"),
            ]
    found = shutil.which("bash", path=os.environ.get("PATH"))
    if found:
        candidates.append(found)
    return candidates


def _is_windows_posix_bash(candidate: str) -> bool:
    """True if ``candidate`` is an MSYS2 / Cygwin bash -- one that runs on
    THIS filesystem. The WSL launcher also runs ``bash -c`` (and passes an
    ``echo ok`` proof when a distro is installed), but inside Linux, where the
    Windows path of an env file does not exist; its ``$OSTYPE`` is
    ``linux-gnu``."""
    try:
        proc = subprocess.run(
            [candidate, "-c", 'printf %s "$OSTYPE"'],
            capture_output=True, timeout=30, check=False,
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        return False
    ostype = proc.stdout.decode("ascii", "replace").strip().lower()
    return proc.returncode == 0 and ostype.startswith(("msys", "cygwin"))


def find_bash_on(path: "Optional[str]") -> "Optional[str]":
    """A bash that runs POSIX shell on Windows, looked for only beside a ``git`` found on ``path``
    (which has had every place an agent can write removed), in the standard install directories and
    as a ``bash`` on ``path`` -- never the working directory, never ``os.environ["PATH"]`` -- and
    proved MSYS2 / Cygwin before it is used. Not cached: ``path`` is the caller's."""
    from dotagents import _run

    candidates: "list[str]" = []
    found = _run.which_in("git", path)
    if found:
        here = Path(found).resolve().parent
        for root in (here.parent, here.parent.parent, here.parent.parent.parent):
            candidates += [str(root / "bin" / "bash.exe"), str(root / "usr" / "bin" / "bash.exe")]
    for base in (os.environ.get("ProgramFiles"), os.environ.get("ProgramW6432")):
        if base:
            candidates += [os.path.join(base, "Git", "bin", "bash.exe"), os.path.join(base, "Git", "usr", "bin", "bash.exe")]
    found = _run.which_in("bash", path)
    if found:
        candidates.append(found)
    seen: "set[str]" = set()
    for cand in candidates:
        key = os.path.normcase(cand)
        if key in seen or not os.path.isfile(cand):
            continue
        seen.add(key)
        if _is_windows_posix_bash(cand):
            return cand
    return None


def find_bash(logger=None) -> "Optional[str]":
    """The absolute path of a bash that can source a plain env file, or
    ``None``. Resolved once per process against the REAL environment (not the
    chain's accumulated PATH, which need not contain bash's install dir).

    On POSIX it is ``bash`` on ``PATH``. On Windows a bare ``which`` is wrong
    whenever ``WindowsApps`` precedes Git on PATH -- the usual case in a
    PowerShell -- because that ``bash.exe`` is the WSL launcher; so Git's bash
    beside ``git.exe`` and under the standard install dirs is tried first,
    and every candidate must prove it is MSYS2 / Cygwin
    (:func:`_is_windows_posix_bash`). Warns once when none is found."""
    if not _BASH_RESOLVED:
        if os.name == "nt":
            seen: "set[str]" = set()
            resolved = None
            for cand in _windows_bash_candidates():
                key = os.path.normcase(cand)
                if key in seen or not os.path.isfile(cand):
                    continue
                seen.add(key)
                if _is_windows_posix_bash(cand):
                    resolved = cand
                    break
        else:
            resolved = shutil.which("bash", path=os.environ.get("PATH"))
        _BASH_RESOLVED.append(resolved)
    bash = _BASH_RESOLVED[0]
    if bash is None and logger and not _BASH_WARNED:
        _BASH_WARNED.append(True)
        logger.warning("no usable bash found: plain env files are skipped")
    return bash


def get_env_from_file(
    env_file: Path, base_env: "dict[str, str]", logger=None
) -> EnvChanges:
    """Source a plain env file in bash and return the vars it changed.

    Runs :data:`_SOURCE_SCRIPT`: an ``env -0`` snapshot, ``set -a; source
    <file> || exit 1``, a second snapshot -- in one bash process, so only what
    the file changed differs (an MSYS2 bash's own PATH/HOME/TEMP rewriting
    cancels out), with a changed ``*PATH`` value converted back to Windows form
    under MSYS2 / Cygwin. If no bash is found (:func:`find_bash`), or the
    source FAILS (a missing file, a directory, a syntax error, an ``exit`` in
    the file), the file contributes nothing -- logged by name, never fatal.
    A variable the file ``unset`` is in the result's ``removed``.
    """
    spawn = _spawn_env(base_env)

    bash = find_bash(logger)
    if bash is None:
        return EnvChanges()
    try:
        proc = subprocess.run(
            # The path is bash's `$1`, never spliced into the script: a
            # JSON-quoted path lost non-ASCII characters (`\u00e9`) and
            # expanded `$` / backticks inside the double quotes.
            [bash, "-c", _SOURCE_SCRIPT, "bash", str(env_file)],
            capture_output=True,
            text=False,
            check=False,
            env=spawn,
        )
    except OSError as e:
        if logger:
            logger.warning("cannot source env file (no bash?): %s (%s)", env_file, e)
        return EnvChanges()
    records = proc.stdout.split(b"\0")
    # A file that calls `exit` itself ends the shell before the second
    # snapshot: that is a failure too, not an empty change set.
    if proc.returncode != 0 or _SNAP_AFTER not in records:
        if logger:
            logger.warning("env file source failed: %s", env_file)
        return EnvChanges()
    cut = records.index(_SNAP_AFTER)
    tail = records[cut + 1:]
    native_at = tail.index(_SNAP_NATIVE) if _SNAP_NATIVE in tail else len(tail)
    before = _parse_env_entries(records[:cut])
    after = _parse_env_entries(tail[:native_at])
    native = _parse_env_entries(tail[native_at + 1:])

    changes = EnvChanges(removed=(k for k in before if k not in after))
    for key, value in after.items():
        if key in before and before[key] == value:
            continue
        converted = native.get("A:" + key)
        if converted is not None:
            value = _splice_native(
                converted, native.get("B:" + key), _env_lookup(spawn, key)
            )
        changes[key] = value
    return changes


# --------------------------------------------------------------------------- #
# PATH bins (contract B step 1).
# --------------------------------------------------------------------------- #


def get_bin_paths(scope: Scope) -> "list[Path]":
    """Each STORE's ``bin`` dir in contract-A precedence order, EXCEPT
    project-root. An overlay's directories reach ``PATH`` only through its
    declared ``paths``.

    Uses ``include_missing=True``: a bin dir is offered for every store even
    if absent, and
    :func:`get_environment` prepends ALL of them to ``PATH`` -- including the
    ones that do not exist (so a later-created ``<store>/bin`` is found without
    re-running ``env``). project-root's ``bin`` is explicitly excluded
    (``{"project-root": ""}``): a project's own top-level ``bin`` is not an
    agent bin.
    """
    resolved = scope.paths({"default": "bin", "overlay": "", "project-root": ""}, include_missing=True)
    return [path for _level, path, _root in resolved]


def get_overlay_roots(scope: Scope) -> "list[Path]":
    """The active overlay dirs of the scope (:attr:`Scope.overlays` -- the
    user store's, then the project's, a same-named project overlay shadowing
    the store's copy): exactly the overlays that get a ``<NAME>_OVERLAY_ROOT``."""
    return [overlay.path for overlay in scope.overlays]


def get_path_dirs(scope: Scope) -> "list[Path]":
    """Every dir a session's ``PATH`` gains, lowest precedence first, in the
    order :func:`get_environment` applies them: the directories the active
    overlays declare on ``PATH`` (on this OS), overlay by overlay in
    composition order, then each store's own ``bin`` (absent ones included),
    which lead every overlay's."""
    out: "list[Path]" = []
    for overlay in _ordered(scope.overlays):
        out += declared_paths(overlay, "PATH")
    return out + get_bin_paths(scope)


def get_store_lib_paths(scope: Scope) -> "list[Path]":
    """Each STORE's existing ``lib`` dir, contract-A order, EXCEPT project-root."""
    resolved = scope.paths({"default": "lib", "overlay": "", "project-root": ""}, include_missing=False)
    return [path for _level, path, _root in resolved if path.is_dir()]


def get_lib_paths(scope: Scope) -> "list[Path]":
    """Every agent library dir, lowest precedence first, in the order
    :func:`get_environment` puts them on ``PYTHONPATH``: the existing
    directories the active overlays declare on ``PYTHONPATH`` (``paths``),
    overlay by overlay in composition order, then each store's own ``lib``
    (:func:`get_store_lib_paths`); project-root's ``lib`` is not an agent
    library. What :func:`get_environment` publishes as ``AGENTS_PYTHONPATH``
    (in reverse, highest precedence first) and what command discovery appends
    to ``sys.path``.

    Only dirs that EXIST are returned: a dozen absent entries on a search path
    are noise a reader has to rule out.
    """
    out: "list[Path]" = []
    for overlay in _ordered(scope.overlays):
        out += [p for p in declared_paths(overlay, "PYTHONPATH") if p.is_dir()]
    return out + get_store_lib_paths(scope)


def _prepend_missing(path_entries: "list[str]", new_entries: "list[str]") -> "list[str]":
    """Prepend each new entry not already present.

    Each new entry is inserted at position 0 in iteration order, so a later
    new entry ends up EARLIER.
    """
    for entry in new_entries:
        if entry not in path_entries:
            path_entries.insert(0, entry)
    return path_entries


def _anchored(entry: str) -> bool:
    """A path entry that does not depend on the current directory: absolute,
    or rooted (a Windows ``/x`` or ``\\x`` is drive-relative, and Python 3.13+
    no longer calls it absolute, but it never follows a ``cd``)."""
    return bool(entry) and (os.path.isabs(entry) or entry[0] in "/\\")


def _launcher_path(path: str, venv: "Optional[Path]") -> "Optional[str]":
    """``PATH`` with ``venv``'s launcher dir (``<venv>/overlays``, the
    overlays' ``[scripts]``: :mod:`dotagents._launchers`) first when it
    exists, and every other dotagents venv's taken out: a launcher names its
    own venv's interpreter. ``None`` if nothing changes.

    First, ahead of the levels' ``bin`` dirs too: cmd.exe and PowerShell try
    every ``PATHEXT`` extension in one directory before the next, so a
    ``bin`` holding the script itself (``curl.py``, with ``.PY`` in
    ``PATHEXT``) or a ``.cmd`` of the same name would otherwise win."""
    from dotagents import _launchers

    entries = [e for e in path.split(os.pathsep) if not (e and _launchers.is_launcher_dir(e))] if path else []
    if venv is not None and _launchers.launcher_dir(venv).is_dir():
        entries.insert(0, str(_launchers.launcher_dir(venv)))
    updated = os.pathsep.join(entries)
    return updated if updated != path else None


def _prepended_path_var(osenv: "dict[str, str]", var: str, entries: "list[str]") -> "Optional[str]":
    """The new value of an ``os.pathsep``-joined path var with ``entries``
    prepended (:func:`_prepend_missing` order), or ``None`` if nothing changes.

    ``entries`` always land at the front in that order, even when the inherited
    value already holds some of them elsewhere: precedence is contract A's,
    never the caller's. Empty and relative inherited entries are dropped -- they
    resolve against whatever directory a later command runs in, the same hazard
    as ``.`` on ``PATH``."""
    ours = {os.path.normcase(e) for e in entries}
    current = [
        e for e in (osenv.get(var) or "").split(os.pathsep)
        if _anchored(e) and os.path.normcase(e) not in ours
    ]
    updated = os.pathsep.join(_prepend_missing(current, entries))
    return updated if updated != osenv.get(var, "") else None


# --------------------------------------------------------------------------- #
# Env-file resolution (contract B steps 2 + 3).
# --------------------------------------------------------------------------- #


def resolve_env_files(scope: Scope) -> "list[tuple[str, Path, Optional[Path]]]":
    """The ordered, existing env files: ALL pre-tier then ALL main-tier, for a
    :class:`Scope`.

    Each tier is one contract-A resolution (:meth:`Scope.paths`). Per-level
    filename resolution (contract A point 2): ``pre.env.py``/``pre.env`` and
    ``env.py``/``env`` resolve at every level EXCEPT project-root; the project
    level (``<project>/.agents``) ADDITIONALLY resolves ``pre.local.env`` /
    ``local.env``. Only existing regular FILES are returned (a directory named
    ``env`` -- a common virtualenv name -- is not an env file).

    The project ROOT resolves nothing: the env chain runs at every session
    start, so a checkout's top-level ``env.py`` / ``env`` / ``local.env`` would
    be code a cloned repository runs the moment a session opened in it. A
    user's own local overrides live in ``<project>/.agents/local.env``.
    """
    pre_tier = scope.paths(
        {"default": "pre.env.py", "overlay": "", "project-root": ""},
        {"default": "pre.env", "overlay": "", "project-root": ""},
        {"project": "pre.local.env"},
    )
    main_tier = scope.paths(
        {"default": "env.py", "overlay": "", "project-root": ""},
        {"default": "env", "overlay": "", "project-root": ""},
        {"project": "local.env"},
    )
    return [item for item in pre_tier + main_tier if item[1].is_file()]


# --------------------------------------------------------------------------- #
# Proxy normalization.
# --------------------------------------------------------------------------- #

_PROXY_BASES = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY")
#: Seed order for AGENTS_PROXY when it is unset (webfetch var wins, then global).
_PROXY_SEED_ORDER = (
    "AGENTS_WEBFETCH_PROXY_URL",
    "HTTPS_PROXY",
    "https_proxy",
    "HTTP_PROXY",
    "http_proxy",
    "ALL_PROXY",
    "all_proxy",
)


def apply_proxy_model(osenv: "dict[str, str]") -> "dict[str, str]":
    """Return the proxy changes for ``osenv`` per the proxy model.

    * Seed ``AGENTS_PROXY`` if unset, from the first populated
      :data:`_PROXY_SEED_ORDER` var (webfetch var wins, then the global proxy in
      either case). An existing ``AGENTS_PROXY`` is respected.
    * Mirror every proxy var that ALREADY EXISTS into both cases -- fills only
      the missing case, never introduces a proxy that was not set (so
      ``http_proxy`` is populated from ``HTTP_PROXY``; see the module note on
      httpoxy).
    * ``AGENTS_PROXY`` is NOT fanned into the global ``HTTP_PROXY``.
    """
    changes: "dict[str, str]" = {}

    if not osenv.get("AGENTS_PROXY"):
        for src in _PROXY_SEED_ORDER:
            val = osenv.get(src)
            if val:
                changes["AGENTS_PROXY"] = val
                break

    for base in _PROXY_BASES:
        upper, lower = base, base.lower()
        up_val = osenv.get(upper)
        lo_val = osenv.get(lower)
        if up_val and not lo_val:
            changes[lower] = up_val
        elif lo_val and not up_val:
            changes[upper] = lo_val

    return changes


# --------------------------------------------------------------------------- #
# Overlays: their declared environment (AOS).
# --------------------------------------------------------------------------- #


def _ordered(overlays: "list") -> "list":
    """``overlays`` in composition order: ascending (priority, name, identity)."""
    return sorted(overlays, key=lambda o: o.sort_key)


def declared_paths(overlay, variable: str) -> "list[Path]":
    """The directories ``overlay`` adds to ``variable`` on this OS, absolute:
    its defaults (``bin/`` on ``PATH``, ``lib/python/`` on ``PYTHONPATH``,
    when present and not turned off or replaced), then its ``paths`` in
    declaration order."""
    windows = os.name == "nt"
    want = variable.upper() if windows else variable
    out: "list[Path]" = []
    root = os.path.abspath(str(overlay.path))
    for entry in _aos.paths_of(overlay.document(), _activate.files(overlay)):
        name = entry["variable"].upper() if windows else entry["variable"]
        if name == want and _aos.os_matches(entry, _aos.current_os()):
            found = Path(_aos.resolve_path(root, entry["path"], windows))
            if found not in out:  # an entry listed twice counts once, at its first position
                out.append(found)
    return out


def _run_env_script(overlay, script: "dict", own: "_aos.Environment", ctx: "_aos.Context", *, python: str,
                    logger, base_path: "Optional[str]" = None) -> "Optional[list[tuple[str, Optional[str]]]]":
    """One env script's changes, or None (reported) when it failed: it runs
    as a setup step does, with the environment built so far for its overlay."""
    from dotagents import _run

    env = dict(own.values)
    env["AOS_OVERLAY_ROOT"] = ctx.root
    env["AOS_OVERLAY_NAME"] = overlay.normalized_name
    state = _activate.state_dir(overlay)
    if state is not None:
        state.mkdir(parents=True, exist_ok=True)
        env["AOS_OVERLAY_STATE"] = str(state)
    try:
        argv = _run.interpreter_command(script["interpreter"], python=python, trusted=base_path is not None,
                                        base_path=os.environ.get("PATH") if base_path is None else base_path)
        status, out = _run.run_step(
            argv + [_aos.resolve_path(ctx.root, script["path"], ctx.windows)] + script["args"],
            cwd=ctx.root, env=_spawn_env(env), timeout=script["timeout"], capture=True,
        )
        if status != 0:
            raise _aos.Refused("env-script-failed", script["path"], "exit %d" % status)
        return list(coqui_aos.read_env_script_output(out).items())
    except (_aos.Refused, coqui_aos.Error, _run.InterpreterError, OSError) as exc:
        if logger:
            logger.error("overlay %s: env script %s failed, nothing of it applies (%s)",
                         overlay.name, script["path"], getattr(exc, "detail", "") or exc)
        return None


def _apply_declarations(overlay, osenv: "dict[str, str]", own_base: "dict[str, str]", *, python: str,
                        logger, base_path: "Optional[str]" = None, host_env: "Optional[dict[str, str]]" = None,
                        secret: "Optional[set[str]]" = None, assigned: "Optional[set[str]]" = None,
                        ) -> "Optional[tuple[EnvChanges, list[tuple[str, str]]]]":
    """``overlay``'s declarations applied over ``osenv``: the change set and
    the non-default settings, or None (reported) when they cannot be applied, in which
    case nothing of the overlay applies. Its env scripts run in
    ``own_base`` (the stack as it stands: the base environment, the root
    variables and what the earlier overlays left) with this overlay's
    declarations on top, each with the value it was substituted to over
    ``osenv``.
    ``host_env`` is dotagents' own environment, where the ``env`` provider
    reads (default ``os.environ``). ``secret`` names the variables of
    ``osenv`` that hold a secret, which no placeholder may read; it is
    updated with this overlay's. ``assigned`` gains the variables this overlay
    set, to whatever value."""
    ctx = _activate.context(overlay, host_env=host_env)
    doc = overlay.document()
    windows = os.name == "nt"
    session = _aos.Environment(osenv, windows, secret=secret or ())
    non_defaults: "list[tuple[str, str]]" = []
    try:
        scripts = _aos.apply_overlay(session, doc, ctx, non_defaults)
    except _aos.Refused as refused:
        if logger:
            logger.error("overlay %s: its environment is not applied: %s %s%s", overlay.name, refused.code,
                         refused.subject, " (%s)" % refused.detail if refused.detail else "")
        return None
    own = _aos.Environment(own_base, windows)
    if scripts:
        # The values as substituted for the session, never substituted again;
        # the path additions onto own_base's own lists.
        paths = _aos.paths_of(doc, ctx.files)
        fold = str.upper if windows else str
        listed = {fold(entry["variable"]) for entry in paths}
        for key in session.assigned:
            if fold(key) not in listed and key in session.values:
                own.set(key, session.values[key])
        _aos.apply_paths(own, paths, ctx, [])
    for script in scripts:
        changes = _run_env_script(overlay, script, own, ctx, python=python, logger=logger, base_path=base_path)
        for name, value in changes or ():
            if value is None:
                session.unset(name)
                own.unset(name)
                continue
            if _aos.is_sensitive(name):
                non_defaults.append(("env-sensitive", name))
            session.set(name, value)
            own.set(name, value)
    out = EnvChanges(removed=[k for k in osenv if k not in session.values])
    for key, value in session.values.items():
        if osenv.get(key) != value:
            out[key] = value
    if secret is not None:
        secret.clear()
        secret.update(session.secret)
    if assigned is not None:
        assigned.update(session.assigned)
    return out, non_defaults


def overlay_process_env(scope: Scope, overlay, *, base_env: "Optional[dict[str, str]]" = None,
                        python_scope: "Optional[Scope]" = None, base_path: "Optional[str]" = None,
                        secret: "Optional[set[str]]" = None, assigned: "Optional[set[str]]" = None,
                        logger=None) -> "Optional[dict[str, str]]":
    """The session's environment for a process ``overlay`` runs (its setup, an MCP
    server, a hook): the base environment, dotagents' own variables, every active
    overlay's root variable, every active overlay's declarations stacked in
    composition order (each sees what the earlier ones left, the later one's value on
    top), and this overlay's ``AOS_OVERLAY_*`` variables. None (reported) when
    ``overlay``'s own declarations cannot be applied; another overlay whose cannot
    contributes nothing.

    ``python_scope`` names the scope whose venv supplies ``AGENTS_PYTHON`` (the one every env
    script runs under): a caller that must not run a project's Python gives the user scope, and
    the base environment's own ``AGENTS_PYTHON`` is then not trusted. ``base_path`` is the
    ``PATH`` the interpreters of scripts are found on (default: this process's).

    ``secret`` and ``assigned``, when given, gain the names of the variables that hold a secret and
    of those this function or an overlay set, so a caller can leave out what only the base held."""
    from dotagents import _pyvenv
    from dotagents._run import pycache_prefix

    secret = set() if secret is None else secret
    assigned = set() if assigned is None else assigned
    scope = _absolute_scope(scope)
    env = dict(os.environ if base_env is None else base_env)
    assigned.update(("AGENTS_HOME", "AGENTS_PYTHON", "PYTHONPYCACHEPREFIX"))
    env["AGENTS_HOME"] = str(scope.user_root)
    if python_scope is not None:
        env.pop("AGENTS_PYTHON", None)
        env.pop("AGENTS_PYVENV", None)
    venv = _pyvenv.active_venv(_absolute_scope(python_scope) if python_scope is not None else scope, env)
    if venv is not None:
        env["AGENTS_PYTHON"] = str(_pyvenv.venv_python(venv))
    env.setdefault("AGENTS_PYTHON", sys.executable)
    env.setdefault("PYTHONPYCACHEPREFIX", pycache_prefix(scope.user_root))
    active = {other.normalized_name: other for other in scope.overlays}
    # The overlay whose process this is stands as it was given -- a caller may give a copy (a hook's
    # snapshot), and then no variable names its live directory.
    active[overlay.normalized_name] = overlay
    for other in active.values():
        env[other.root_var] = os.path.abspath(str(other.path))
        assigned.add(other.root_var)
        state = _activate.state_dir(other)
        if state is not None:
            env[_aos.state_variable(other.name)] = str(state)
            assigned.add(_aos.state_variable(other.name))
    host_env = dict(os.environ if base_env is None else base_env)
    for other in _ordered(list(active.values())):
        found = _apply_declarations(other, env, dict(env), python=interpreter(env), logger=logger,
                                    base_path=base_path, host_env=host_env, secret=secret, assigned=assigned)
        if found is None:
            if other is overlay:
                return None
            continue
        changes, _non_defaults = found
        env.update(changes)
        for name in changes.removed:
            env.pop(name, None)
    env["AOS_OVERLAY_ROOT"] = os.path.abspath(str(overlay.path))
    env["AOS_OVERLAY_NAME"] = overlay.normalized_name
    state = _activate.state_dir(overlay)
    if state is not None:
        env["AOS_OVERLAY_STATE"] = str(state)
        env[_aos.state_variable(overlay.name)] = str(state)
        assigned.update(("AOS_OVERLAY_STATE", _aos.state_variable(overlay.name)))
    assigned.update(("AOS_OVERLAY_ROOT", "AOS_OVERLAY_NAME"))
    return env


# --------------------------------------------------------------------------- #
# Assembly (contract B).
# --------------------------------------------------------------------------- #


def _absolute_scope(scope: Scope) -> Scope:
    """``scope`` with every root made absolute (a copy, when any was not)."""
    roots = ("agents_root", "user_root", "project_root", "system_root")
    if all(getattr(scope, r) is None or Path(getattr(scope, r)).is_absolute() for r in roots):
        return scope
    out = copy.copy(scope)
    for r in roots:
        value = getattr(scope, r)
        if value is not None:
            setattr(out, r, Path(os.path.abspath(value)))
    return out


def _same_dir(a: str, b: str) -> bool:
    """True if two path strings name the same directory."""
    try:
        return os.path.normcase(os.path.realpath(a)) == os.path.normcase(os.path.realpath(b))
    except (OSError, ValueError):
        return a == b


def _fire_pre_env(overlays, osenv, own_base, scope, non_defaults, apply, logger, can_refuse=False):
    """Fire the overlays' ``pre-env`` hooks (allowed ones only) and apply their output to ``osenv``
    through ``apply``; each hook that is on is the non-default setting ``hook``, and the ones that are off or
    that the harness cannot fire are logged, never silently. Returns the ``(overlay, plan)``
    list. A guard that fails stops the session with an error where this build can stop one
    (``can_refuse``: `dotagents launch`, before the harness exists); anywhere else the harness is
    already running, so the refusal is reported as ``hook-not-applied`` and nothing of the
    hook applies."""
    from dotagents import _overlay_hooks

    harness = _overlay_hooks.harness_of(osenv.get("AGENTS_HARNESS"))
    try:
        hidden = _overlay_hooks.shadowed_with_hooks(scope)
    except Exception as exc:  # noqa: BLE001 - reported; the hooks that can be found still fire
        hidden = []
        if logger:
            logger.warning("overlay hooks: hook-failed shadow-check %s", type(exc).__name__)
    plans = _overlay_hooks.planned(_ordered(list(overlays) + hidden), harness, scope.user_root, keep_tree=True)
    if hidden and logger:
        logger.warning("overlay hooks: %s", "; ".join("hook-shadowed %s" % o.name for o in hidden))
    if not plans:
        return plans
    windows = os.name == "nt"
    session = _aos.Environment(osenv, windows)
    try:
        reports, _ = _overlay_hooks.pre_env(plans, session, own_base, harness, user_store=scope.user_root)
    except _aos.Refused as refused:
        if can_refuse:
            raise SystemExit("error: the pre-env hook of overlay %s refused the session (hook-refused): see "
                             "`dotagents overlays hooks %s`" % (refused.subject, refused.subject))
        reports = [["hook-not-applied", refused.subject, "pre-env", "refuse"]]
        if logger:
            logger.warning("overlay hooks: %s", _overlay_hooks.describe(reports[0]))
        return plans
    changes = EnvChanges({k: v for k, v in session.values.items() if osenv.get(k) != v},
                         removed=[k for k in osenv if k not in session.values])
    apply(changes)
    for overlay, plan in plans:
        non_defaults.extend((overlay.name, ident, subject) for ident, subject in plan["non_defaults"]
                          if ident == "hook")
        reports = reports + _overlay_hooks.unsupported_reports([(overlay, plan)])
    if logger and reports:
        logger.warning("overlay hooks: %s", "; ".join(_overlay_hooks.describe(r) for r in reports))
    return plans


def get_environment(
    scope: Scope,
    *,
    base_env: "Optional[dict[str, str]]" = None,
    explicit: "Optional[str]" = None,
    logger=None,
    can_refuse_session: bool = False,
) -> EnvChanges:
    """Assemble the env CHANGES (vars this adds/overrides vs ``base_env``) for a
    :class:`Scope`.

    Follows contract B: identity seeded, PATH bins first, the two tiers
    chained (later overrides earlier), then proxy normalization. Returns only
    what changed: the vars set, and in ``removed`` the ``base_env`` vars a
    layer unset (and no later layer set again).
    """
    from dotagents._agents import stamp_identity

    # Absolute roots: every path this emits (the roots, overlay roots, bin and
    # lib dirs) is read by children that may run in another cwd.
    scope = _absolute_scope(scope)
    agents_dir = scope.user_root
    # The project root a user-scope walk pins: the resolved default, so the
    # emitted AGENTS_PROJECT_ROOT still names the project the session is in.
    project_root = scope.project_root or Path(os.path.abspath(project_root_default()))
    global_scope = scope.global_scope

    osenv = dict(base_env if base_env is not None else os.environ)
    host_env = dict(osenv)
    base_keys = frozenset(osenv)
    env = EnvChanges()

    def _apply(changes: "dict[str, str]") -> None:
        for key, value in changes.items():
            env[key] = osenv[key] = value
            env.removed.discard(key)
        for key in getattr(changes, "removed", ()):
            env.pop(key, None)
            osenv.pop(key, None)
            if key in base_keys:
                env.removed.add(key)

    # --- Identity seed --- before the file chain so files can override.
    _apply(stamp_identity(osenv, explicit=explicit, root=project_root))

    def _seed(key: str, value: "Optional[str]") -> None:
        """Only-if-unset: a value already set upstream (user, harness, an
        earlier layer) holds; an empty value is never written."""
        if value and not osenv.get(key):
            _apply({key: value})

    def _set(key: str, value: str) -> None:
        """Always this walk's value."""
        if osenv.get(key) != value:
            _apply({key: value})

    def _pin_walked(key: str, value: str) -> None:
        """The root this walk USED: an inherited value naming the same
        directory holds (no spurious diff); any other is replaced -- a session
        pinned to store A that runs `env --agents-dir B` walked B, and every
        later `context` / `init -g` / `overlays` call must act on B too."""
        current = osenv.get(key)
        if current and _same_dir(current, value):
            return
        _apply({key: value})

    # --- Scope roots --- pin the two scope roots so every command/subprocess agrees:
    # AGENTS_HOME = the user store (agents_dir, ~/.agents by default); AGENTS_PROJECT_ROOT
    # = this project's root (resolve_scope reads it). A user-scope walk (-g)
    # never walked a project, so there AGENTS_PROJECT_ROOT is only a default.
    _pin_walked("AGENTS_HOME", str(agents_dir))
    if scope.project_root is not None:
        _pin_walked("AGENTS_PROJECT_ROOT", str(project_root))
    else:
        _seed("AGENTS_PROJECT_ROOT", str(project_root))
    # --- Interpreter --- AGENTS_PYTHON = the Python dotagents itself is running
    # under, so shims and helper scripts have a known-good default: a bare
    # `python`/`python3` on PATH may be a Store alias stub, an emulated build,
    # a venv's, or absent, while this one demonstrably runs the CLI.
    # `sys.executable` is '' or None under an embedding host: then nothing is
    # exported rather than an empty command name.
    # With a scope venv (`_pyvenv`) it is that venv's interpreter instead: it
    # sees every overlay lib and requirement through its .pth layering. It
    # replaces an inherited value this code would have set (the bare
    # interpreter, or another scope's venv); any other pin holds.
    from dotagents import _pyvenv

    venv = _pyvenv.active_venv(scope, osenv)
    python = str(_pyvenv.venv_python(venv)) if venv is not None else sys.executable
    pinned = osenv.get("AGENTS_PYTHON")
    if python and pinned != python and (
        not pinned or pinned == sys.executable or _pyvenv.is_pyvenv_python(pinned)
    ):
        _apply({"AGENTS_PYTHON": python})
    if venv is not None:
        if osenv.get("AGENTS_PYVENV") != str(venv):
            _apply({"AGENTS_PYVENV": str(venv)})
    elif "AGENTS_PYVENV" in osenv:
        _apply(EnvChanges(removed=["AGENTS_PYVENV"]))
    # --- AGENTS_PYLIB --- where dotagents' own libraries (duho, pathapi)
    # import from for an overlay that builds on them. Set only when dotagents
    # runs from a .pyz: the archive, importable by zipimport. An installed
    # dotagents has them in AGENTS_PYTHON's site-packages already. Never put on
    # PYTHONPATH, which would shadow a project's own copy: a consumer appends
    # it to sys.path when its import fails.
    from dotagents._resources import pyz_archive

    pylib = pyz_archive()
    if pylib and osenv.get(PYLIB_VAR) != pylib:
        _apply({PYLIB_VAR: pylib})

    # --- Overlay roots --- one `<NAME>_OVERLAY_ROOT` per active overlay, set
    # to the copy in play whatever the base environment held (AOS: a root
    # variable names the root the consumer exposes), and `<NAME>_OVERLAY_STATE`
    # for one with a state directory. The same names `dotagents context`
    # expands as placeholders (`Overlay.root_var` is the one naming rule).
    overlays = _ordered(scope.overlays)
    for overlay in overlays:
        _set(overlay.root_var, os.path.abspath(str(overlay.path)))
        state = _activate.state_dir(overlay)
        if state is not None:
            _set(_aos.state_variable(overlay.name), str(state))
    # Python started for an overlay keeps its bytecode outside every overlay
    # root, so no `__pycache__` changes a verified copy.
    from dotagents._run import pycache_prefix

    _seed("PYTHONPYCACHEPREFIX", pycache_prefix(agents_dir))

    # Libs a previous walk listed (another scope's, before a `cd`) leave
    # PYTHONPATH before this walk adds its own.
    stale = {
        os.path.normcase(p) for p in (osenv.get("AGENTS_PYTHONPATH") or "").split(os.pathsep) if p
    }
    inherited = osenv.get("PYTHONPATH") or ""
    kept = [e for e in inherited.split(os.pathsep) if e and os.path.normcase(e) not in stale]
    if os.pathsep.join(kept) != inherited:
        if kept:
            _apply({"PYTHONPATH": os.pathsep.join(kept)})
        else:
            _apply(EnvChanges(removed=["PYTHONPATH"]))

    # --- The stores' env files, chained, later-overrides-earlier, in two
    # tiers: every store's pre.* files now, before any overlay, so an
    # overlay's env file or script sees what they set; every store's main
    # files after the overlays. One broken layer contributes nothing; it
    # never takes the rest of the env with it (the hooks send stderr to
    # /dev/null, so a crash here would silently empty every session).
    # Logged by file name only.
    def _run_tier(files: "list[tuple[str, Path, Optional[Path]]]") -> None:
        for level, path, _root in files:
            try:
                if path.suffix == ".py":
                    changes = get_env_from_py(
                        path, osenv, level=level, global_scope=global_scope, logger=logger
                    )
                else:
                    changes = get_env_from_file(path, osenv, logger=logger)
            except Exception as e:  # noqa: BLE001 - see above
                if logger:
                    logger.warning("env layer skipped: %s (%s)", path, type(e).__name__)
                continue
            _apply(changes)

    # --- Contract B step 1: the stores' bins onto PATH, their libs onto
    # PYTHONPATH and every lib into AGENTS_PYTHONPATH. Applied before the
    # stores' pre.* files, which may run a store's tool or import its lib as
    # its main files can, and again after the overlays, so the stores' dirs
    # lead every overlay's.
    def _store_paths() -> None:
        bin_paths = [str(p) for p in get_bin_paths(scope)]
        updated = _prepended_path_var(osenv, "PATH", bin_paths)
        if updated is not None:
            _apply({"PATH": updated})
        updated = _launcher_path(osenv.get("PATH", ""), venv if venv is not None
                                 and osenv.get("AGENTS_PYTHON") == str(_pyvenv.venv_python(venv)) else None)
        if updated is not None:
            _apply({"PATH": updated})
        # Every lib -- the stores' and the overlays' declared PYTHONPATH
        # directories -- listed in AGENTS_PYTHONPATH, highest precedence first,
        # for a process that builds its own path (an env.py, a launcher,
        # command discovery).
        lib_paths: "list[str]" = []
        for p in reversed(get_lib_paths(scope)):
            if str(p) not in lib_paths:
                lib_paths.append(str(p))
        if lib_paths:
            if osenv.get("AGENTS_PYTHONPATH") != os.pathsep.join(lib_paths):
                _apply({"AGENTS_PYTHONPATH": os.pathsep.join(lib_paths)})
        elif "AGENTS_PYTHONPATH" in osenv:
            _apply(EnvChanges(removed=["AGENTS_PYTHONPATH"]))
        # A store's own lib on PYTHONPATH, unless the scope venv's .pth already
        # layers it: the venv's interpreter (AGENTS_PYTHON) imports it anyway,
        # and no other Python in the session should.
        layered = {
            os.path.normcase(e) for e in (_pyvenv.read_state(venv).get("pth") or [] if venv else [])
        }
        store_libs = [str(p) for p in reversed(get_store_lib_paths(scope))]
        on_path = [p for p in store_libs if os.path.normcase(p) not in layered]
        current = osenv.get("PYTHONPATH") or ""
        pythonpath = _prepended_path_var({"PYTHONPATH": current}, "PYTHONPATH", list(reversed(on_path)))
        if pythonpath is not None and pythonpath != current:
            if pythonpath:
                _apply({"PYTHONPATH": pythonpath})
            elif "PYTHONPATH" in osenv:
                _apply(EnvChanges(removed=["PYTHONPATH"]))

    _store_paths()
    env_files = resolve_env_files(scope)
    main_tier = [item for item in env_files if not item[1].name.startswith("pre.")]
    _run_tier([item for item in env_files if item[1].name.startswith("pre.")])

    # --- AOS: each active overlay's env files, env, paths and env scripts
    # (declared or default, unless its store turned them off), in composition
    # order (priority, name, identity). An overlay whose declarations cannot
    # be applied contributes nothing.
    non_defaults: "list[tuple[str, str, str]]" = []
    python_now = osenv.get("AGENTS_PYTHON") or sys.executable
    # Before any overlay's declarations: what the `pre-env` hooks start from.
    own_base = dict(osenv)
    # Variables an overlay took from a secret reference: no later placeholder reads them.
    secret: "set[str]" = set()
    # Hooks: the `pre-env` ones fire here, themselves, on every harness; the others fire where
    # the harness calls them (`dotagents hook`). What cannot fire here is reported.
    hook_plans = _fire_pre_env(overlays, osenv, own_base, scope, non_defaults, _apply, logger,
                               can_refuse_session)
    for overlay in overlays:
        if not _activate.is_pinned(overlay):
            non_defaults.append((overlay.name, "unpinned", ""))
        found = _apply_declarations(overlay, osenv, dict(osenv), python=python_now, logger=logger,
                                    host_env=host_env, secret=secret)
        if found is None:
            continue
        changes, overlay_non_defaults = found
        _apply(changes)
        non_defaults += [(overlay.name, ident, subject) for ident, subject in overlay_non_defaults]
    _activate.report(logger, non_defaults)

    _store_paths()

    # --- Contract B steps 2-5: the stores' main tier, after the overlays, so a
    # store's env files read and override what an overlay set. ---
    _run_tier(main_tier)

    # --- Proxy normalization --- after the chain so file-set proxies
    #     are normalized too.
    _apply(apply_proxy_model(osenv))

    return env


def get_diff(
    scope: Scope,
    *,
    base_env: "Optional[dict[str, str]]" = None,
    explicit: "Optional[str]" = None,
    logger=None,
) -> EnvChanges:
    """Only the assembled vars that differ from ``base_env`` (current env).

    ``get_environment`` already returns changes vs ``base_env``, so the diff is
    the subset whose value actually differs from the base, plus the base vars
    a layer unset (``removed``).
    """
    base = dict(base_env if base_env is not None else os.environ)
    full = get_environment(
        scope,
        base_env=base,
        explicit=explicit,
        logger=logger,
    )
    return EnvChanges(
        {k: v for k, v in full.items() if k not in base or base[k] != v},
        removed=(k for k in full.removed if k in base),
    )


# --------------------------------------------------------------------------- #
# Rendered-output cache (the per-call env loaders).
# --------------------------------------------------------------------------- #

#: The longest a cached rendering is reused, even with every tracked input
#: unchanged: an ``env.py`` may read something the key cannot see (a secret
#: store, the clock), so its output is re-derived at least this often.
ENV_CACHE_TTL = 300.0

#: How far in the future a cache file's mtime may be and still count as fresh.
#: On Windows before Python 3.13 ``time.time()`` reads a clock that ticks every
#: ~15.6 ms while NTFS stamps files from a precise one, so a file read back at
#: once can be dated slightly after "now". Beyond this, the clock moved back.
_ENV_CACHE_CLOCK_SLACK = 2.0

#: Every env-file name the two tiers resolve (see :func:`resolve_env_files`).
_ENV_FILE_NAMES = (
    {"default": "pre.env.py", "overlay": "", "project-root": ""},
    {"default": "pre.env", "overlay": "", "project-root": ""},
    {"project": "pre.local.env"},
    {"default": "env.py", "overlay": "", "project-root": ""},
    {"default": "env", "overlay": "", "project-root": ""},
    {"project": "local.env"},
)


def _stat_sig(path: Path) -> str:
    try:
        st = os.stat(str(path))
    except OSError:
        return "-"
    return "%d:%d:%d:%d" % (st.st_mode, st.st_ino, st.st_mtime_ns, st.st_size)


def _tree_sig(path: Path) -> "list[str]":
    """One entry per file under a ``lib`` dir: an ``env.py`` imports from it."""
    out = []
    for dirpath, dirnames, filenames in os.walk(str(path)):
        dirnames[:] = sorted(d for d in dirnames if d != "__pycache__")
        for name in sorted(filenames):
            full = os.path.join(dirpath, name)
            out.append("%s %s" % (full, _stat_sig(Path(full))))
    return out


def env_cache_key(scope: Scope, base_env: "dict[str, str]", *parts: str) -> str:
    """A digest of everything an assembly for ``scope`` over ``base_env`` reads
    that can be checked without running it: the scope's roots, the cwd, the
    interpreter and this package's version, the installed overlays, every
    env-file candidate's existence/mtime/size, every file under an existing
    ``lib`` dir, the whole base environment, and the caller's ``parts`` (the
    output format and mode)."""
    import hashlib

    from dotagents import __version__
    from dotagents._resources import pyz_archive

    scope = _absolute_scope(scope)
    items = [
        __version__, sys.executable or "", pyz_archive() or "", os.getcwd(), scope.level,
        str(scope.user_root), str(scope.agents_root), str(scope.project_root),
        str(scope.system_root), *parts,
    ]
    items += ["overlay %s %s" % (o.name, o.path) for o in scope.overlays]
    items += [
        "%s %s %s" % (level, path, _stat_sig(path))
        for level, path, _root in scope.paths(*_ENV_FILE_NAMES, include_missing=True)
    ]
    for _level, path, _root in scope.paths({"default": "lib", "overlay": "", "project-root": ""},
                                           include_missing=True):
        items.append("lib %s %s" % (path, _stat_sig(path)))
        if path.is_dir():
            items += _tree_sig(path)
    # An overlay's environment is its manifest, the env files it names and
    # its store's settings (pins, grants); its declared libs are walked like
    # a store's.
    from dotagents._sources import registry_files

    items += ["registry %s %s" % (path, _stat_sig(path)) for path in registry_files(*scope.stores)]
    for overlay in scope.installed_overlays:
        for manifest in overlay.manifest_paths:
            items.append("manifest %s %s" % (manifest, _stat_sig(manifest)))
        for rel in ("bin", "lib"):
            items.append("default %s %s" % (overlay.path / rel, _stat_sig(overlay.path / rel)))
        items.append("record %s %s" % (overlay.install_record_path, _stat_sig(overlay.install_record_path)))
        # An overlay is activated only for the digest it was prepared for.
        items.append("prepared %s %s" % (overlay.preparation_path(), _stat_sig(overlay.preparation_path())))
        doc = overlay.document()
        for entry in doc.get("env_files", []):
            rel = entry if isinstance(entry, str) else entry["path"]
            path = overlay.path.joinpath(*rel.split("/"))
            items.append("env_file %s %s" % (path, _stat_sig(path)))
        for path in declared_paths(overlay, "PYTHONPATH"):
            if path.is_dir():
                items += _tree_sig(path)
    # A venv sync (`_pyvenv`) changes AGENTS_PYTHON and what stays off PYTHONPATH.
    from dotagents import _pyvenv

    items += [
        "venv %s %s" % (store, _stat_sig(_pyvenv.venv_dir(store) / _pyvenv.STATE_FILE))
        for store in scope.stores
    ]
    # The builds of the dependency environments, on PYTHONPATH and NODE_PATH.
    from dotagents import _deps

    items += _deps.signature(scope)
    items += sorted("%s=%s" % kv for kv in base_env.items())
    h = hashlib.sha256()
    for item in items:
        h.update(item.encode("utf-8", "surrogatepass") + b"\0")
    return h.hexdigest()


def _env_cache_dir(scope: Scope) -> Path:
    return Path(scope.user_root) / ".cache" / "env"


def read_env_cache(scope: Scope, key: str, *, now: "Optional[float]" = None) -> "Optional[str]":
    """The rendering cached under ``key``, or None when there is none or it is
    older than :data:`ENV_CACHE_TTL`."""
    import time

    path = _env_cache_dir(scope) / key
    try:
        age = (time.time() if now is None else now) - os.stat(str(path)).st_mtime
        if age < -_ENV_CACHE_CLOCK_SLACK or age >= ENV_CACHE_TTL:
            return None
        with open(str(path), encoding="utf-8", newline="") as fh:
            return fh.read()
    except (OSError, UnicodeDecodeError):
        return None


def write_env_cache(scope: Scope, key: str, text: str) -> None:
    """Store a rendering (it holds env VALUES: written owner-only, through a
    private temp file) and drop entries past :data:`ENV_CACHE_TTL`. Never
    fails the caller: a store that cannot be written just is not cached."""
    import time

    from dotagents._fs import write_text_lf

    cache = _env_cache_dir(scope)
    try:
        cache.mkdir(parents=True, exist_ok=True, mode=0o700)
        write_text_lf(cache / key, text, atomic=True)
        cutoff = time.time() - ENV_CACHE_TTL
        for entry in os.scandir(str(cache)):
            if entry.name != key and entry.is_file() and entry.stat().st_mtime < cutoff:
                os.unlink(entry.path)
    except OSError:
        pass
