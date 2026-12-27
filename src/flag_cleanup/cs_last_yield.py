"""A C# method keeps being an iterator when the fold takes its last ``yield``.

A method, a local function or an accessor is an iterator only because its body
holds a ``yield``. Without one it is an ordinary body that returns nothing, so
it no longer compiles (CS0161, or CS8420 with ``async``). When it ends in a
``throw`` or an endless loop it does compile, and then runs at the call, where
it used to run at the first element.

:func:`settle` compares every changed file as the customer wrote it with the
text the run leaves, after every pass that removes code. A body that lost its
last ``yield`` gets ``yield break;`` as its last statement: an iterator that
yields nothing more, which is what it did with the flag at the kept value.
Where the end of the body can't be reached that statement would be unreachable
code (CS0162), so the file is refused and the method named.

Bodies are paired by what C# tells them apart by: the types around them, their
name and their parameters, and for a local function the body around it. The
run may also take a parameter away, so one whose signature is gone is looked up
by names alone. Nothing is written on a pair that isn't certain.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

from tree_sitter import Node

from flag_cleanup import git_ops, syntax

_BREAK = b"yield break;"

#: What may be an iterator: a ``yield`` belongs to the nearest of these.
_BODIES = frozenset(
    {
        "method_declaration",
        "local_function_statement",
        "accessor_declaration",
        "operator_declaration",
        "conversion_operator_declaration",
    }
)
#: A declaration whose name tells the bodies inside it apart.
_AROUND = _BODIES | {
    "class_declaration",
    "struct_declaration",
    "record_declaration",
    "interface_declaration",
    "extension_declaration",
    "property_declaration",
    "indexer_declaration",
    "event_declaration",
    "constructor_declaration",
    "destructor_declaration",
}
_FUNCTIONS = frozenset(
    {"local_function_statement", "lambda_expression", "anonymous_method_expression"}
)
_LOOPS = frozenset({"while_statement", "do_statement", "for_statement", "foreach_statement"})
#: One statement inside, reached and left with it.
_WRAPPERS = frozenset(
    {"checked_statement", "unsafe_statement", "fixed_statement", "lock_statement", "using_statement"}
)


@dataclass(frozen=True, slots=True)
class _Body:
    node: Node
    #: What stands in its braces; a header may have one for each `#if` part.
    block: Node
    #: The declarations around it and its own, each with its parameters.
    signature: tuple[str, ...]
    #: The same by name alone.
    names: tuple[str, ...]
    #: A ``yield`` of its own that every build compiles.
    yields: bool
    #: One under a ``#if``.
    sometimes: bool


def settle(summaries: list, rewrite: Callable) -> tuple[list, dict[str, str]]:
    """``summaries`` with each iterator that lost its last ``yield`` kept one,
    on disk too, and a reason to refuse per file where that can't be done."""
    out: list = []
    reasons: dict[str, str] = {}
    for summary in summaries:
        if (
            summary.path.endswith(".cs")
            and summary.original_content != summary.content
            and "yield" in summary.original_content
        ):
            text, reason = kept(summary.original_content, summary.content)
            if reason is not None:
                reasons[summary.path] = reason
            elif text != summary.content:
                git_ops.before_writing([summary.path])
                Path(summary.path).write_text(text, encoding="utf-8", newline="")
                summary = rewrite(summary.path, summary.original_content, text)
        out.append(summary)
    return out, reasons


#: What a body is without its ``yield``, said with every refusal.
_THEN = "without one it is no iterator any more, so it doesn't compile, or it runs at the call and not at the first element"


def kept(before: str, after: str) -> tuple[str, str | None]:
    """``after`` with every iterator of ``before`` still one, or why not."""
    lost, unsure = _lost(_bodies(before), _bodies(after))
    if unsure is not None:
        return after, (
            f"{_shown(unsure)} may have lost its last `yield` with the removed branch, in some builds or as one of "
            f"several declarations of that name, which can't be told: {_THEN}"
        )
    data = after.encode("utf-8")
    constants = _constants(after)
    edits: list[tuple[int, int, bytes]] = []
    for body in lost:
        end = _end(body.block, constants) if body.block.type == "block" else None
        if end is not True:
            why = "can't be reached" if end is False else "may not be reachable"
            return after, (
                f"{_shown(body)} lost its last `yield` with the removed branch, and the end of its body {why}, "
                f"so no `yield break;` can be added there: {_THEN}"
            )
        edits.append(_written(data, body.block))
    for start, end, new in sorted(edits, reverse=True):
        data = data[:start] + new + data[end:]
    return data.decode("utf-8"), None


# ---------------------------------------------------------------------------
# Which body is which


def _bodies(source: str) -> list[_Body]:
    """Every body of ``source``, in the order they are written."""
    found: list[_Body] = []

    def walk(node: Node, signature: tuple[str, ...], names: tuple[str, ...]) -> None:
        if node.type in _AROUND:
            name = _name(node)
            names = (*names, name)
            signature = (*signature, name + _parameters(node))
            for block in _blocks(node) if node.type in _BODIES else ():
                own = list(_yields(block))
                found.append(_Body(node, block, signature, names, False in own, True in own))
        for child in node.named_children:
            walk(child, signature, names)

    walk(syntax._parse(source, "csharp"), (), ())
    return found


def _blocks(node: Node) -> list[Node]:
    """The body of ``node``, or one for each part of a ``#if`` after its header."""
    body = node.child_by_field_name("body")
    return ([body] if body is not None else []) + [
        block for part in node.named_children if part.type.startswith("preproc_") for block in _blocks(part)
    ]


def _yields(owner: Node) -> Iterator[bool]:
    """Each ``yield`` of ``owner`` itself: whether it is under a ``#if``."""
    stack = [(child, False) for child in owner.named_children]
    while stack:
        node, conditional = stack.pop()
        if node.type == "yield_statement":
            yield conditional
        elif node.type not in _FUNCTIONS:
            conditional = conditional or node.type.startswith("preproc_")
            stack.extend((child, conditional) for child in node.named_children)


def _lost(before: list[_Body], after: list[_Body]) -> tuple[list[_Body], _Body | None]:
    """The bodies of ``after`` that were iterators and are none now, and one
    that may be, where the pairing leaves it open."""
    was, now = _by(before, "signature"), _by(after, "signature")
    lost: list[_Body] = []
    for signature, bodies in now.items():
        olds = was.get(signature)
        if olds is None:
            # Its own parameters changed, or those of a body around it: the
            # originals of these names that no body has any more.
            olds = [b for b in before if b.names == bodies[0].names and b.signature not in now]
            bodies = [b for b in after if b.names == bodies[0].names and b.signature not in was]
        if len(olds) == len(bodies):
            for old, new in zip(olds, bodies, strict=True):
                if _lost_it(old, new):
                    if not old.yields:
                        # Only the builds with the `#if` had an iterator, and
                        # the others may `return` a value.
                        return [], new
                    if new not in lost:
                        lost.append(new)
            continue
        # Some went (a `#if` may hold two of one signature). Every way to pair
        # the rest has to say the same.
        candidates = [new for new in bodies if any(_lost_it(old, new) for old in olds)]
        if candidates and not all(old.yields and _lost_it(old, new) for old in olds for new in candidates):
            return [], candidates[0]
        lost += [new for new in candidates if new not in lost]
    return lost, None


def _lost_it(old: _Body, new: _Body) -> bool:
    if old.yields:
        return not new.yields
    return old.sometimes and not (new.yields or new.sometimes)


def _by(bodies: list[_Body], what: str) -> dict[tuple[str, ...], list[_Body]]:
    out: dict[tuple[str, ...], list[_Body]] = {}
    for body in bodies:
        out.setdefault(getattr(body, what), []).append(body)
    return out


def _name(node: Node) -> str:
    """What the declaration is called, with the number of its type parameters."""
    name = node.child_by_field_name("name")
    if name is not None:
        called = _text(name)
    elif node.type == "indexer_declaration":
        called = "this[]"
    elif node.type == "operator_declaration":
        operator = node.child_by_field_name("operator")
        called = "operator " + (_text(operator) if operator is not None else "")
    elif node.type == "conversion_operator_declaration":
        target = node.child_by_field_name("type")
        called = "operator " + (_text(target) if target is not None else "")
    else:
        called = node.type
    interface = next((c for c in node.children if c.type == "explicit_interface_specifier"), None)
    generic = next((c for c in node.children if c.type == "type_parameter_list"), None)
    arity = f"`{sum(c.type == 'type_parameter' for c in generic.named_children)}" if generic is not None else ""
    return (_text(interface) if interface is not None else "") + called + arity


def _parameters(node: Node) -> str:
    lists = [c for c in node.children if c.type in ("parameter_list", "bracketed_parameter_list")]
    if not lists or node.type in ("class_declaration", "struct_declaration", "record_declaration"):
        return ""
    return re.sub(r"\s+", " ", _text(lists[0]))


def _shown(body: _Body) -> str:
    return f"`{re.sub(r'`[0-9]+', '', '.'.join(body.names))}` (line {body.node.start_point[0] + 1})"


# ---------------------------------------------------------------------------
# Whether the end of the body can be reached


def _end(node: Node, constants: frozenset[str]) -> bool | None:
    """Whether the end of the statement ``node`` can be reached, as the
    compiler decides it; ``None`` where this doesn't tell."""
    kind = node.type
    if kind == "block":
        return _all(_end(child, constants) for child in _statements(node))
    if kind in ("throw_statement", "return_statement", "break_statement", "continue_statement"):
        return False
    if kind in ("goto_statement", "labeled_statement", "ERROR"):
        return None
    if kind.startswith("preproc_"):
        # Which of its statements a build has isn't known: each has to end.
        return _all(_end(child, constants) for child in _statements(node)) or None
    if kind in _WRAPPERS:
        return _end(_statements(node)[-1], constants)
    if kind == "if_statement":
        return _end_of_if(node, constants)
    if kind in _LOOPS:
        return _end_of_loop(node, constants)
    if kind == "try_statement":
        finally_ = next((c for c in node.children if c.type == "finally_clause"), None)
        parts = [node.child_by_field_name("body"), *(c for c in node.children if c.type == "catch_clause")]
        bodies = [p if p.type == "block" else _statements(p)[-1] for p in parts if p is not None]
        left = _any(_end(b, constants) for b in bodies)
        return left if finally_ is None else _all((_end(_statements(finally_)[-1], constants), left))
    if kind == "switch_statement":
        sections = [s for b in node.children if b.type == "switch_body" for s in b.children if s.type == "switch_section"]
        if _holds(node, "goto_statement"):
            return None
        if not any(c.type == "default" for s in sections for c in s.children):
            return _breaks(node) or (None if any(_may_cover(s, constants) for s in sections) else True)
        return _breaks(node)
    return True


def _may_cover(section: Node, constants: frozenset[str]) -> bool:
    """Whether a label of ``section`` is more than one number, text or named
    constant: the cases may then cover every value, as a ``default`` does."""
    guard = next((c for c in section.children if c.type == "when_clause"), None)
    if guard is not None and _value(guard.named_children[-1], constants) == "open":
        return False
    labels = [c for c in section.children if c.type == "pattern" or c.type.endswith("_pattern")]
    return any(c.type != "constant_pattern" or re.fullmatch(r"[(\s]*(?:true|false|null)[)\s]*", _text(c)) for c in labels)


def _end_of_if(node: Node, constants: frozenset[str]) -> bool | None:
    value = _value(node.child_by_field_name("condition"), constants)
    then, other = node.child_by_field_name("consequence"), node.child_by_field_name("alternative")
    first = _end(then, constants) if then is not None else None
    second = _end(other, constants) if other is not None else True
    if value == "open":
        return _any((first, second))
    if value is None:
        return first if first == second else None
    return first if value else second


def _end_of_loop(node: Node, constants: frozenset[str]) -> bool | None:
    if node.type == "foreach_statement":
        return True
    condition = node.child_by_field_name("condition")
    value = True if condition is None and node.type == "for_statement" else _value(condition, constants)
    if _breaks(node):
        return True
    if value is True:
        return False
    if value is None or value == "open" and _may_be_constant(condition):
        return None
    if node.type != "do_statement":
        return True
    body = node.child_by_field_name("body")
    if body is None or _holds(body, "continue_statement"):
        return True
    return _end(body, constants)


def _value(condition: Node | None, constants: frozenset[str]) -> bool | str | None:
    """A constant condition's value, ``"open"`` for one that isn't constant,
    ``None`` for one that may be: the compiler follows constants only."""
    if condition is None:
        return None
    text = _text(condition)
    bare = text.replace("(", "").replace(")", "").replace(" ", "")
    if re.fullmatch(r"!*(?:true|false)", bare):
        return bare.endswith("true") == (bare.count("!") % 2 == 0)
    names = set(re.findall(r"@?[A-Za-z_]\w*", text))
    if not names - constants - {"true", "false"}:
        return None
    # `x && false` and `x || Always` aren't constant, and still decide.
    return None if ("&&" in text or "||" in text) and names & (constants | {"true", "false"}) else "open"


def _may_be_constant(condition: Node) -> bool:
    """Whether ``condition`` is a name alone, or ``A.B``, that may be a
    ``const`` another file declares: the file has no variable or property
    ``A``, or one that a type may share its name with."""
    first = re.fullmatch(r"[!(\s]*(@?[A-Za-z_]\w*)((?:\s*\.\s*\w+)*)[)\s]*", _text(condition))
    if first is None or first[1] in ("this", "base"):
        return False
    root = condition
    while root.parent is not None:
        root = root.parent
    stack = [root]
    while stack:
        node = stack.pop()
        names = [node] if node.type in ("implicit_parameter", "single_variable_designation") else node.children_by_field_name(
            "left" if node.type == "foreach_statement" else "name")
        if node.type == "tuple_pattern" and any(_text(name) == first[1] for name in names):
            return False
        if node.type in _VARIABLES and names and _text(name := names[0]) == first[1]:
            typed = node.parent if node.type == "variable_declarator" else node
            if not first[2] or _text(typed.child_by_field_name("type") or name).split(".")[-1].rstrip("?") != first[1]:
                return False
        stack.extend(node.named_children)
    return True


_VARIABLES = frozenset({
    "variable_declarator", "parameter", "implicit_parameter", "property_declaration", "foreach_statement",
    "declaration_expression", "declaration_pattern", "recursive_pattern", "single_variable_designation",
})


def _constants(source: str) -> frozenset[str]:
    """Every name the file declares ``const``."""
    out: set[str] = set()
    for declared in re.finditer(r"\bconst\s[^;]*", source):
        out.update(re.findall(r"(@?[A-Za-z_]\w*)\s*=", declared.group()))
    return frozenset(out)


def _breaks(target: Node) -> bool:
    """Whether a ``break`` leaves the loop or ``switch`` ``target``."""
    stack = list(target.named_children)
    while stack:
        node = stack.pop()
        if node.type == "break_statement":
            return True
        if node.type not in _FUNCTIONS and node.type not in _LOOPS and node.type != "switch_statement":
            stack.extend(node.named_children)
    return False


def _holds(node: Node, kind: str) -> bool:
    stack = [node]
    while stack:
        node = stack.pop()
        if node.type == kind:
            return True
        if node.type not in _FUNCTIONS:
            stack.extend(node.named_children)
    return False


def _statements(node: Node) -> list[Node]:
    return [c for c in node.named_children if c.type != "comment"]


def _all(ends) -> bool | None:
    ends = list(ends)
    return False if False in ends else None if None in ends else True


def _any(ends) -> bool | None:
    ends = list(ends)
    return True if True in ends else None if None in ends else False


# ---------------------------------------------------------------------------
# Writing it


def _written(data: bytes, block: Node) -> tuple[int, int, bytes]:
    """The edit that ends ``block`` with ``yield break;``, on a line of its
    own where the closing brace has one."""
    close = block.end_byte - 1
    line = data.rfind(b"\n", 0, close) + 1
    margin = data[line:close]
    if line > block.start_byte and not margin.strip():
        newline = b"\r\n" if data[:line].endswith(b"\r\n") else b"\n"
        return line, line, _indent(data, block, margin) + _BREAK + newline
    start = close
    while data[start - 1 : start] in (b" ", b"\t"):
        start -= 1
    return start, close, b" " + _BREAK + b" "


def _indent(data: bytes, block: Node, margin: bytes) -> bytes:
    """The indentation of a statement in ``block``: a sibling's, or one step
    more than the closing brace's."""
    for child in reversed(block.named_children):
        start = data.rfind(b"\n", 0, child.start_byte) + 1
        if start > block.start_byte and not data[start : child.start_byte].strip():
            if not child.type.startswith("preproc_"):
                return data[start : child.start_byte]
    return margin + (b"\t" if margin.startswith(b"\t") else _step(data))


def _step(data: bytes) -> bytes:
    found = re.search(rb"^( +)\S", data, re.MULTILINE)
    return found.group(1) if found is not None and len(found.group(1)) in (2, 3, 4, 8) else b"    "


def _text(node: Node) -> str:
    return node.text.decode("utf-8")
