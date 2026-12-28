"""Keep a TypeScript or JavaScript ``new`` that ends a line with what it constructs.

The grammar takes ``new`` before a line break for a name, and the constructor on
the next line for a statement of its own, without an error::

    if (<flag read>) throw new
      Error("no");

Every pass that edits by such a tree can take one half and leave the other, and
what is left can still parse and run. So no pass sees the break: for as long as
one transform runs (:func:`joining`), each such place holds a comment that the
grammar reads right::

    if (<flag read>) throw new /*_ff_new_0_
    */Error("no");

The comment holds as many line breaks as it stands for, so every row is the row
of the file as it was. Its number is unique in the transform, and stays with
the expression when the constructor is renamed or the expression is copied, into
another file too. At the end each comment either stands between a ``new`` and its
constructor (:func:`refusals`) or went with them, and :func:`settle` puts the line
break and comments back. On every other way out the files get their bytes back.
"""
from __future__ import annotations

import logging
import os
import re
import sys
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field, fields, is_dataclass, replace
from pathlib import Path

from flag_cleanup import ts_syntax

logger = logging.getLogger(__name__)

_NAME = "_ff_new_"
#: A mark, with the space ahead of it.
_MARKED = re.compile(rf" ?/\*{_NAME}(\d+)_\s*\*/")
#: What is left of a mark in a quote of its first line, or of its last, which is
#: the whole text or put in backticks.
_FIRST_LINE = re.compile(rf" ?/\*{_NAME}[\d_]*")
_LAST_LINE = re.compile(r"(\A\s*|`)\*/(?=\S)")
#: What a file with a `new` that ends its line holds. No look-behind: this runs
#: over every file of the checkout.
_MAYBE = re.compile(r"new[^\S\n]*(?:\n|/[/*])")
_NEW = re.compile(r"(?<![\w$.#\\])new(?=[^\S\n]*(?:\n|/[/*]))")
_GAP = re.compile(r"(?:\s|//[^\n]*|/\*.*?\*/)*", re.DOTALL)
_BREAK = re.compile(r"\r?\n")

#: The file types of the TypeScript family, and the grammar each is read with.
_GRAMMARS = {
    ".ts": "ts", ".mts": "ts", ".cts": "ts", ".tsx": "tsx",
    ".js": "js", ".jsx": "js", ".mjs": "js", ".cjs": "js",
}

HELD_APART = (
    "a `new` at the end of a line in this file can't be read together with what it constructs on the "
    "next line, so the removal can't be edited safely here; put the two on one line first"
)
PARTED = "the removal would part a `new` at the end of a line from what it constructs"


@dataclass(frozen=True)
class _Gap:
    #: What stood between `new` and its constructor.
    text: str
    #: The indentation of the line its `new` was on.
    indent: str


@dataclass(frozen=True)
class _File:
    data: bytes
    joined: bytes
    mode: int
    times: tuple[int, int]


@dataclass
class _Joining:
    """What one transform joined."""

    gaps: list[_Gap] = field(default_factory=list)
    #: By resolved path.
    files: dict[str, _File] = field(default_factory=dict)
    #: The files with a split `new` that stay as they are, resolved.
    apart: set[str] = field(default_factory=set)
    settled: bool = False


#: What the running transform joined, if anything.
_running: _Joining | None = None


def is_mark(node) -> bool:
    """Whether ``node`` is a comment :func:`joining` wrote, which is no comment
    of the file's own."""
    return node.type == "comment" and ts_syntax.NEW_MARK.fullmatch(node.text) is not None


def join(source: str, language: str, gaps: list[_Gap]) -> str | None:
    """``source`` with a mark for each line break between a ``new`` and its
    constructor, whose text goes in ``gaps``; ``source`` itself when it has none,
    and ``None`` when it has one the grammar can't read this way either."""
    spans: list[tuple[int, int]] = []
    for match in _NEW.finditer(source):
        start, end = match.end(), _GAP.match(source, match.end()).end()
        if "\n" in source[start:end] and (not spans or start >= spans[-1][1]):
            spans.append((start, end))
    if not spans:
        return source
    root = ts_syntax._parse(source, language)
    offsets = _Offsets(source)
    spans = [(start, end) for start, end in spans if _constructs(root, offsets.of(start))]
    if not spans:
        return source
    if f"/*{_NAME}" in source:
        return None
    first = len(gaps)
    pieces: list[str] = []
    found: list[_Gap] = []
    last = 0
    for start, end in spans:
        gap = source[start:end]
        line = source[source.rfind("\n", 0, start) + 1 : start]
        below = gap.rpartition("\n")[2]
        # The mark ends where the indentation did, where that is deep enough.
        pad = below[:-2] if below.isspace() else ""
        pieces += [
            source[last:start], f" /*{_NAME}{first + len(found)}_", *_BREAK.findall(gap), pad, "*/",
        ]
        found.append(_Gap(gap, line[: len(line) - len(line.lstrip())]))
        last = end
    joined = "".join((*pieces, source[last:]))
    if ts_syntax.count_syntax_errors(joined, language) > ts_syntax.count_syntax_errors(source, language) or not (
        _whole(joined, language)
    ):
        # `new new A(1)`: valid, and an error to the grammar.
        return None
    gaps.extend(found)
    return joined


class _Offsets:
    """Byte offsets of ascending character offsets."""

    def __init__(self, source: str) -> None:
        self._source, self._at, self._bytes = source, 0, 0

    def of(self, at: int) -> int:
        self._bytes += len(self._source[self._at : at].encode("utf-8"))
        self._at = at
        return self._bytes


def _constructs(root, end: int) -> bool:
    """Whether the ``new`` that ends at byte ``end`` is the operator."""
    node = root.descendant_for_byte_range(end - 3, end)
    return node is not None and (
        # No name in this language: always the operator, misread.
        node.type == "identifier"
        # Read right inside brackets or a `? :`, until an edit takes those away.
        or node.type == "new" and node.parent is not None and node.parent.type == "new_expression"
    )


def _whole(text: str, language: str) -> bool:
    """Whether each mark in ``text`` stands between a ``new`` and what it
    constructs, in one expression."""
    marks = list(_MARKED.finditer(text))
    if len(marks) != text.count(_NAME):
        return False
    root = ts_syntax._parse(text, language)
    offsets = _Offsets(text)
    for match in marks:
        end = offsets.of(match.end())
        node = root.descendant_for_byte_range(end - 2, end)
        if node is None or node.type != "comment" or node.end_byte != end or not is_mark(node):
            return False
        parent = node.parent
        if parent is None or parent.type != "new_expression" or parent.child_by_field_name("constructor") is None:
            return False
        code = [child for child in parent.children if child.type != "comment" or child == node]
        if [child.type for child in code[:2]] != ["new", "comment"] or code[2] != parent.child_by_field_name(
            "constructor"
        ):
            return False
    return True


def part(text: str, gaps: list[_Gap]) -> str:
    """``text`` with the line breaks and comments :func:`join` took out,
    indented with the line that ``new`` is on now."""
    pieces: list[str] = []
    line = ""
    last = 0
    for match in _MARKED.finditer(text):
        gap = gaps[int(match[1])]
        piece = text[last : match.start()]
        line = piece.rpartition("\n")[2] if "\n" in piece else line + piece
        indent = line[: len(line) - len(line.lstrip())]
        first, *others = gap.text.split("\n")
        others = [indent + other.removeprefix(gap.indent) if other.startswith(gap.indent) else other for other in others]
        pieces += [piece, "\n".join((first, *others))]
        line = others[-1]
        last = match.end()
    return "".join((*pieces, text[last:]))


@contextmanager
def joining(repo_dir: str, language: str, paths: Iterable[str] | None) -> Iterator[None]:
    """Join every split ``new`` of the checkout's TypeScript and JavaScript files
    on disk while a transform of ``language`` runs. Every way out but a settled
    one (:func:`settle`) gives each file its bytes, mode and times back."""
    global _running
    if language not in _GRAMMARS.values() or (paths is not None and not paths):
        yield
        return
    previous, state = _running, _Joining()
    _running = state
    try:
        _join_files(state, repo_dir, paths or ())
        yield
    except BaseException as exc:
        _unmark_exception(exc)
        raise
    finally:
        _running = previous
        failing = sys.exc_info()[0] is not None
        if state.files and (failing or not state.settled):
            _put_back(state.files, failing=failing)


def _join_files(state: _Joining, repo_dir: str, paths: Iterable[str]) -> None:
    from flag_cleanup import generated_files, git_ops, source_index

    suspects = _suspects(repo_dir, paths)
    if not suspects:
        return
    root = os.path.realpath(source_index.checkout_root(repo_dir))
    # What git ignores, and what a link points to, is not in this list.
    own = {
        source.resolved for source in source_index.files(repo_dir, _GRAMMARS) if not source.path.is_symlink()
    }
    for path in suspects:
        try:
            data = Path(path).read_bytes()
            source = data.decode("utf-8")
            status = os.stat(path)
        except (OSError, UnicodeDecodeError):
            continue
        gaps = list(state.gaps)
        joined = join(source, _GRAMMARS[Path(path).suffix], gaps)
        if joined == source:
            continue
        if (
            joined is None
            or path not in own
            or _of_another_repository(path, root)
            or not (status.st_mode & 0o222 and os.access(path, os.W_OK))
            or generated_files.declares_generated(path, source)
        ):
            state.apart.add(path)
            continue
        git_ops.before_writing([path])
        # Known before it is written, so an interrupted write is undone too.
        state.files[path] = _File(data, joined.encode("utf-8"), status.st_mode, (status.st_atime_ns, status.st_mtime_ns))
        state.gaps = gaps
        Path(path).write_bytes(state.files[path].joined)


def _suspects(repo_dir: str, paths: Iterable[str]) -> list[str]:
    """The files that may hold a split ``new``, resolved. The checkout is read
    once per run: an edit of the run splits no ``new``."""
    from flag_cleanup import source_index

    memo = source_index.run_memo("split news")
    root = source_index.checkout_root(repo_dir)
    if memo is None or root not in memo:
        listed = sorted({source.resolved for source in source_index.files(repo_dir, _GRAMMARS)})
        found = {path: _may_split(path) for path in listed}
        if memo is not None:
            memo[root] = found
    else:
        found = memo[root]
    for path in paths:
        path = os.path.realpath(path)
        if path not in found and Path(path).suffix in _GRAMMARS:
            found[path] = _may_split(path)
    return [path for path, suspect in found.items() if suspect]


def _may_split(path: str) -> bool:
    try:
        return _MAYBE.search(Path(path).read_bytes().decode("utf-8")) is not None
    except (OSError, UnicodeDecodeError):
        return False


def _of_another_repository(path: str, root: str) -> bool:
    """Whether ``path`` is outside ``root``, or in a submodule or a clone below it."""
    if os.path.commonpath([path, root]) != root and path != root:
        return True
    directory = os.path.dirname(path)
    while len(directory) > len(root):
        if os.path.lexists(os.path.join(directory, ".git")):
            return True
        directory = os.path.dirname(directory)
    return False


def _put_back(files: Mapping[str, _File], *, failing: bool) -> None:
    """Every file as it was. One that can't be restored does not keep the others
    from it, and is raised at the end unless something else already is."""
    problem: BaseException | None = None
    for path, file in files.items():
        try:
            _restore(path, file)
        except BaseException as exc:  # noqa: BLE001 - an interrupt too: the rest first
            logger.error("could not restore %s: %s", path, exc)
            problem = problem or exc
    if problem is not None and not (failing and isinstance(problem, Exception)):
        raise problem


def _restore(path: str, file: _File) -> None:
    try:
        current = Path(path).read_bytes()
    except FileNotFoundError:
        current = None
    if current != file.data:
        Path(path).write_bytes(file.data)
    if os.stat(path).st_mode != file.mode:
        os.chmod(path, file.mode & 0o7777)
    os.utime(path, ns=file.times)


def _grammar(path: str) -> str:
    return _GRAMMARS.get(Path(path).suffix, "tsx")


def refusals(summaries: Iterable) -> dict[str, str]:
    """Why a changed file can't stand: a ``new`` was parted from what it
    constructs, or could be, because the file was not joined."""
    found: dict[str, str] = {}
    if _running is None or not (_running.gaps or _running.apart):
        return found
    for summary in summaries:
        if summary.original_content == summary.content or getattr(summary, "deleted", False):
            continue
        if os.path.realpath(summary.path) in _running.apart:
            found[summary.path] = HELD_APART
        elif _NAME in summary.content and not _whole(summary.content, _grammar(summary.path)):
            found[summary.path] = PARTED
    return found


def settle(summaries: Iterable, rewrite: Callable) -> list:
    """``summaries`` as they are without marks, which is how their files and
    every other file joined are left on disk."""
    summaries = list(summaries)
    if _running is None or not _running.gaps:
        return summaries
    try:
        result = _settled(_running, summaries, rewrite)
    except BaseException:
        # The files that were joined get their bytes back in `joining`.
        for summary in summaries:
            if summary.original_content != summary.content and os.path.realpath(summary.path) not in _running.files:
                Path(summary.path).write_bytes(summary.original_content.encode("utf-8"))
        raise
    _running.settled = True
    return result


def _settled(state: _Joining, summaries: list, rewrite: Callable) -> list:
    result, unchanged = [], dict(state.files)
    for summary in summaries:
        path = os.path.realpath(summary.path)
        file = state.files.get(path)
        if file is None and _NAME not in summary.content:
            result.append(summary)
            continue
        gone = getattr(summary, "deleted", False)
        before = summary.original_content if file is None else file.data.decode("utf-8")
        changed = gone or summary.original_content != summary.content
        after = part(summary.content, state.gaps) if changed else before
        if changed:
            unchanged.pop(path, None)
            if not gone:
                Path(path).write_bytes(after.encode("utf-8"))
        result.append(rewrite(summary.path, before, after, gone))
    _put_back(unchanged, failing=False)
    return result


def plain(text: str) -> str:
    """``text``, quoted from a file, without marks. To be asked for before a quote
    is cut to a length: a part of a mark can't be told from text."""
    if _running is None or not _running.gaps:
        return text
    if _NAME not in text:
        return _LAST_LINE.sub(_ahead, text)

    def original(match: re.Match[str]) -> str:
        number = int(match[1])
        gap = _running.gaps[number].text if number < len(_running.gaps) else " "
        # On one line, as the rest of a quote put on one.
        return gap if "\n" in match[0] else " ".join(f"x{gap}x".split())[1:-1]

    return _FIRST_LINE.sub("", _MARKED.sub(original, _LAST_LINE.sub(_ahead, text)))


def _ahead(match: re.Match[str]) -> str:
    return "`" if match[1] == "`" else ""


def unmarked(value):
    """``value``, what a transform reports, with no mark in any text of it."""
    if _running is None or not _running.gaps:
        return value
    if isinstance(value, str):
        text = plain(value)
        if text == value:
            return value
        if type(value) == str:
            return text
        made = str.__new__(type(value), text)
        made.__dict__.update(getattr(value, "__dict__", {}))
        return made
    if isinstance(value, Mapping):
        return {unmarked(key): unmarked(item) for key, item in value.items()}
    if isinstance(value, (tuple, list, set, frozenset)):
        items = [unmarked(item) for item in value]
        return type(value)(*items) if hasattr(value, "_fields") else type(value)(items)
    if is_dataclass(value) and not isinstance(value, type):
        changed = {
            f.name: made for f in fields(value)
            if f.init and (made := unmarked(old := getattr(value, f.name))) != old
        }
        return replace(value, **changed) if changed else value
    return value


def _unmark_exception(exc: BaseException) -> None:
    exc.args = unmarked(exc.args)
    for name, value in list(vars(exc).items()):
        setattr(exc, name, unmarked(value))
    if exc.__cause__ is not None and _NAME in str(exc.__cause__):
        exc.__cause__ = None  # quotes the file with the marks in it
