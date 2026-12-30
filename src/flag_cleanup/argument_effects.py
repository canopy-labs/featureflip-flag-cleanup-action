"""What a removed read's arguments did when they were evaluated.

``flags.isEnabled("key", i++)`` counts whatever the flag says. Folded, the call
goes, and its arguments with it. For each read the rewrite removed
(:func:`flag_cleanup.callback_reads.removed`):

- an argument that certainly acts (an assignment, ``++``/``--``, ``await``,
  ``yield``, C#'s ``out``) refuses the flag and names the line;
- a call or a ``new`` most often only builds the evaluation context, and nothing
  here can tell. It goes with the read, and the pull request names it, unless
  the customer listed it in ``side-effect-free-calls``;
- Swift's ``&value`` goes with the read too, and is named: the read could have
  written into it.

Code inside a function written in an argument does not run at the read: whether
it is ever called is ``callback_reads``' question, and so is a call handed to a
read whose value nothing uses. A member read counts as none, as everywhere else
in this tool. Go keeps such work as a statement of its own.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping

from tree_sitter import Node

from flag_cleanup import callback_reads, inert_calls, syntax
from flag_cleanup.ts_argument_effects import DROPPED_CALL

#: The ``bindings`` kind of a Swift ``&value`` a removed read was handed.
DROPPED_INOUT = "dropped inout argument"

LANGUAGES = callback_reads.LANGUAGES - {"go"}

_ASSIGNS, _UPDATES, _AWAITS, _YIELDS = "an assignment", "an update", "an `await`", "a `yield`"
#: Node types that act, by language. ``++``/``--`` spelled as a unary operator
#: is told apart by :func:`_act`.
_ACTS = {
    "java": {"assignment_expression": _ASSIGNS, "update_expression": _UPDATES},
    "csharp": {"assignment_expression": _ASSIGNS, "await_expression": _AWAITS},
    "kt": {"assignment": _ASSIGNS},
    "swift": {"assignment": _ASSIGNS, "await_expression": _AWAITS},
    "python": {"named_expression": _ASSIGNS, "await": _AWAITS, "yield": _YIELDS},
    "ruby": {"assignment": _ASSIGNS, "operator_assignment": _ASSIGNS, "yield": _YIELDS},
    "php": {
        "assignment_expression": _ASSIGNS, "augmented_assignment_expression": _ASSIGNS,
        "reference_assignment_expression": _ASSIGNS, "update_expression": _UPDATES, "yield_expression": _YIELDS,
    },
    "dart": {
        "assignment_expression": _ASSIGNS, "assignment_expression_without_cascade": _ASSIGNS,
        "pattern_assignment": _ASSIGNS, "await_expression": _AWAITS,
    },
}
_UNARY = frozenset({"unary_expression", "prefix_unary_expression", "postfix_unary_expression", "postfix_expression"})
#: ``new`` where it is not written as a call. Dart's ``const`` object runs nothing.
_MAKES = frozenset({
    "object_creation_expression", "implicit_object_creation_expression", "new_expression",
    # Swift's `get<Ctx>()` too: the grammar reads a generic call as a construction.
    "constructor_expression",
})


#: What a C# object initializer builds, whose ``Name = value`` members assign
#: only to the object being made. An array's braces hold real expressions, and a
#: plain ``with`` member is no assignment node at all.
_BUILDS_MEMBERS = frozenset({
    "object_creation_expression", "implicit_object_creation_expression", "anonymous_object_creation_expression",
})
#: Declarations inside an anonymous class: they run when called, not here.
_DECLARATIONS = frozenset({
    "method_declaration", "function_declaration", "function_definition", "constructor_declaration",
    "compact_constructor_declaration", "secondary_constructor", "getter", "setter",
})


def _sets_a_member(node: Node) -> bool:
    """Whether a C# assignment is a member of an object initializer."""
    held = node.parent
    if held is None or held.type != "initializer_expression" or held.parent is None:
        return False
    owner = held.parent
    # `B = { C = 2 }`: the braces of a member that is itself initialized.
    return owner.type in _BUILDS_MEMBERS or (owner.type == "assignment_expression" and _sets_a_member(owner))


def _act(node: Node, language: str) -> str | None:
    if language == "csharp" and node.type == "assignment_expression" and _sets_a_member(node):
        return None
    if language == "python" and node.type == "for_in_clause":
        return _AWAITS if any(c.type == "async" for c in node.children) else None
    if language == "dart" and node.type == "cascade_section":
        assigns = any(not c.is_named and c.type.endswith("=") for c in node.children)
        return _ASSIGNS if assigns and not _on_a_new_object(node) else None
    if language == "csharp" and node.type == "argument":
        return "an `out` argument" if any(c.type == "out" or c.text == b"out" for c in node.children) else None
    if node.type in _UNARY:
        step = any(
            c.text in (b"++", b"--") or c.type == "increment_operator"
            or (c.type == "postfix_operator" and any(g.type == "increment_operator" for g in c.children))
            for c in node.children
        )
        return _UPDATES if step else None
    return _ACTS[language].get(node.type)


def _on_a_new_object(cascade: Node) -> bool:
    """Whether a Dart cascade sets up what the argument itself has just built."""
    held = [c for c in cascade.parent.named_children if c.type not in ("cascade_section", "label")]
    if not held:
        return False
    if held[0].type in ("new_expression", "const_object_expression", "list_literal", "set_or_map_literal"):
        return True
    # `User()`, `User.guest()`: a type's name is capitalized, a function's is not.
    return (
        held[0].text[:1].isupper() and len(held) > 1
        and any(c.type == "argument_part" for c in held[-1].named_children)
    )


def _evaluated(node: Node, language: str) -> Iterator[Node]:
    """``node`` and all of it that runs when it is evaluated, in source order."""
    pending = [node]
    while pending:
        current = pending.pop()
        # This language's functions only: a `block` is Ruby's function and Java's braces.
        if current.type in callback_reads._LANGUAGES[language].functions or current.type in _DECLARATIONS:
            continue
        yield current
        pending.extend(reversed(current.named_children))


#: What goes with the read as a call does, though it is not written as one.
_LIKE_CALLS = {
    "kt": frozenset({"return_expression", "throw_expression"}),
    "java": frozenset({"throw_statement", "assert_statement"}),
    "csharp": frozenset({"throw_expression"}),
    "dart": frozenset({"throw_expression", "throw_expression_without_cascade", "rethrow_expression"}),
    "ruby": frozenset({"return", "break", "next", "redo", "retry", "subshell"}),
    "swift": frozenset({"control_transfer_statement"}),
    "php": frozenset({
        "throw_expression", "print_intrinsic", "include_expression", "include_once_expression",
        "require_expression", "require_once_expression", "shell_command_expression",
    }),
}


def _made(node: Node, language: str) -> tuple[str, int, int] | None:
    """``(name, start, end)`` of the call, ``new`` or other act that ``node`` is.
    The name is empty where there is none to list as side-effect free."""
    if node.type in _LIKE_CALLS.get(language, ()):
        return "", node.start_byte, node.end_byte
    if language == "ruby":
        if node.type == "super" and node.parent is not None and node.parent.type != "call":
            return "", node.start_byte, node.end_byte
        if node.type == "binary" and any(c.type == "<<" for c in node.children):
            return "", node.start_byte, node.end_byte
    if language == "kt" and node.type == "object_literal":
        if any(c.type == "delegation_specifiers" for c in node.named_children):
            return "", node.start_byte, node.end_byte
    if language == "dart" and node.type == "cascade_section":
        if not any(c.type == "argument_part" for c in node.named_children):
            return None
        selector = next((c for c in node.named_children if c.type == "cascade_selector"), None)
        return callback_reads._text(selector), node.parent.start_byte, node.end_byte
    if node.type in _MAKES:
        kind = node.child_by_field_name("type") or next(iter(node.named_children), None)
        name = "new" if node.type == "implicit_object_creation_expression" else callback_reads._last_name(kind)
        return name, node.start_byte, node.end_byte
    if language == "dart":
        found = callback_reads._dart_call(node) if node.type == "selector" else None
    else:
        table = callback_reads._LANGUAGES[language]
        found = callback_reads._call(node, language) if node.type in table.calls else None
    if found is None or (language == "php" and found.name in ("isset", "empty")):
        return None
    # `user.id` is a member read, written as Ruby writes a call.
    if language == "ruby" and node.child_by_field_name("arguments") is None and not found.trailing:
        if node.child_by_field_name("receiver") is not None and not found.name.endswith("!"):
            return None
    return found.name, found.start, found.end


def _text(source: bytes, start: int, end: int) -> str:
    return source[start:end].decode("utf-8", "replace")


def _short(text: str) -> str:
    shown = " ".join(text.split())
    return shown if len(shown) <= 100 else shown[:97] + "..."


#: ``(spelling, row, label)`` of what ``node`` does, or None.
_Kind = Callable[[Node, bytes], "tuple[str, int, int, str] | None"]


def _vanished(
    before: str, after: str, language: str, reads: list, what: _Kind,
) -> Iterator[tuple[object, int, int, str]]:
    """``(read, start, end, label)`` for each thing ``what`` finds in a removed
    read's arguments that the result holds fewer of than the customer's file:
    one that only moved is still there."""
    source, rewritten = before.encode("utf-8"), after.encode("utf-8")

    def spelled(text: str) -> str:
        return "".join(text.split())

    def all_of(code: str, data: bytes) -> Iterator[str]:
        pending = [syntax._parse(code, language)]
        while pending:
            node = pending.pop()
            pending.extend(node.named_children)
            if (found := what(node, data)) is not None:
                yield spelled(_text(data, found[0], found[1])) + "\0" + found[2]

    fewer = Counter(all_of(before, source))
    fewer.subtract(all_of(after, rewritten))
    seen: set[tuple[int, str]] = set()
    for call, _ in reads:
        for argument in call.arguments:
            for node in _evaluated(argument, language):
                found = what(node, source)
                if found is None or (node.id, found[2]) in seen:
                    continue
                seen.add((node.id, found[2]))
                start, end, label = found
                key = spelled(_text(source, start, end)) + "\0" + label
                if fewer[key] > 0:
                    fewer[key] -= 1
                    yield call, start, end, label


def findings(
    before: str, after: str, language: str, flag_key: str, treatment: bool, names: Iterable[str],
) -> tuple[str | None, list[tuple[str, str]]]:
    """``(why the rewrite refuses, [(binding kind, "<line>: <text>")])`` for one
    rewritten file."""
    wanted = frozenset(names)
    reads = list(callback_reads.removed(
        before, after, language, flag_key, treatment, wanted, lambda call, _file: bool(call.arguments),
    ))
    if not reads:
        return None, []
    source = before.encode("utf-8")

    def acts(node: Node, _data: bytes) -> tuple[int, int, str] | None:
        label = _act(node, language)
        return None if label is None else (node.start_byte, node.end_byte, label)

    for call, start, end, label in _vanished(before, after, language, reads, acts):
        return (
            f"{callback_reads.place(call, source)} reads the flag, and its argument holds {label} "
            f"(`{_short(_text(source, start, end))}`): folding the read removes the call, so that would no longer "
            "happen. Move it to a statement of its own before the read, then run again"
        ), []

    free = inert_calls.declared() | wanted

    def calls(node: Node, _data: bytes) -> tuple[int, int, str] | None:
        made = _made(node, language)
        return None if made is None or made[0] in free else (made[1], made[2], DROPPED_CALL)

    def inouts(node: Node, _data: bytes) -> tuple[int, int, str] | None:
        if language != "swift" or node.type != "prefix_expression" or not node.text.startswith(b"&"):
            return None
        return node.start_byte, node.end_byte, DROPPED_INOUT

    rows: list[tuple[str, str]] = []
    for what in (calls, inouts):
        covered: list[tuple[int, int]] = []
        found = sorted(_vanished(before, after, language, reads, what), key=lambda f: (f[1], -f[2]))
        for _call, start, end, kind in found:
            # A call inside another is part of it.
            if any(a <= start and end <= b for a, b in covered):
                continue
            covered.append((start, end))
            line = source.count(b"\n", 0, start) + 1
            rows.append((kind, f"{line}: {_short(_text(source, start, end))}"))
    return None, rows


def check(
    texts: Mapping[str, tuple[str, str]], language: str, flag_key: str, treatment: bool, names: Iterable[str],
) -> tuple[dict[str, str], list[tuple[str, str, str]]]:
    """:func:`findings` for every rewritten file: the refusals by path, and the
    ``(path, kind, text)`` rows the pull request lists."""
    wanted = tuple(names)
    refused: dict[str, str] = {}
    rows: list[tuple[str, str, str]] = []
    for path, (before, after) in texts.items():
        why, found = findings(before, after, language, flag_key, treatment, wanted)
        if why is not None:
            refused[path] = why
        rows.extend((path, kind, text) for kind, text in found)
    return refused, rows
