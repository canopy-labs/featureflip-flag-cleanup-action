"""Ruby locals a method hands out by name (``ERB.new(t).result(binding)``).

The engine inlines a local the fold made a literal and deletes its assignment.
A template rendered with ``binding``, or an ``eval`` of a string, still looks
the local up, and raises ``NameError``. The engine cannot see that use.

So :func:`hold` writes, after each assignment of the flag's read that such a
reader can see, a call the engine cannot delete, handed the same value::

    show = client.bool_variation('my-flag', ctx, false)
    __ffh0(client.bool_variation('my-flag', ctx, false))

The engine folds the value in both. :func:`release` then deletes the call, or,
where the assignment is gone and the call holds ``true`` or ``false``, turns it
back into ``show = true``. No other assignment is touched: what is written back
is a boolean literal, never an expression that would run a second time.

Where the assignment is gone and nothing can be written back (``show = <read>
and go``), :func:`release` says so, and the file is put back and reported.
Where the fold took the readers away with a branch, :func:`moot` says so, and
the file is folded again without calls.

Never in a diff: both run around the engine.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass

from tree_sitter import Node

from flag_cleanup import syntax

#: A file spelling none of these has nothing to hold.
_READERS = re.compile(r"\b(?:binding|local_variables|eval|instance_eval|class_eval|module_eval)\b")

#: The readers that take no receiver, or ``self`` / ``Kernel``.
_BARE = (b"binding", b"local_variables", b"eval")

#: These read the string they are given.
_STRING_EVALS = (b"instance_eval", b"class_eval", b"module_eval")

#: Methods that call the one named by their first argument.
_SENDERS = frozenset({b"send", b"__send__", b"public_send", b"method"})

#: What starts a new set of locals, and what sees the ones around it.
_GATES = frozenset({"program", "method", "singleton_method", "class", "module", "singleton_class"})
_BLOCKS = frozenset({"block", "do_block", "lambda"})

#: What holds statements, one after another.
_BODIES = frozenset({"program", "body_statement", "block_body", "then", "else", "do", "begin", "ensure"})

#: Values not copied into the call: a heredoc's text follows its line, a
#: statement is no argument, and an assignment would bind twice.
_NOT_COPIED = frozenset({
    "heredoc_beginning", "if", "unless", "case", "case_match", "while",
    "until", "for", "begin", "assignment", "operator_assignment", "right_assignment_list", "splat_argument",
    "yield", "return", "rescue_modifier", "ERROR",
})

_LITERALS = (b"true", b"false")


@dataclass(frozen=True)
class Held:
    """A file as :func:`hold` changed it."""

    #: The text to hand the engine.
    text: str
    #: What every call written begins with; spelled nowhere in the file.
    prefix: str
    #: Per call: the local, the comment after its assignment, whether the call
    #: stands before the statement rather than after it, and how many scopes
    #: stand around the one the local belongs to.
    calls: tuple[tuple[bytes, bytes, bool, int], ...] = ()
    #: A reader sees a local of the flag that no call could follow.
    blocked: bool = False


def hold(source: str, reads: tuple[str, ...]) -> Held | None:
    """``source`` with a call after each assignment of the flag's read that is
    read by name; ``None`` when there is none.

    ``reads`` are the texts a value holding the read spells: the key, the
    constants that name it, the mark on a wrapper's call.
    """
    if not _READERS.search(source):
        return None
    data = source.encode("utf-8")
    root = syntax._parse(source, "ruby")
    scopes = _Scopes(root)
    if not scopes.readers:
        return None
    prefix = "__ffh"
    while prefix in source:
        prefix += "h"
    spelled = re.compile("|".join(rf"(?<![\w-]){re.escape(text)}(?![\w-])" for text in reads if text) or r"(?!)")
    edits: list[tuple[int, bytes]] = []
    calls: list[tuple[bytes, bytes, bool, int]] = []
    flagged: set[tuple[bytes, int]] = set()
    leading: list[bool] = []
    bare: list[tuple[Node, bytes]] = []
    for node in _all(root):
        name = _assigned(node)
        value = node.child_by_field_name("right") if name is not None else None
        if name is None or value is None:
            continue
        home = scopes.home(node, name)
        if not (spelled.search(_text(value).decode("utf-8")) or _mentions(value, flagged, scopes)):
            continue
        flagged.add((name, home.start_byte))
        if not scopes.seen(home):
            continue
        statement = node
        while statement.parent is not None and statement.parent.type not in _BODIES:
            statement = statement.parent
        # `if (show = <read>)`: the branch may go and take the assignment along,
        # so the call stands before it, where writing the local back is in order.
        before = statement != node and _runs_first(node, statement)
        copied = (statement == node or before) and not any(n.type in _NOT_COPIED for n in _all(value))
        before = before and copied
        argument = data[value.start_byte : value.end_byte] if copied else b""
        mark = f"{prefix}{len(calls)}".encode()
        call = mark + b"(" + argument + b")"
        bare.append((statement, mark + b"()"))
        chain = _chain(node)
        outer = len(chain) - 1 - chain.index(home) if home in chain else 0
        calls.append((name, b"" if before else _trailing_comment(data, statement), before, outer))
        leading.append(before)
        edits.append(_before(data, statement, call) if before else _after(data, statement, call))
    if not edits:
        return None
    text = _insert(data, edits)
    blocked = False
    if not root.has_error and syntax._parse(text, "ruby").has_error:
        # One call the grammar cannot take must not cost the others. Without
        # its argument it may still go in, to tell whether the local is lost.
        good = []
        for edit, (statement, empty), before in zip(edits, bare, leading):
            for candidate in (edit, _before(data, statement, empty) if before else _after(data, statement, empty)):
                if not syntax._parse(_insert(data, [candidate]), "ruby").has_error:
                    good.append(candidate)
                    break
            else:
                blocked = True
        text = _insert(data, good)
    return Held(text, prefix, tuple(calls), blocked)


def release(folded: str, source: str, held: Held) -> str | None:
    """``folded`` without the calls :func:`hold` wrote, or ``None`` when a local
    they stand for is gone and cannot be written back."""
    if held.prefix not in folded:
        return folded
    data = folded.encode("utf-8")
    root = syntax._parse(folded, "ruby")
    ours = re.compile(re.escape(held.prefix.encode()) + rb"(\d+)\Z")
    found: list[tuple[Node, int]] = []
    for node in _all(root):
        if node.type == "call" and (match := ours.match(_text(node.child_by_field_name("method")))):
            found.append((node, int(match.group(1))))
    marks = [node for node, _index in found]
    edits: list[tuple[int, int, bytes]] = []
    for node, index in found:
        name, comment, leads, _outer = held.calls[index]
        arguments = node.child_by_field_name("arguments")
        argument = _text(arguments)[1:-1] if arguments is not None else b""
        previous = node.next_named_sibling if leads else node.prev_named_sibling
        while previous is not None and (previous.type == "comment" or previous in marks):
            previous = previous.next_named_sibling if leads else previous.prev_named_sibling
        values = [
            _text(n.child_by_field_name("right"))
            for n in (_all(previous) if previous is not None else ())
            if _assigned(n) == name
        ]
        literal = argument.strip(b"() \t") in _LITERALS
        if values and (not literal or argument in values):
            start, end = _cut(data, node)
            if leads and data[end : end + 2] == b"; " and start == node.start_byte:
                end += 2
            edits.append((start, end, b""))
        elif literal:
            start = node.start_byte
            before = data[:start].rstrip(b" \t")
            # The engine took the statement in front with its `;` and left both spaces.
            if before and not before.endswith(b"\n") and data[len(before) : start] != b"":
                start = len(before) + 1
            written = name + b" = " + argument
            if comment and data.count(comment) < source.encode("utf-8").count(comment):
                written += b" " + comment
            edits.append((start, node.end_byte, written))
        else:
            return None
    for start, end, text in sorted(edits, reverse=True):
        data = data[:start] + text + data[end:]
    result = data.decode("utf-8")
    return None if held.prefix in result else result


def moot(folded: str, held: Held) -> bool:
    """Whether no reader left in ``folded`` sees a scope that holds a local of
    the flag: the file is then to be folded as if nothing had been held."""
    root = syntax._parse(folded, "ruby")
    ours = re.compile(re.escape(held.prefix.encode()) + rb"(\d+)\Z")
    calls: list[tuple[Node, int]] = []
    for node in _all(root):
        if node.type == "call" and (match := ours.match(_text(node.child_by_field_name("method")))):
            calls.append((node, int(match.group(1))))
    # A copy of a value that reads (`__ffh0(lg(binding))`) is not a reader.
    scopes = _Scopes(root, [node for node, _index in calls])
    if held.blocked:
        return not scopes.readers
    for node, index in calls:
        chain = _chain(node)
        at = len(chain) - 1 - held.calls[index][3]
        if scopes.seen(chain[max(at, 0)]):
            return False
    return True


def _insert(data: bytes, edits: list[tuple[int, bytes]]) -> str:
    # Last first, and of two at one place the later written first, so they keep their order.
    for _order, (at, text) in sorted(enumerate(edits), key=lambda item: (item[1][0], item[0]), reverse=True):
        data = data[:at] + text + data[at:]
    return data.decode("utf-8")


def _after(data: bytes, statement: Node, call: bytes) -> tuple[int, bytes]:
    """Where to write ``call`` so it follows ``statement``, and what to write."""
    line = data.rfind(b"\n", 0, statement.start_byte) + 1
    end = data.find(b"\n", statement.end_byte)
    end = len(data) if end < 0 else end
    tail = data[statement.end_byte : end].strip()
    shared = data[line : statement.start_byte].strip() or (tail and not tail.startswith(b"#"))
    # A heredoc's text starts on the next line, so nothing can go there.
    if shared or any(n.type == "heredoc_beginning" for n in _all(statement)):
        return statement.end_byte, b"; " + call
    if data[end - 1 : end] == b"\r":
        end -= 1
    newline = b"\r\n" if data[end : end + 2] == b"\r\n" else b"\n"
    indent = data[line : statement.start_byte]
    indent = indent[: len(indent) - len(indent.lstrip())]
    return end, newline + indent + call


def _before(data: bytes, statement: Node, call: bytes) -> tuple[int, bytes]:
    """Where to write ``call`` so it precedes ``statement``, and what to write."""
    line = data.rfind(b"\n", 0, statement.start_byte) + 1
    indent = data[line : statement.start_byte]
    if indent.strip():
        return statement.start_byte, call + b"; "
    end = data.find(b"\n", statement.start_byte)
    newline = b"\r\n" if end > 0 and data[end - 1 : end] == b"\r" else b"\n"
    return line, indent + call + newline


def _runs_first(node: Node, statement: Node) -> bool:
    """Whether the assignment ``node`` is the first thing ``statement`` does, so
    that writing it on its own line above keeps the order: `if (v = <read>)`,
    `v = <read> and go`."""
    while node != statement:
        parent = node.parent
        if parent is None:
            return False
        field = {
            "if": "condition",
            "unless": "condition",
            "if_modifier": "condition",
            "unless_modifier": "condition",
            "rescue_modifier": "body",
            "binary": "left",
        }.get(parent.type)
        if field is None:
            if parent.type != "parenthesized_statements" or parent.named_child_count != 1:
                return False
        elif parent.child_by_field_name(field) != node:
            return False
        node = parent
    return True


def _cut(data: bytes, node: Node) -> tuple[int, int]:
    """The bytes to drop with the call ``node``: its line when it has one to itself."""
    start = data.rfind(b"\n", 0, node.start_byte) + 1
    end = data.find(b"\n", node.end_byte)
    end = len(data) if end < 0 else end + 1
    if data[start : node.start_byte].strip() or data[node.end_byte : end].strip():
        start, end = node.start_byte, node.end_byte
        before = data[:start].rstrip(b" \t")
        if before.endswith(b";"):
            start = len(before) - 1
    elif end == len(data) and data[end - 1 : end] != b"\n" and start:
        start -= 2 if data[start - 2 : start] == b"\r\n" else 1
    return start, end


def _trailing_comment(data: bytes, statement: Node) -> bytes:
    end = data.find(b"\n", statement.end_byte)
    tail = data[statement.end_byte : len(data) if end < 0 else end].strip()
    return tail if tail.startswith(b"#") else b""


def _mentions(value: Node, flagged: set[tuple[bytes, int]], scopes: _Scopes) -> bool:
    """Whether ``value`` reads one of the flag's locals, whatever else it does:
    ``v && ctx.p``. Only a literal is ever written back, so nothing runs twice."""
    for node in _all(value):
        if node.type != "identifier":
            continue
        parent = node.parent
        # A method of that name on another object is not the local.
        if (
            parent is not None
            and parent.type == "call"
            and parent.child_by_field_name("method") == node
            and parent.child_by_field_name("receiver") is not None
        ):
            continue
        name = _text(node)
        if (name, scopes.home(node, name).start_byte) in flagged:
            return True
    return False


class _Scopes:
    """Which scope each local of a file belongs to, and which of those a
    reader by name can see."""

    def __init__(self, root: Node, ignored: list[Node] | None = None) -> None:
        #: name -> (scope that binds it, byte it is bound at)
        self._bound: dict[bytes, list[tuple[Node, int]]] = {}
        methods = set()
        for node in _all(root):
            if node.type in ("method", "singleton_method"):
                methods.add((_owner(node), _text(node.child_by_field_name("name"))))
            for target in _targets(node):
                chain = _chain(target)
                self._bound.setdefault(_text(target), []).append((chain[0], target.start_byte))
        self.readers: list[list[Node]] = []
        for node in _all(root):
            word = _reader(node)
            # A method of the same name, in this class or at the top of the file.
            if word is None or (_owner(node), word) in methods or ((root.start_byte, root.type), word) in methods:
                continue
            if any(call.start_byte <= node.start_byte and node.end_byte <= call.end_byte for call in ignored or ()):
                continue
            chain = _chain(node)
            # The code's own local or parameter of that name.
            if node.type == "identifier" and any(scope in chain and at < node.start_byte for scope, at in self._bound.get(word, ())):
                continue
            self.readers.append(chain)

    def home(self, node: Node, name: bytes) -> Node:
        """The scope ``name``, written at ``node``, is a local of."""
        chain = _chain(node)
        for scope in reversed(chain):
            if any(bound == scope and at <= node.start_byte for bound, at in self._bound.get(name, ())):
                return scope
        return chain[0]

    def seen(self, home: Node) -> bool:
        return any(home in chain for chain in self.readers)


def _owner(node: Node) -> tuple[int, str]:
    """The class or module body ``node`` stands in, or the file."""
    current = node.parent
    while current is not None and current.parent is not None and current.type not in ("class", "module"):
        current = current.parent
    found = current if current is not None else node
    return found.start_byte, found.type


def _chain(node: Node) -> list[Node]:
    """The scopes around ``node``, innermost first, up to the one that starts
    a new set of locals."""
    found = []
    current = node.parent
    while current is not None:
        if current.type in _GATES or current.type in _BLOCKS:
            found.append(current)
            if current.type in _GATES:
                break
        current = current.parent
    return found or [node]


def _targets(node: Node) -> Iterator[Node]:
    """The identifiers ``node`` binds as locals."""
    if node.type in ("assignment", "operator_assignment"):
        left = node.child_by_field_name("left")
        if left is not None:
            yield from ([left] if left.type == "identifier" else (c for c in left.named_children if c.type == "identifier"))
    elif node.type in ("method_parameters", "block_parameters", "lambda_parameters"):
        for child in node.named_children:
            name = child if child.type == "identifier" else child.child_by_field_name("name")
            if name is not None:
                yield name


def _reader(node: Node) -> bytes | None:
    """The method ``node`` calls to look locals up by name, or hand them all out.

    A bare ``binding`` (``binding.irb`` too), ``local_variables`` and ``eval``,
    or the same on ``self`` or ``Kernel``, also through ``send``: with any other
    receiver it is another method. A block's own ``binding`` (``proc {}.binding``,
    ``-> {}.binding``) holds the locals around it. ``instance_eval`` and its kin
    read the string they are given; with a block they read no local by name.
    """
    parent = node.parent
    if node.type == "identifier":
        word = _text(node)
        if word not in _BARE or parent is None:
            return None
        if parent.type in ("method", "singleton_method") and parent.child_by_field_name("name") == node:
            return None
        if parent.type in ("method_parameters", "block_parameters", "lambda_parameters"):
            return None
        if parent.type in ("assignment", "operator_assignment") and parent.child_by_field_name("left") == node:
            return None
        if parent.type != "call" or parent.child_by_field_name("method") != node:
            return word
        receiver = parent.child_by_field_name("receiver")
        if receiver is None or _own_receiver(receiver) or (word == b"binding" and _is_block(receiver)):
            return word
        return None
    if node.type != "call":
        return None
    method = _text(node.child_by_field_name("method"))
    arguments = node.child_by_field_name("arguments")
    if arguments is None:
        return None
    if method in _SENDERS:
        receiver = node.child_by_field_name("receiver")
        if (receiver is None or _own_receiver(receiver)) and arguments.named_children:
            sent = _text(arguments.named_children[0]).lstrip(b":").strip(b"'\"")
            return sent if sent in _BARE else None
        return None
    if method in _STRING_EVALS and any(child.type != "block_argument" for child in arguments.named_children):
        return method
    return None


def _all(node: Node) -> Iterator[Node]:
    stack = [node]
    while stack:
        current = stack.pop()
        yield current
        stack.extend(reversed(current.children))


def _text(node: Node | None) -> bytes:
    return (node.text or b"") if node is not None else b""


def _assigned(node: Node) -> bytes | None:
    """The local a plain ``name = value`` binds."""
    if node.type != "assignment":
        return None
    target = node.child_by_field_name("left")
    return _text(target) if target is not None and target.type == "identifier" else None


def _own_receiver(receiver: Node) -> bool:
    return _text(receiver) in (b"self", b"Kernel", b"::Kernel")


def _is_block(receiver: Node) -> bool:
    """A lambda or proc written out here."""
    if receiver.type == "lambda":
        return True
    return (
        receiver.type == "call"
        and receiver.child_by_field_name("block") is not None
        and _text(receiver.child_by_field_name("method")) in (b"proc", b"lambda", b"new")
    )
