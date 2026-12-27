"""Keep TypeScript and JavaScript statements apart while the engine edits them.

In code without semicolons a line that starts with ``[`` or ``(`` carries its
own ``;``, which the grammar gives to the statement above it::

    if (<flag read>) use(1)
    else use(2)
    ;[1, 2].forEach(run)

An edit that deletes ``else use(2)`` takes that ``;`` along, and
``use(1)[1, 2].forEach(run)`` parses as one statement, which a later edit of the
same run can then delete as a whole. Nothing after the run can tell that apart
from a statement the customer wrote, so it is prevented: :func:`separate` puts an
empty declaration ahead of each statement that could be read as going
on from the one before it, and :func:`rejoin` takes them out again, leaving a
``;`` only where the statement would otherwise be joined. A file the engine did
not change comes back byte for byte, and one whose statements all end in a ``;``
or a brace of their own is not marked.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from tree_sitter import Query, QueryCursor

from flag_cleanup import ts_syntax

#: What a statement can start with that also continues an expression ACROSS a
#: line break. Closed by the grammar of statements: every other start is a word, a
#: string, a number or below, and a line break keeps those apart from what is
#: ahead of them. Without the break, on one line, any start joins.
_CONTINUING = frozenset(b"([`/+-<")
#: Of these an edit can leave any one part.
_KEPT_BY_PART = frozenset({
    *("statement_block", "else_clause", "switch_body", "switch_case", "switch_default"),
    *("catch_clause", "finally_clause"), "binary_expression",
    "ternary_expression", "parenthesized_expression", "sequence_expression", "unary_expression",
    "await_expression", "assignment_expression",
})
#: What a statement holds statements in, besides a statement of its own.
_BODIES = frozenset({
    "statement_block", "else_clause", "switch_body", "catch_clause", "finally_clause",
})
#: Of these none.
_KEPT_WHOLE = frozenset({
    "return_statement", "throw_statement", "import_statement", "export_statement",
    "lexical_declaration", "variable_declaration",
})
#: Declarations that end in their own brace: nothing goes on from it.
_CLOSED = frozenset({
    "function_declaration", "generator_function_declaration", "class_declaration",
    "abstract_class_declaration", "interface_declaration", "enum_declaration",
    "internal_module", "module", "empty_statement",
})
#: Statements that hold others and end where the last of them does.
_COMPOUND = _BODIES | {
    "if_statement", "for_statement", "for_in_statement", "while_statement", "try_statement",
    "switch_statement", "switch_case", "switch_default", "labeled_statement", "with_statement",
}
_SEMICOLON = ord(";")
_MARK = "_ff_apart_"
#: A mark. It has a line of its own: a line break ahead of it unless it starts a
#: line (`l`), and one after it, with the statement's indentation. Such a
#: signature needs no `;` ahead of it that the statement above could take, and
#: has its own after it. The engine's rules know it only as a binding of its name:
#: an edit does not delete it as unreachable, and leaves no `switch`, loop or
#: block alone for what it declares, as it would for a function or a module.
_MARKED = re.compile(rf"declare function {_MARK}(l?)(\d+)_\(\);")
_MARKED_LINE = re.compile(rf"(?:\r?\n)?[ \t]*{_MARKED.pattern}(?:\r?\n[ \t]*)?")
#: What follows a mark whose statement was deleted from the end of its block,
#: together with the line break ahead of it: the break here is the next line's.
_CLOSES = re.compile(r"\r?\n[ \t]*(?:\}|\Z)")
_CONTAINERS = "[(program) (statement_block) (switch_case) (switch_default)] @container"


@dataclass(frozen=True)
class Separated:
    """What :func:`separate` did to one file."""

    original: str
    marked: str
    marks: tuple["_Mark", ...]


@dataclass(frozen=True)
class _Mark:
    #: The line break and indentation of its line.
    lead: str
    #: Whether its statement starts that line, but for a `;`.
    starts: bool
    #: Where the statement before it starts the line instead: the line above. An
    #: edit that deletes that statement takes the break between the two along.
    above: str
    #: Whether its statement ends a line.
    ends: bool
    #: How much deeper than the brace that closes its block it is indented, or
    #: ``None`` when that brace does not start a line.
    inside: str | None


class MarkLeft(ValueError):
    """The text holds a mark that is not ours to remove."""


def _can_start_otherwise(node, data: bytes) -> bool:
    """Whether an edit that keeps a part of ``node`` could leave a statement that
    starts with a token of :data:`_CONTINUING`: a branch of ``if (c) [1].map(f)``,
    an operand of ``c && [1].map(f)``."""
    stack = [node]
    while stack:
        node = stack.pop()
        if node.type != "statement_block" and data[node.start_byte] in _CONTINUING:
            return True
        if node.type in _KEPT_WHOLE:
            continue
        if node.type in _KEPT_BY_PART or node.type == "expression_statement":
            stack.extend(child for child in node.named_children if child.type != "comment")
        elif node.type.endswith("_statement"):
            # Its bodies, not its condition or what a loop declares.
            stack.extend(
                child for child in node.named_children
                if child.type.endswith("_statement") or child.type in _BODIES
            )
        elif node.named_child_count:
            # A call, a member, a cast: it starts with what its first part does.
            stack.append(node.named_children[0])
    return False


def _can_end_open(node, data: bytes) -> bool:
    """Whether ``node``, or a statement in it that an edit could leave in its
    place, ends in no ``;`` or brace of its own: what follows can continue it."""
    stack = [node]
    while stack:
        node = stack.pop()
        inner = node
        if node.type in ("export_statement", "ambient_declaration", "expression_statement") and node.named_child_count:
            inner = node.named_children[-1]
        if inner.type in _CLOSED:
            continue
        if node.type in _COMPOUND or node.type == "do_statement":
            stack.extend(
                child for child in node.named_children
                if child.type in _COMPOUND or child.type.endswith(("_statement", "_declaration"))
            )
            if node.type != "do_statement":
                continue
        if data[node.end_byte - 1] != _SEMICOLON:
            return True
        # At the start of a line, with code after it, it is the next statement's.
        begin = data.rfind(b"\n", 0, node.end_byte) + 1
        rest = data[node.end_byte : node.end_byte + 200].lstrip(b" \t")
        if begin > node.start_byte and not data[begin : node.end_byte - 1].strip() and (
            rest and not rest.startswith((b"\r", b"\n", b"//", b"/*"))
        ):
            return True
    return False


def _ends_in_line_comment(node, data: bytes) -> bool:
    """Whether ``node`` is a ``//`` comment or, without a ``;``, holds the one after it."""
    while node.type != "comment" and node.child_count:
        node = node.children[-1]
    return node.type == "comment" and data.startswith(b"//", node.start_byte)


def separate(source: str, language: str) -> Separated | None:
    """``source`` with a mark ahead of each statement that could be joined to the
    one before it, or ``None`` when there is none or the file does not parse."""
    data = source.encode("utf-8")
    root = ts_syntax._parse(source, language)
    if root.has_error:
        # The engine leaves such a file alone, and a mark can move the error to
        # where it no longer sees one.
        return None
    query = Query(ts_syntax._parser(language).language, _CONTAINERS)
    found: list[tuple[int, bool, int]] = []
    for container in QueryCursor(query).captures(root).get("container", ()):
        value = container.child_by_field_name("value") if container.type == "switch_case" else None
        previous = None
        comments: list = []
        # The statements ahead not looked at yet, and whether one can end open.
        # Any of them: an edit can delete those in between.
        ahead: list = []
        open_ahead = False
        for node in container.named_children:
            if node.type == "comment":
                comments.append(node)
                continue
            if node == value:
                continue
            if previous is not None:
                # On one line any start joins, whatever ends the statement ahead:
                # its `;` can go with a deleted `else`, or be this line's own.
                beside = previous.end_point.row == node.start_point.row
                if node.type == "empty_statement":
                    # The engine takes the line break ahead of a statement it
                    # deletes, and a `//` comment there takes this `;` in.
                    marked = beside and any(
                        _ends_in_line_comment(other, data)
                        for other in container.named_children if other.start_byte < node.start_byte
                    )
                else:
                    marked = beside or _can_start_otherwise(node, data)
                    if marked and not open_ahead:
                        open_ahead = any(_can_end_open(other, data) for other in ahead)
                        ahead = []
                    marked = marked and open_ahead
                if marked:
                    ends = data[node.end_byte : node.end_byte + 200].lstrip(b" \t;")[:1] in (b"", b"\r", b"\n")
                    found.append((_ahead_of_comments(node, comments, previous, data), ends, container.end_byte - 1))
            previous = node
            comments = []
            ahead.append(node)
    if not found:
        return None
    if _MARK in source:
        raise MarkLeft(f"it spells {_MARK!r}, a name this removal needs for itself")
    newline = "\r\n" if b"\r\n" in data else "\n"
    pieces: list[str] = []
    marks: list[_Mark] = []
    last = 0
    for index, (at, ends, close) in enumerate(sorted(found)):
        begin = data.rfind(b"\n", 0, at) + 1
        line = data[begin:at]
        starts = not line.replace(b";", b"", 1).strip()
        lead = newline + line[: len(line) - len(line.lstrip())].decode("utf-8")
        above = data[data.rfind(b"\n", 0, max(begin - 1, 0)) + 1 : begin].decode("utf-8").strip()
        if starts or above == line.decode("utf-8").strip():
            above = ""
        closing = data[data.rfind(b"\n", 0, close) + 1 : close + 1].decode("utf-8")
        inside = None
        if closing.strip() == "}":
            inside = lead.lstrip("\r\n").removeprefix(closing[:-1])
        marks.append(_Mark(lead, starts, above, ends, inside))
        own_line = not line.strip()
        pieces += [
            data[last:at].decode("utf-8"), "" if own_line else newline,
            f"declare function {_MARK}{'l' if own_line else ''}{index}_();", lead if starts else newline,
        ]
        last = at
    pieces.append(data[last:].decode("utf-8"))
    return Separated(source, "".join(pieces), tuple(marks))


def _ahead_of_comments(node, comments: list, previous, data: bytes) -> int:
    """Where the mark for ``node`` goes: ahead of the comments on its line and of
    the comment lines above it. They are its own, not the statement's above."""
    at, row = node.start_byte, node.start_point.row
    for comment in reversed(comments):
        line = data[data.rfind(b"\n", 0, comment.start_byte) + 1 : comment.start_byte]
        if comment.end_point.row != row and (line.strip() or comment.start_point.row <= previous.end_point.row):
            break
        at, row = comment.start_byte, comment.start_point.row
    return at


def holds_mark(text: str) -> bool:
    return _MARKED.search(text) is not None


def without_marks(text: str) -> str:
    """``text``, a part of the code, with every mark taken out."""
    return _MARKED_LINE.sub("\n", text) if _MARK in text else text


def rejoin(separated: Separated, text: str, language: str) -> str | None:
    """``text``, the engine's output, without the marks; ``None`` when two
    statements can't be kept apart."""
    if text == separated.marked:
        return separated.original
    commented = _after_line_comments(text, language)
    # The output in pieces, cut where a mark stood.
    pieces: list[str] = []
    marks: list[_Mark] = []
    own_line: list[bool] = []
    last = 0
    for match in _MARKED.finditer(text):
        mark = separated.marks[int(match[2])]
        piece, end = text[last : match.start()], match.end()
        if match[1]:
            size = _line_break(text, end)
            if not size:
                # Its statement went, with the break, and more is on that line.
                size = len(text) - end - len(text[end:].lstrip(" \t"))
            if _line_break(text, end) or text.startswith(("\r", "\n"), end + size):
                piece = piece.rstrip(" \t")
            end += size
        else:
            piece = piece.rstrip(" \t").removesuffix("\n").removesuffix("\r")
            if not (mark.ends and _CLOSES.match(text, end)):
                end += _own_break(text, end, mark, piece)
            if match.start() in commented and _line_break(text, end) == 0:
                # Or the comment would take the statement in.
                piece = piece.rstrip(" \t") + mark.lead
        pieces.append(piece)
        marks.append(mark)
        own_line.append(bool(match[1]))
        last = end
    pieces.append(text[last:])
    _restore_line_breaks(pieces, marks, own_line)
    data = "".join(pieces).encode("utf-8")
    offsets, size = [], 0
    for piece in pieces[:-1]:
        size += len(piece.encode("utf-8"))
        offsets.append(size)
    joined = {at: ahead for _, at, ahead in _joined(data, offsets, language)}
    if joined:
        parts, last = [], 0
        for at, ahead in sorted(joined.items()):
            if b"\n" in data[ahead:at]:
                # Ahead of the comments on its line: `/** @type {T} */ (p)` is one.
                put = _line_start(data, ahead, at)
            else:
                put = ahead
            parts += [data[last:put], b";", data[put:at]]
            last = at
        data = b"".join((*parts, data[last:]))
        moved = [at + sum(other <= at for other in joined) for at in joined]
        if _joined(data, moved, language):
            return None
    result = data.decode("utf-8")
    if _MARK in result:
        raise MarkLeft("a mark is left in it")
    return result


def _after_line_comments(text: str, language: str) -> set[int]:
    """Where in ``text`` a mark stands under a line that a ``//`` comment ends."""
    under = {}
    for match in _MARKED.finditer(text):
        at = match.start()
        while at and text[at - 1] in " \t\r\n":
            at -= 1
        if "//" in text[text.rfind("\n", 0, at) + 1 : at]:
            under[match.start()] = at
    if not under:
        return set()
    root = ts_syntax._parse(text, language)
    found = set()
    for start, at in under.items():
        end = len(text[:at].encode("utf-8"))
        node = root.descendant_for_byte_range(end - 1, end)
        if node is not None and node.type == "comment":
            found.add(start)
    return found


def _own_break(text: str, at: int, mark: _Mark, ahead: str) -> int:
    """How much of ``text`` at ``at`` is the break and indentation put after a mark
    that does not start its line. The fold can have re-indented the block since."""
    size = _line_break(text, at)
    if not size or not mark.starts:
        return size
    line = ahead.rpartition("\n")[2]
    for indent in (mark.lead.lstrip("\r\n"), line[: len(line) - len(line.lstrip())]):
        if text.startswith(indent, at + size) and text[at + size + len(indent) : at + size + len(indent) + 1] not in (" ", "\t"):
            return size + len(indent)
    return 0


def _line_break(text: str, at: int) -> int:
    return 2 if text.startswith("\r\n", at) else int(text.startswith("\n", at))


def _restore_line_breaks(pieces: list[str], marks: list[_Mark], own_line: list[bool]) -> None:
    """Put back the break ahead of a statement that started its line, where an
    edit that deleted the statement above took it. ``pieces`` ends with what
    follows the last mark."""
    line = ""
    for index, mark in enumerate(marks):
        piece = pieces[index]
        line = (line + piece).rpartition("\n")[2] if "\n" in piece else line + piece
        code = line.strip()
        # The marks with nothing between them, up to the next text.
        last = index
        while last + 1 < len(marks) and not pieces[last + 1].strip(" \t"):
            last += 1
        following = pieces[last + 1].lstrip(" \t")
        if following[:1] in ("", "\r", "\n"):
            continue
        if following[0] == "}":
            if code and mark.inside is not None:
                indent = line[: len(line) - len(line.lstrip())].removesuffix(mark.inside)
                pieces[index] = piece.rstrip(" \t") + mark.lead.rstrip(" \t") + indent
                pieces[index + 1 : last + 2] = [*[""] * (last - index), following]
                line = ""
            continue
        if not line and not own_line[last] and pieces[last + 1] == following:
            # What was ahead of it on its line went.
            pieces[last] += mark.lead.lstrip("\r\n")
        if code in ("", ";"):
            continue
        if mark.starts or mark.above and code == mark.above:
            pieces[index] = piece.rstrip(" \t")
            pieces[index + 1 : last + 1] = [""] * (last - index)
            if own_line[last]:
                # What follows starts a line, and has its indentation.
                pieces[index] += mark.lead.rstrip(" \t")
            else:
                pieces[index] += mark.lead
                pieces[last + 1] = following
            line = ""


def _code_end(data: bytes, at: int) -> int:
    """Where what stands ahead of ``at`` ends."""
    while at and data[at - 1] in b" \t\r\n":
        at -= 1
    return at


def _line_start(data: bytes, ahead: int, at: int) -> int:
    """Where the comments and code of the line of ``at`` start, after ``ahead``."""
    begin = max(data.rfind(b"\n", 0, at) + 1, ahead)
    # A comment that starts on a line above ends on this one.
    opened = data.rfind(b"/*", ahead, at)
    if 0 <= opened < begin and data.find(b"*/", opened, at) >= begin:
        return opened
    return begin + len(data[begin:at]) - len(data[begin:at].lstrip())


def _joined(data: bytes, offsets: list[int], language: str) -> list[tuple[int, int, int]]:
    """Which of ``offsets`` are not between two statements, as ``(index, where the
    code after it starts, where the code before it ends)``."""
    if not offsets:
        return []
    root = ts_syntax._parse(data.decode("utf-8"), language)
    joined = []
    for index, offset in enumerate(offsets):
        node = None
        at = offset
        while True:
            while at < len(data) and data[at] in b" \t\r\n":
                at += 1
            node = root.descendant_for_byte_range(at, at + 1) if at < len(data) else None
            if node is None or node.type != "comment":
                break
            if node.start_byte < offset:
                return [(index, offset, offset)]  # The comment has taken the statement in.
            at = node.end_byte
        if node is None or data[at] in b"};":
            continue
        ahead = _code_end(data, at)
        while ahead:
            comment = root.descendant_for_byte_range(ahead - 1, ahead)
            if comment is None or comment.type != "comment":
                break
            ahead = _code_end(data, comment.start_byte)
        # On one line only these end a statement: `break[1]` is no longer two,
        # though the grammar recovers a second one from it.
        ended = not ahead or b"\n" in data[ahead:at] or data[ahead - 1] in b";{}:"
        while node is not None and node.start_byte == at and (
            node.parent is None or node.parent.type not in ts_syntax._STATEMENT_CONTAINERS
        ):
            node = node.parent
        if not ended or node is None or node.start_byte != at:
            joined.append((index, at, ahead))
    return joined


class SeparatedEdit:
    """An engine edit whose texts hold no mark."""

    def __init__(self, edit) -> None:
        self._edit = edit
        self.matched_rule = edit.matched_rule
        self.replacement_string = without_marks(edit.replacement_string or "")
        self.p_match = _Match(edit.p_match)

    def __getattr__(self, name: str):
        return getattr(self._edit, name)


class _Match:
    def __init__(self, match) -> None:
        self._match = match
        self.matched_string = without_marks(match.matched_string)
        self.matches = {name: without_marks(text) for name, text in match.matches.items()}

    def __getattr__(self, name: str):
        return getattr(self._match, name)


class SeparatedSummary:
    """An engine summary of a marked file, as if it had not been marked."""

    def __init__(self, summary, separated: Separated, content: str) -> None:
        self._summary = summary
        self.path = summary.path
        self.original_content = separated.original
        self.content = content
        # An edit of nothing but a mark is not one of the customer's code.
        self.rewrites = [
            edit for edit in map(SeparatedEdit, summary.rewrites)
            if edit.p_match.matched_string.strip()
        ]

    def __getattr__(self, name: str):
        return getattr(self._summary, name)
