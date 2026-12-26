"""The lines of a Python requirements file as pip reads them, and the grammar a line must match.

Everything that looks at a requirements file reads it through ``requirement_lines`` and
``split_options``, so no two answers about one file come from two readings of it.
"""

from __future__ import annotations

import re
from typing import Iterator, List, NamedTuple, Optional, Tuple

from ._errors import Class, Error

__all__ = ["check_requirements"]

_BLANKS = " \t"

#: The endings pip takes for an archive's, so that ``tool.whl`` and ``tool==1+a.zip`` are files.
_ARCHIVES = (
    ".whl",
    ".zip",
    ".tar",
    ".tgz",
    ".tbz",
    ".txz",
    ".tlz",
    ".tar.gz",
    ".tar.bz2",
    ".tar.xz",
    ".tar.lz",
    ".tar.lzma",
)

# One token each, matched where the last one ended: no pattern here can backtrack over its input.
_BLANK = re.compile(r"[ \t]*")
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_OPERATOR = re.compile(r"===|~=|==|!=|<=|>=|<|>")
_VERSION = re.compile(r"[A-Za-z0-9._*+!-]+")
_WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_.]*")
# A marker's string holds any character but its own quotation mark, as pip's parser reads it.
_TEXT = re.compile(r"'[^']*'|\"[^\"]*\"")
_HASH = re.compile(r"[A-Za-z0-9]+:.+")
_LOCK_HASH = re.compile(r"sha256:[0-9A-Fa-f]{64}")
# The only form of variable pip expands.
_VARIABLE = re.compile(r"\$\{[A-Z0-9_]+\}")


class Requirement(NamedTuple):
    """One requirement: its name normalized as PEP 503 does, its version clauses as ``(operator,
    version)``, and its hashes as ``algorithm:digest``."""

    name: str
    clauses: "List[Tuple[str, str]]"
    hashes: "List[str]"

    @property
    def version(self) -> "Optional[str]":
        """The version the first clause pins with ``==`` or ``===``."""
        if self.clauses and self.clauses[0][0] in ("==", "==="):
            return self.clauses[0][1]
        return None


class Refusal(Exception):
    """Why a line is no requirement, in words that hold none of its text."""


def requirement_lines(text: str) -> "Iterator[Tuple[int, str]]":
    """Each line pip acts on, with the number of the line it starts on.

    A line ends at every boundary ``str.splitlines`` knows. One that ends in a backslash continues in
    the next, unless it is only a comment. A comment starts at a ``#`` that opens the line or follows
    white space. What is left is trimmed, and a line with nothing left is dropped. A byte-order mark
    that opens the text is dropped first, as pip drops it.
    """
    if text.startswith("\ufeff"):
        text = text[1:]
    held: "List[str]" = []
    first = 0
    for number, line in enumerate(text.splitlines(), 1):
        comment = line.lstrip().startswith("#")
        if not held:
            first = number
        if line.endswith("\\") and not comment:
            held.append(line[:-1])
            continue
        # White space before a comment line keeps its ``#`` a comment once joined.
        held.append(" " + line if comment else line)
        yield from _uncommented(first, "".join(held))
        held = []
    if held:
        yield from _uncommented(first, "".join(held))


def _uncommented(number: int, line: str) -> "Iterator[Tuple[int, str]]":
    at = line.find("#")
    while at > 0 and not line[at - 1].isspace():
        at = line.find("#", at + 1)
    line = (line if at < 0 else line[:at]).strip()
    if line:
        yield number, line


def split_options(line: str) -> "Tuple[str, List[str]]":
    """A line's requirement and its options, which start at the first ``-`` that opens the line or
    follows a space: pip looks no further than that, not even for a quotation mark."""
    at = 0 if line.startswith("-") else line.find(" -") + 1
    if at == 0 and not line.startswith("-"):
        return line, []
    return line[:at].strip(_BLANKS), [option for option in re.split(r"[ \t]+", line[at:]) if option]


def carries_hash(line: str) -> bool:
    """Whether pip finds a hash on the line, of any algorithm: one is enough for it to check every
    requirement of the file."""
    return any(option == "--hash" or option.startswith("--hash=") for option in split_options(line)[1])


def _name(line: str, at: int) -> "Optional[int]":
    """Where the package or extra name at ``at`` ends, or ``None``."""
    found = _NAME.match(line, at)
    return found.end() if found is not None and found.group()[-1] not in "._-" else None


def _blank(line: str, at: int) -> int:
    return _BLANK.match(line, at).end()  # type: ignore[union-attr]


def _extras(line: str, at: int) -> "Optional[int]":
    """Where the bracketed extras whose ``[`` is at ``at`` end, or ``None``. ``[]`` is no extra."""
    at = _blank(line, at + 1)
    if line[at : at + 1] == "]":
        return at + 1
    while True:
        end = _name(line, at)
        if end is None:
            return None
        at = _blank(line, end)
        if line[at : at + 1] == "]":
            return at + 1
        if line[at : at + 1] != ",":
            return None
        at = _blank(line, at + 1)


def _clauses(text: str) -> "Optional[List[Tuple[str, str]]]":
    """The version clauses ``text`` is, none for no text, or ``None`` when it is something else."""
    found: "List[Tuple[str, str]]" = []
    at = 0
    while text:
        operator = _OPERATOR.match(text, _blank(text, at))
        version = _VERSION.match(text, _blank(text, operator.end())) if operator else None
        if operator is None or version is None:
            return None
        found.append((operator.group(), version.group()))
        at = _blank(text, version.end())
        if at == len(text):
            break
        if text[at] != ",":
            return None
        at += 1
    return found


def _versions(text: str) -> "Optional[List[Tuple[str, str]]]":
    """The version clauses ``text`` is, bare or in parentheses as PEP 508 allows, or ``None``."""
    if not text.startswith("("):
        return _clauses(text)
    if not text.endswith(")"):
        return None
    return _clauses(text[1:-1].strip(_BLANKS))


def _hashes(options: "List[str]") -> "List[str]":
    """The ``algorithm:digest`` of each ``--hash`` option, written with ``=`` or a space."""
    found: "List[str]" = []
    value = False
    for option in options:
        if value:
            found.append(option)
            value = False
        elif option == "--hash":
            value = True
        elif option.startswith("--hash="):
            found.append(option[len("--hash=") :])
        else:
            raise Refusal("an option other than --hash")
    if value or not all(_HASH.fullmatch(digest) for digest in found):
        raise Refusal("a hash that is not an algorithm and a digest")
    return found


def _is_marker(text: str) -> bool:
    """Whether ``text`` is an environment marker: comparisons joined by ``and`` and ``or``, in
    parentheses or not. The names of the variables are left to pip."""
    depth = 0
    wanted = "value"  # then "operator", "other value" and "joint"
    at = _blank(text, 0)
    while at < len(text):
        char = text[at]
        word = _WORD.match(text, at)
        token = word.group() if word else ""
        end = word.end() if word else at + 1
        if wanted in ("value", "other value"):
            if char == "(" and wanted == "value":
                depth += 1
            else:
                literal = _TEXT.match(text, at)
                if literal is not None:
                    end = literal.end()
                elif not token or token in ("and", "or", "in", "not"):
                    return False
                wanted = "operator" if wanted == "value" else "joint"
        elif wanted == "operator":
            operator = _OPERATOR.match(text, at)
            if operator is not None:
                end = operator.end()
            elif token == "not":
                following = _WORD.match(text, _blank(text, end))
                if following is None or following.group() != "in":
                    return False
                end = following.end()
            elif token != "in":
                return False
            wanted = "other value"
        elif char == ")" and depth:
            depth -= 1
        elif token in ("and", "or"):
            wanted = "value"
        else:
            return False
        at = _blank(text, end)
    return wanted == "joint" and depth == 0


def parse_requirement(line: str) -> Requirement:
    """One of ``requirement_lines`` as ``name[extras] clauses ; marker`` and its hashes, or
    ``Refusal`` for a line that is anything else."""
    text, options = split_options(line)
    if not text:
        raise Refusal("an option, and only requirements are read")
    wanted, semicolon, marker = text.partition(";")
    wanted = wanted.rstrip(_BLANKS)
    # A marker's quoted string may hold ``@`` or ``://``; before the marker they make a URL.
    if "://" in wanted or "@" in wanted:
        raise Refusal("a direct URL")
    hashes = _hashes(options)
    if _VARIABLE.search(line):
        raise Refusal("a variable, which pip would expand")
    if "/" in wanted or "\\" in wanted or wanted.startswith("."):
        raise Refusal("a path")
    end = _name(wanted, 0)
    after = _blank(wanted, end) if end is not None else 0
    if end is not None and wanted[after : after + 1] == "[":
        closed = _extras(wanted, after)
        after = _blank(wanted, closed) if closed is not None else after
    clauses = _versions(wanted[after:]) if end is not None else None
    if end is None or clauses is None or (semicolon and not _is_marker(marker)):
        raise Refusal("not a name with its extras, versions and marker")
    if (wanted if clauses else wanted[:end]).lower().endswith(_ARCHIVES):
        raise Refusal("the name of an archive, which pip would install as a file")
    return Requirement(re.sub(r"[-_.]+", "-", wanted[:end]).lower(), clauses, hashes)


def pinned_versions(text: str) -> "Iterator[Tuple[str, str]]":
    """The normalized name and version of each requirement pinned to one. A line that is no
    requirement is left out: ``check_requirements`` refuses the file it is in."""
    for _number, line in requirement_lines(text):
        try:
            found = parse_requirement(line)
        except Refusal:
            continue
        if found.version is not None:
            yield found.name, found.version


def check_requirements(text: str, locked: bool) -> None:
    """Refuse a requirements file before pip reads it, unless every line is a requirement
    (``name[extras] versions ; marker``, with ``--hash`` options) or a comment.

    pip would otherwise follow ``-r`` and ``-c``, change the index, expand a variable or install a
    URL, a path or an archive. In a ``locked`` file each requirement also has exactly one version
    clause, an ``==``, and at least one hash, and every hash is ``sha256:`` and 64 hexadecimal
    digits.

    Raises ``invalid-requirements`` on the first line refused, with the reason as its subject and the
    line's number; the line's text, which may hold a credential, is never quoted.
    """

    def refused(why: str, number: int) -> Error:
        return Error(Class.INVALID_REQUIREMENTS, why).on_line(number)

    for number, line in requirement_lines(text):
        try:
            found = parse_requirement(line)
        except Refusal as why:
            raise refused(str(why), number) from None
        if locked and [operator for operator, _version in found.clauses] != ["=="]:
            raise refused("a requirement not pinned with ==", number)
        if locked and not found.hashes:
            raise refused("a requirement without a hash", number)
        if locked and not all(_LOCK_HASH.fullmatch(digest) for digest in found.hashes):
            raise refused("a hash that is not sha256: and 64 hexadecimal digits", number)
