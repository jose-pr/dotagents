"""What a plan, finding or record needs before it may be closed.

A close carries at least one piece of evidence: commits on origin's default branch, the owner's own words with their
date, or the record the work moved to. A record that names a platform, a device or a live service also says where it
was verified when the evidence is commits.

Standard library only; Python 3.9 or later.
"""

from __future__ import annotations

import datetime
import os
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

#: Frontmatter keys a close writes, removed again when the record is reopened.
FIELDS = ("commits", "commit_repo", "owner_quote", "owner_date", "moved_to", "verified", "offline")

#: Statuses that end a record's life; reaching one needs evidence.
CLOSING = frozenset((
    "done", "completed", "processed", "closed", "resolved", "superseded", "declined", "wontfix", "duplicate",
    "rejected", "withdrawn", "archive", "archived",
))

#: What makes a record one whose result has to be run somewhere: the label and the pattern that finds it.
PLACES = (
    ("macOS", r"(?i)\bmac ?os(?: ?x)?\b|\bos x\b|\bdarwin\b"),
    ("Linux desktop", r"(?i)\blinux desktop\b"),
    ("Windows", r"\bWindows\b"),
    ("Android", r"(?i)\bandroid\b|\bwaydroid\b"),
    ("iOS", r"\biOS\b|\biPhone\b|\biPad\b"),
    ("a device", r"(?i)\bdevices?\b"),
    ("a live service", r"(?i)\b(?:live|real|production) (?:server|service|instance|host|site|account|cluster)s?\b"),
    ("CI", r"\bCI\b"),
)

_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,64}$")
_DATE_RE = re.compile(r"^\d{4}-\d\d-\d\d$")
_REPO_NAME_RE = re.compile(r"^([\w.-]{2,}):(.+)$")
_RESOLUTION_RE = re.compile(r"(?ms)^## Resolution\b.*?(?=^## (?!Resolution)|\Z)")

_STORE_STATUSES = {
    "findings": ("", "active", "review", "processed"),
    "plans": ("", "draft", "ready", "review", "executing", "on-hold", "completed"),
    "decisions": ("", "proposed", "decided"),
}


def fail(message: str) -> SystemExit:
    return SystemExit("error: " + message)


@dataclass
class Evidence:
    """What the caller offers for a close."""

    commits: "list[str]" = field(default_factory=list)
    owner: str = ""
    date: str = ""
    moved_to: str = ""
    verified: str = ""
    offline: bool = False
    repo: Optional[Path] = None

    def given(self) -> bool:
        return bool(self.commits or self.owner or self.date or self.moved_to or self.verified or self.repo)


# -- git -----------------------------------------------------------------------------------------------------


def git(repo: Path, *args: str, timeout: int = 120) -> "subprocess.CompletedProcess[str]":
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    try:
        return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, encoding="utf-8",
                              errors="replace", env=env, timeout=timeout)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(args, 124, "", "git %s timed out" % args[0])
    except OSError as error:
        return subprocess.CompletedProcess(args, 127, "", str(error))


def is_repo(path: Path) -> bool:
    return git(path, "rev-parse", "--git-dir").returncode == 0


def project_dir(records_root: Path) -> Path:
    """The repository a store's records are about: the directory that holds its `.agents/`, else `.agents/` itself."""
    root = Path(records_root).absolute()
    for parent in (root, *root.parents):
        if parent.name == ".agents":
            return parent.parent if is_repo(parent.parent) else parent
    return root


def default_ref(repo: Path, *, online: bool) -> str:
    """`origin/<default branch>`, or "" when it cannot be told."""
    head = git(repo, "symbolic-ref", "-q", "--short", "refs/remotes/origin/HEAD").stdout.strip()
    names = [head] if head else []
    if not head and online:
        match = re.search(r"^ref: refs/heads/(\S+)\s+HEAD$", git(repo, "ls-remote", "--symref", "origin", "HEAD").stdout,
                          re.MULTILINE)
        if match:
            names.append("origin/" + match.group(1))
    for name in names + ["origin/main", "origin/master"]:
        if git(repo, "rev-parse", "-q", "--verify", "refs/remotes/%s^{commit}" % name).returncode == 0:
            return name
    return ""


def resolve_commits(repo: Path, commits: "list[str]", *, offline: bool) -> "list[str]":
    """The full ids of `commits`, each of which must be on origin's default branch."""
    if not is_repo(repo):
        raise fail("%s is not a git repository, so no commit can be checked (--repo DIR names another)" % repo)
    if "origin" not in git(repo, "remote").stdout.split():
        raise fail("%s has no `origin` remote: a commit that is nowhere else does not close a record" % repo)
    if not offline:
        fetched = git(repo, "fetch", "--quiet", "--prune", "origin")
        if fetched.returncode:
            raise fail("`git fetch origin` failed in %s: %s. Retry, or pass --offline to check against the refs "
                       "already fetched" % (repo, " ".join(fetched.stderr.split())))
    ref = default_ref(repo, online=not offline)
    if not ref:
        raise fail("cannot tell origin's default branch in %s (try `git remote set-head origin -a`)" % repo)
    full: "list[str]" = []
    for given in commits:
        given = given.strip()
        if not _SHA_RE.match(given):
            raise fail("%r is not a commit id (7 or more hex digits); a branch or tag name does not count" % given)
        sha = git(repo, "rev-parse", "-q", "--verify", given + "^{commit}").stdout.strip()
        if not sha or not sha.startswith(given.lower()):
            raise fail("commit %s is not in %s" % (given, repo))
        if git(repo, "merge-base", "--is-ancestor", sha, ref).returncode:
            raise fail("commit %s is not on %s: push it to the default branch first (or leave the record open)"
                       % (given, ref))
        full.append(sha)
    return full


# -- moved-to ------------------------------------------------------------------------------------------------


def _record_file(path: Path) -> Optional[Path]:
    if path.is_dir():
        path = path / "README.md"
    if path.is_file() and path.suffix.lower() == ".md":
        return path
    return None


def _moved_within_store(path: Path) -> Optional[Path]:
    """The record `path` named before it changed status folder."""
    parts = path.parts
    for i in range(len(parts) - 1, -1, -1):
        statuses = _STORE_STATUSES.get(parts[i])
        if statuses:
            store = Path(*parts[: i + 1])
            tail = parts[i + 1:]
            if tail and tail[0] in statuses:
                tail = tail[1:]
            if not tail:
                return None
            for status in statuses:
                found = _record_file(store.joinpath(status, *tail))
                if found:
                    return found
            return None
    return None


def find_target(target: str, records_root: Path) -> Optional[Path]:
    """The record file `target` (a path, or `repo:name`) names, or None."""
    project = project_dir(records_root)
    if project.name == ".agents":
        project = project.parent
    text = target.strip()
    match = _REPO_NAME_RE.match(text)
    if match:
        repo_name, name = match.group(1), match.group(2).strip()
        name = name[:-3] if name.endswith(".md") else name
        for repo in (project.parent / repo_name, Path(repo_name).expanduser(),
                     project if project.name == repo_name else None):
            if repo is None or not repo.is_dir():
                continue
            for kind, statuses in _STORE_STATUSES.items():
                for status in statuses:
                    base = repo / ".agents" / kind / status
                    for candidate in (base / (name + ".md"), base / name):
                        found = _record_file(candidate)
                        if found:
                            return found
        return None
    path = Path(text).expanduser()
    bases = [path] if path.is_absolute() else [
        project / path, project / ".agents" / path, Path(records_root) / path, Path(records_root).parent / path,
        Path.cwd() / path]
    for candidate in bases:
        found = _record_file(candidate)
        if found:
            return found
    for candidate in bases:
        found = _moved_within_store(candidate.absolute())
        if found:
            return found
    return None


def _check_target(target: str, records_root: Path, self_path: Optional[Path]) -> str:
    """`target` as it is to be recorded, after checking it names another record that is open or done."""
    found = find_target(target, records_root)
    if found is None:
        raise fail("--moved-to %r: no such record (give a record's path, or repo:name)" % target)
    if self_path is not None and os.path.samefile(str(found), str(self_path)):
        raise fail("--moved-to %r is the record being closed" % target)
    parts = found.parts
    for i in range(len(parts) - 2, -1, -1):
        statuses = _STORE_STATUSES.get(parts[i])
        if statuses:
            folder = parts[i + 1] if i + 2 < len(parts) else ""
            if folder not in statuses and not (found.name == "README.md" and i + 3 == len(parts)):
                raise fail("--moved-to %r is in %s/%s: the target must be open or done" % (target, parts[i], folder))
            break
    if _REPO_NAME_RE.match(target.strip()):
        return target.strip()
    project = project_dir(records_root)
    if project.name == ".agents":
        project = project.parent
    try:
        return found.absolute().relative_to(project).as_posix()
    except ValueError:
        return found.absolute().as_posix()


# -- the check -----------------------------------------------------------------------------------------------


def places_named(text: str) -> "list[str]":
    """The platforms, devices and live services `text` names, leaving out earlier resolutions."""
    text = _RESOLUTION_RE.sub("", text)
    return [label for label, pattern in PLACES if re.search(pattern, text)]


def _refusal(name: str, review: str) -> str:
    return ("closing %s needs evidence: --commit SHA (on origin's default branch), --owner \"<their words>\" "
            "--date YYYY-MM-DD, or --moved-to <record path or repo:name>. Your own judgement that nothing needs "
            "changing is not evidence: leave it for the owner with `%s` (waiting on the owner)" % (name, review))


def check_close(
    evidence: Optional[Evidence],
    *,
    name: str,
    text: str,
    records_root: Path,
    review: str,
    self_path: Optional[Path] = None,
) -> "tuple[dict[str, Any], str]":
    """Refuse (SystemExit) or return the frontmatter fields and the Markdown that record what `name` closed on."""
    ev = evidence or Evidence()
    quote = ev.owner.strip("\r\n")
    if not (ev.commits or quote.strip() or ev.moved_to.strip()):
        raise fail(_refusal(name, review))
    if quote.strip() and not ev.date.strip():
        raise fail("--owner needs --date YYYY-MM-DD: the day the owner said it")
    if ev.date.strip():
        if not quote.strip():
            raise fail("--date goes with --owner")
        try:
            if not _DATE_RE.match(ev.date.strip()):
                raise ValueError
            datetime.date.fromisoformat(ev.date.strip())
        except ValueError:
            raise fail("--date is YYYY-MM-DD, not %r" % ev.date) from None

    fields: "dict[str, Any]" = {}
    lines: "list[str]" = []
    if ev.commits:
        repo = Path(ev.repo).expanduser().absolute() if ev.repo else project_dir(records_root)
        fields["commits"] = resolve_commits(repo, list(ev.commits), offline=ev.offline)
        if ev.repo:
            fields["commit_repo"] = repo.as_posix()
        if ev.offline:
            fields["offline"] = True
        lines += ["- commit %s%s" % (sha, " (checked offline)" if ev.offline else "") for sha in fields["commits"]]
    if quote.strip():
        fields["owner_quote"] = quote
        fields["owner_date"] = ev.date.strip()
        lines.append("- owner, %s:\n%s" % (ev.date.strip(), "\n".join("  > " + q for q in quote.splitlines())))
    if ev.moved_to.strip():
        fields["moved_to"] = _check_target(ev.moved_to, records_root, self_path)
        lines.append("- moved to %s" % fields["moved_to"])

    named = places_named(text)
    verified = " ".join(ev.verified.split())
    if named and fields.get("commits") and not quote.strip() and not verified:
        raise fail("%s names %s: pass --verified \"<where it ran>\", or keep the record open and tag what it waits "
                   "for. If the name is incidental, say so in --verified" % (name, ", ".join(named)))
    if verified:
        fields["verified"] = verified
        lines.append("- verified: %s" % verified)
    return fields, "Closed on:\n\n" + "\n".join(lines)


def summary_line(fields: "dict[str, Any]") -> str:
    """The evidence on one line, for a plan's `outcome`."""
    parts = ["commit " + sha[:10] for sha in fields.get("commits", [])]
    if fields.get("owner_quote"):
        parts.append('owner %s: "%s"' % (fields["owner_date"], " ".join(fields["owner_quote"].split())))
    if fields.get("moved_to"):
        parts.append("moved to " + fields["moved_to"])
    if fields.get("verified"):
        parts.append("verified: " + fields["verified"])
    return "; ".join(parts)
