"""What a cut out of a Ruby spec must not leave behind.

``def self.shows(t) = it(t) { … }`` without its test reads on into the next line: the hook below
becomes the method's body, and no test of the file runs it. ``ready && it(…)`` does the same, and
``it(<<~TITLE) { … }`` leaves the heredoc's text behind as code. :func:`settle` looks at each cut:

* a statement among others goes, as decided;
* what is all of a one-line method, or stands right of ``&&`` or ``||``, becomes ``nil``;
* anything else whose value is used (``x = it(…) { … }``) stays;
* the body of a heredoc goes with the line that opens it.

No method is deleted, so whoever calls one still finds it.
"""

from __future__ import annotations

from tree_sitter import Node

#: The nodes that hold statements.
_BODIES = frozenset({
    "program", "body_statement", "block_body", "block", "do_block", "do", "begin", "begin_block", "end_block", "then", "else",
    "ensure", "class", "module", "singleton_class",
})
_SHORT_CIRCUITS = frozenset({"&&", "||", "and", "or"})

Span = tuple[int, int, object]


def settle(spans: list[Span], root: Node, data: bytes) -> tuple[list[Span], list[object]]:
    """``(spans, rows)``: ``spans``, sorted and none overlapping, without those that must stay,
    with ``"nil"`` for a cut to be replaced by it, and what those cuts were to report. A span whose
    third part is ``None`` or a text is exact already, and is handed back."""
    heredocs = _Heredocs(root, data)
    found: list[Span] = []
    rows: list[object] = []
    for start, end, removal in spans:
        if removal is None or isinstance(removal, str):
            found.append((start, end, removal))
            continue
        nodes = _cut_nodes(root, start, end)
        if any(_place(n) is _STAYS for n in nodes):
            continue
        bodies = heredocs.left_by(start, end)
        if bodies is None or any(s < b_end and b_start < e for b_start, b_end in bodies for s, e, _ in spans):
            continue
        if any(_place(n) is _NIL for n in nodes):
            found.append((nodes[0].start_byte, nodes[-1].end_byte, "nil"))
            rows.append(removal)
        else:
            found.append((start, end, removal))
        found += [(b_start, b_end, None) for b_start, b_end in bodies]
    return sorted(found, key=lambda s: (s[0], s[1])), rows


def stays(node: Node) -> bool:
    """Whether :func:`settle` leaves ``node`` as written for the place it is in."""
    return _place(node) is _STAYS


_GOES, _NIL, _STAYS = object(), object(), object()


def _place(node: Node) -> object:
    """What cutting ``node`` out of its line takes."""
    found = _GOES
    while (parent := node.parent) is not None and parent.type not in _BODIES:
        if parent.type in ("method", "singleton_method"):
            # In parentheses it leaves `()`, which is `nil`.
            return _NIL if found is _GOES and node.type != "parenthesized_statements" else found
        if parent.type == "binary" and node.end_byte == parent.end_byte and _operator(parent) in _SHORT_CIRCUITS:
            if found is _GOES and node.type != "parenthesized_statements":
                found = _NIL
        elif parent.type != "parenthesized_statements":
            return _STAYS
        node = parent
    return found


def _operator(binary: Node) -> str:
    operator = binary.child_by_field_name("operator")
    return operator.type if operator is not None else ""


def _cut_nodes(root: Node, start: int, end: int) -> list[Node]:
    """The outermost nodes in the cut, without its comments."""
    found: list[Node] = []
    stack = [root]
    while stack:
        node = stack.pop()
        if node.end_byte <= start or end <= node.start_byte:
            continue
        # The only statement of a body has the body's own extent.
        if start <= node.start_byte and node.end_byte <= end and node.type not in ("body_statement", "block_body"):
            if node.is_named and node.type not in ("comment", "heredoc_body"):
                found.append(node)
        else:
            stack.extend(reversed(node.children))
    return found


class _Heredocs:
    """The heredocs of a file. The text of one follows the line that opens it."""

    def __init__(self, root: Node, data: bytes) -> None:
        self._openings: list[Node] = []
        self._bodies: list[Node] = []
        stack = [root] if b"<<" in data else []
        while stack:
            node = stack.pop()
            if node.type == "heredoc_beginning":
                self._openings.append(node)
            elif node.type == "heredoc_body":
                self._bodies.append(node)
            stack.extend(node.children)
        self._openings.sort(key=lambda n: n.start_byte)
        self._bodies.sort(key=lambda n: n.start_byte)
        # The texts follow in the order of their openings. (The grammar does not parse one inside another.)
        self._paired = len(self._openings) == len(self._bodies)

    def left_by(self, start: int, end: int) -> list[tuple[int, int]] | None:
        """The texts outside of the cut that it opens; ``None`` where it holds the text of one
        opened elsewhere, or that cannot be told."""
        opened = [i for i, o in enumerate(self._openings) if start <= o.start_byte < end]
        held = [i for i, b in enumerate(self._bodies) if start <= b.start_byte and b.end_byte <= end]
        if not self._paired:
            return [] if len(opened) == len(held) else None
        if not set(held) <= set(opened):
            return None
        return [(self._bodies[i].start_byte, self._bodies[i].end_byte) for i in opened if i not in held]
