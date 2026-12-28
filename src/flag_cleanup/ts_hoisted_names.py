"""What is left of a dead statement that declares a `var` somewhere inside.

A `var` in the head of a loop or in a nested block belongs to the whole function.
In ``k = 1; return a(); for (var k in p) {}`` the loop never runs, and without it
``k = 1`` writes a variable outside the function. So ``var k;`` stays, where

* nothing else in the function binds the name: no parameter, no other `var`, no
  function declared at its top level; and
* the function uses it in a place no nested scope rebinds. `eval` may use any
  name, and so may another script a `var` at the top level of a script.

In sloppy code a function declared in a nested block is hoisted the same way, but
has no such short form: the statement is left in place, and Gate 1 refuses the
file. A module, a class body and ``'use strict'`` code are never sloppy.

The engine asks the same questions before it deletes a dead statement itself.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator

from tree_sitter import Node

_DECLARED_FUNCTIONS = frozenset({"function_declaration", "generator_function_declaration"})
_NAMED_EXPRESSIONS = frozenset({"function_expression", "function", "generator_function"})
_FUNCTIONS = _DECLARED_FUNCTIONS | _NAMED_EXPRESSIONS | {"arrow_function", "method_definition"}
#: A namespace and `declare global {…}` hold their own `var`s.
_NAMESPACES = frozenset({"internal_module", "module", "ambient_declaration"})
_VAR_SCOPES = _FUNCTIONS | _NAMESPACES | {"program", "class_static_block"}
#: Types and signatures without a body: their parameters are names of their own.
_SIGNATURES = frozenset(
    {
        "function_type", "constructor_type", "call_signature", "construct_signature",
        "method_signature", "abstract_method_signature", "function_signature",
    }
)
_NAMES = frozenset({"identifier", "shorthand_property_identifier", "shorthand_property_identifier_pattern"})


def replacement(node: Node, stranded: Iterable[Node], kept: set[tuple[int, bytes]]) -> bytes | None:
    """``var k;`` for ``for (var k in p) {…}``; None to delete ``node`` outright.

    ``stranded`` are the dead statements that go together, and ``kept`` the names an
    earlier one of them leaves declared, by the scope they belong to."""
    dead = {(n.start_byte, n.end_byte): n for n in stranded}
    outer = [
        n for n in dead.values()
        if not any((a <= n.start_byte and n.end_byte <= b) and (a, b) != (n.start_byte, n.end_byte) for a, b in dead)
    ]
    names = _hoisted_vars(node, {})
    functions = {} if _is_strict(node) else _nested_functions(node)
    if not names and not functions:
        return None
    scope = _scope_of(node)
    if scope is None:
        return node.text or b""
    bound = {**_hoisted_vars(scope, dead), **_declared_in(_body(scope), dead)}
    if not _is_captured(scope):
        # A default can hold on to the parameter: `(k, f = () => k)`. Then a `var k` is another one.
        bound.update(_parameters(scope))
    for other in outer:
        if other.type == "variable_declaration" and _scope_of(other) == scope:
            bound.update(_declarators(other))  # keeps its names itself
    bound.update({name: None for owner, name in kept if owner == scope.id})
    wanted = frozenset((names.keys() | functions.keys()) - bound.keys())
    used = _used(scope, dead, wanted)
    if used & functions.keys():
        return node.text or b""
    if scope.type == "program" and not _is_module(scope):
        used |= wanted
    left = [name for name in names if name in used]
    kept.update((scope.id, name) for name in left)
    return b"var " + b", ".join(left) + b";" if left else None


def _scope_of(node: Node) -> Node | None:
    scope = node.parent
    while scope is not None and scope.type not in _VAR_SCOPES:
        scope = scope.parent
    return scope


def _is_captured(function: Node) -> bool:
    """Whether a function in the parameter list can hold on to a parameter."""
    parameters = function.child_by_field_name("parameters")
    stack = [parameters] if parameters is not None else []
    while stack:
        node = stack.pop()
        if node.type in _FUNCTIONS:
            return True
        stack.extend(node.named_children)
    return False


def _used(scope: Node, dead: dict, wanted: frozenset[bytes]) -> set[bytes]:
    """The names of ``wanted`` used under ``scope`` outside ``dead`` and not rebound there."""
    used: set[bytes] = set()
    own = scope.child_by_field_name("name")
    stack = [(child, wanted) for child in scope.named_children if own is None or child != own]
    while stack:
        node, names = stack.pop()
        if not names or (node.start_byte, node.end_byte) in dead:
            continue
        if node.type in _NAMES:
            name = node.text or b""
            # An escape (`\u006b`) spells some name; which one is not worked out.
            if name == b"eval" or b"\\" in name:
                return set(wanted)
            if name in names:
                used.add(name)
            continue
        if node.type in _FUNCTIONS:
            name = node.child_by_field_name("name")
            outer = names - _parameters(node).keys()
            if name is not None and node.type in _NAMED_EXPRESSIONS:
                outer -= {name.text}
            body = node.child_by_field_name("body")
            for child in node.named_children:
                if name is not None and child == name:
                    if child.type != "identifier":
                        stack.append((child, names))  # `[k]() {}`
                elif body is not None and child == body:
                    stack.append((child, outer - _hoisted_vars(node, {}).keys()))
                else:
                    stack.append((child, outer))
            continue
        names = names - _rebound(node).keys()
        stack.extend((child, names) for child in node.named_children)
    return used


def _rebound(node: Node) -> dict[bytes, None]:
    """The names ``node`` binds for the code inside it, a function's aside."""
    if node.type in ("statement_block", "switch_body", "class_static_block"):
        return _declared_in(node, {})
    if node.type in _SIGNATURES:
        return _parameters(node)
    if node.type == "index_signature":
        return _bound_names(node.child_by_field_name("name"))
    if node.type == "catch_clause":
        return _bound_names(node.child_by_field_name("parameter"))
    kind = node.child_by_field_name("kind") if node.type == "for_in_statement" else None
    if kind is not None and kind.type != "var":
        return _bound_names(node.child_by_field_name("left"))
    head = node.child_by_field_name("initializer") if node.type == "for_statement" else None
    if head is not None and head.type == "lexical_declaration":
        return _declarators(head)
    return {}


def _within(node: Node, dead: dict) -> Iterator[Node]:
    """``node`` and what is under it, but for ``dead`` and what nested functions hold."""
    stack = [node]
    while stack:
        current = stack.pop()
        if (current.start_byte, current.end_byte) in dead:
            continue
        yield current
        if current is node or current.type not in _VAR_SCOPES:  # identity: the start itself
            stack.extend(reversed(current.named_children))


def _hoisted_vars(node: Node, dead: dict) -> dict[bytes, None]:
    names: dict[bytes, None] = {}
    for current in _within(node, dead):
        if current.type == "variable_declaration":
            names.update(_declarators(current))
        elif current.type == "for_in_statement":
            kind = current.child_by_field_name("kind")
            if kind is not None and kind.type == "var":
                names.update(_bound_names(current.child_by_field_name("left")))
    return names


def _nested_functions(node: Node) -> dict[bytes, None]:
    return {
        name.text or b"": None
        for current in _within(node, {})
        if current.type in _DECLARED_FUNCTIONS
        and (name := current.child_by_field_name("name")) is not None
    }


def _declared_in(block: Node, dead: dict) -> dict[bytes, None]:
    """The names ``block`` itself binds: `let`, `const`, a class, a function."""
    names: dict[bytes, None] = {}
    stack = [block]
    while stack:
        for child in stack.pop().named_children:
            if (child.start_byte, child.end_byte) in dead:
                continue
            if child.type == "lexical_declaration":
                names.update(_declarators(child))
            elif child.type in _DECLARED_FUNCTIONS or child.type in ("class_declaration", "abstract_class_declaration"):
                name = child.child_by_field_name("name")
                if name is not None:
                    names[name.text or b""] = None
            elif child.type in ("switch_case", "switch_default", "export_statement"):
                stack.append(child)
    return names


def _parameters(function: Node) -> dict[bytes, None]:
    return {
        **_bound_names(function.child_by_field_name("parameter")),
        **_bound_names(function.child_by_field_name("parameters")),
    }


def _body(scope: Node) -> Node:
    return scope.child_by_field_name("body") or scope


def _declarators(declaration: Node) -> dict[bytes, None]:
    names: dict[bytes, None] = {}
    for declarator in declaration.named_children:
        if declarator.type == "variable_declarator":
            names.update(_bound_names(declarator.child_by_field_name("name")))
    return names


def _bound_names(pattern: Node | None) -> dict[bytes, None]:
    """The names a pattern or a parameter list binds, in the order written."""
    if pattern is None:
        return {}
    if pattern.type in ("identifier", "shorthand_property_identifier_pattern"):
        return {pattern.text or b"": None}
    if pattern.type in ("assignment_pattern", "object_assignment_pattern"):
        return _bound_names(pattern.child_by_field_name("left"))
    if pattern.type in ("required_parameter", "optional_parameter"):
        return _bound_names(pattern.child_by_field_name("pattern"))
    if pattern.type == "pair_pattern":
        return _bound_names(pattern.child_by_field_name("value"))
    names: dict[bytes, None] = {}
    if pattern.type in ("object_pattern", "array_pattern", "rest_pattern", "formal_parameters"):
        for child in pattern.named_children:
            names.update(_bound_names(child))
    return names


def _is_module(program: Node) -> bool:
    return any(c.type in ("import_statement", "export_statement") for c in program.named_children)


def _is_strict(node: Node) -> bool:
    current = node.parent
    while current is not None:
        if current.type == "class_body" or (current.type == "program" and _is_module(current)):
            return True
        if current.type in _VAR_SCOPES:
            for statement in _body(current).named_children:
                if statement.type == "comment":
                    continue
                first = statement.named_children[0] if statement.named_children else None
                if statement.type != "expression_statement" or first is None or first.type != "string":
                    break
                if first.text in (b"'use strict'", b'"use strict"'):
                    return True
        current = current.parent
    return False
