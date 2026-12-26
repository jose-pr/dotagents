"""A project's context files: ``AGENTS.md`` and its like in each directory from the project root to
the working directory, and in each directory's ``.agents`` one, in the order a later file overrides
an earlier one."""

from __future__ import annotations

import os
import re
from pathlib import PurePath
from typing import Iterable, List, NamedTuple, Optional, Sequence, Tuple

from ._fs import FileKind, FileSystem

__all__ = ["ContextFiles", "context_files"]

_DEFAULT_DIRECTORIES = (".agents",)
_DEFAULT_PATTERNS = ("AGENTS.md", "AGENTS.*.md")
_LOCAL = re.compile(r"^.+\.local\.[^.]+$", re.DOTALL)


class ContextFiles(NamedTuple):
    """What ``context_files`` finds."""

    files: "List[PurePath]"
    """The files to feed, in order: a later file overrides an earlier one."""
    skipped: "List[PurePath]"
    """The files of the walk that the harness loads itself, in the same order."""
    ignored: "List[str]"
    """The entries of ``AGENTS_DIR`` and ``AGENTS_CONTEXT`` that are not valid, as written."""
    levels: "List[PurePath]"
    """The levels this answer covers: the walk without the levels already delivered."""


def context_files(
    fs: FileSystem,
    root: "Optional[PurePath]",
    cwd: PurePath,
    *,
    agents_dir: "Optional[str]" = None,
    agents_context: "Optional[str]" = None,
    separator: "Optional[str]" = None,
    native: "Iterable[str]" = (),
    delivered: "Iterable[PurePath]" = (),
) -> ContextFiles:
    """The project's context files for the working directory ``cwd``, read through ``fs``.

    ``root`` is the project root, ``None`` when the session has none. ``agents_dir`` and
    ``agents_context`` are the values of ``AGENTS_DIR`` and ``AGENTS_CONTEXT``, ``None`` when unset,
    and ``separator`` is the separator of their lists (the platform's ``os.pathsep`` by default).
    ``native`` holds the paths, relative to a level's directory and written with ``/``, that the
    harness loads itself; ``delivered`` the levels a session has already received.

    The levels are the root and each directory below it down to ``cwd``; a working directory outside
    the root, or no root, is one level. A level's files come as the specification's *Project context
    files* section orders them: the files that are not local, place by place (the directory, then
    each ``AGENTS_DIR`` entry), then the local files. A link to a file is a context file and a link
    to a directory is not.
    """
    sep = os.pathsep if separator is None else separator
    directories, bad_directories = _entries(agents_dir, sep, _DEFAULT_DIRECTORIES, True)
    patterns, bad_patterns = _entries(agents_context, sep, _DEFAULT_PATTERNS, False)
    done = list(delivered)
    levels = [level for level in _walk(root, cwd, directories) if level not in done]
    skip = set(native)
    files: "List[PurePath]" = []
    skipped: "List[PurePath]" = []
    for level in levels:
        for local in (False, True):
            for directory in (None, *directories):
                place = level if directory is None else level / directory
                for name in _names_in(fs, place, patterns, local):
                    path = place / name
                    if not _is_context_file(fs, path):
                        continue
                    relative = name if directory is None else f"{directory}/{name}"
                    (skipped if relative in skip else files).append(path)
    return ContextFiles(files, skipped, bad_directories + bad_patterns, levels)


def _entries(
    value: "Optional[str]", separator: str, default: "Sequence[str]", directory: bool
) -> "Tuple[List[str], List[str]]":
    kept: "List[str]" = []
    ignored: "List[str]" = []
    for entry in (value or "").split(separator):
        if entry == "":
            continue
        if "/" in entry or "\\" in entry or (directory and entry in (".", "..")):
            ignored.append(entry)
        elif entry not in kept:
            kept.append(entry)
    return (kept or list(default)), ignored


def _walk(root: "Optional[PurePath]", cwd: PurePath, directories: "Sequence[str]") -> "List[PurePath]":
    if root is None:
        return [cwd]
    try:
        below = cwd.relative_to(root)
    except ValueError:
        return [cwd]
    levels = [root]
    at = root
    for part in below.parts:
        at = at / part
        if part not in directories:
            levels.append(at)
    return levels


def _names_in(fs: FileSystem, place: PurePath, patterns: "Sequence[str]", local: bool) -> "List[str]":
    try:
        listed = fs.list(place)
    except OSError:
        return []
    names = sorted(
        (name for name in listed if bool(_LOCAL.match(name)) is local),
        key=lambda name: name.encode("utf-8", "surrogateescape"),
    )
    found: "List[str]" = []
    for pattern in patterns:
        compiled = re.compile(".*".join(re.escape(part) for part in pattern.split("*")), re.DOTALL)
        for name in names:
            if name not in found and compiled.fullmatch(name):
                found.append(name)
    return found


def _is_context_file(fs: FileSystem, path: PurePath) -> bool:
    try:
        kind = fs.metadata(path).kind
    except OSError:
        return False
    if kind is FileKind.FILE:
        return True
    if kind is not FileKind.SYMLINK:
        return False
    try:
        fs.list(path)
    except OSError:
        return True
    return False
