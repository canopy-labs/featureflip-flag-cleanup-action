"""redux-saga reads through an accessor: ``yield call(checkForFeatureFlag, KEY)``.

``call(fn, ...args)`` is redux-saga's effect for calling ``fn(...args)``; the
saga resumes with ``fn``'s result, a promise's resolved value. So for an
accessor ``fn`` the run reads (``accessors``), ``yield call(fn, KEY)`` is the
flag's value, as ``fn(KEY)`` is, and the ``saga-call`` rule templates fold the
effect (``rules/ts_key_positions.toml``, ``ts_const_key_positions``,
``ts_xconst_key_positions``), leaving ``yield true``; :mod:`ts_saga_yield`
drops that ``yield`` only for a saga its own module drives, as it does for
``call[1]``. Unlike ``call[1]``, which folds ``call(anything, KEY)``, the
effect's first argument must be the accessor.

The shape (:func:`saga_read`): a ``yield`` (not ``yield*``) of a call of the
plain name ``call`` with exactly two arguments, the accessor's plain name and
the key (a string, a name, or ``ns.NAME``), no comment among them. The rules
also ask the file to import ``call`` from ``redux-saga/effects``; the proof
(:func:`proven`) asks more: that import, unrenamed and not type-only, is the
name's only binding, every other spelling of ``call`` in the file is the callee
of a call, and the file has no ``with``. The rules cannot see a shadowing
binding, so a file holding the shape for a listed accessor without that proof
is refused before the engine runs (:func:`refusals`).
"""

from __future__ import annotations

from collections.abc import Iterable

from tree_sitter import Node

from flag_cleanup import rule_synthesis, ts_syntax

EFFECTS_MODULE = "redux-saga/effects"
_EFFECT = "call"
_KEY_TYPES = frozenset({"string", "identifier", "member_expression"})


def _text(node: Node) -> str:
    return node.text.decode("utf-8")


def _walk(node: Node):
    stack = [node]
    while stack:
        current = stack.pop()
        yield current
        stack.extend(current.children)


def plain_accessors(accessors: Iterable[str]) -> frozenset[str]:
    """The accessors read with the key first: no position or property spelled on."""
    positioned = rule_synthesis.positions_of(accessors)
    return frozenset(a for a in accessors if a not in positioned and rule_synthesis.plain_name(a) == a and "." not in a)


def _shape(call: Node) -> tuple[str, Node] | None:
    """``(accessor, key)`` when ``call`` is ``call(<name>, <key>)`` yielded (not delegated)."""
    if call.type != "call_expression":
        return None
    function = call.child_by_field_name("function")
    if function is None or function.type != "identifier" or _text(function) != _EFFECT:
        return None
    if any(c.type == "?." for c in call.children):
        return None
    args = call.child_by_field_name("arguments")
    if args is None or args.type != "arguments":
        return None
    named = list(args.named_children)
    if len(named) != 2 or named[0].type != "identifier" or named[1].type not in _KEY_TYPES:
        return None
    up = call.parent
    if up is None or up.type != "yield_expression" or any(c.type == "*" for c in up.children):
        return None
    key = named[1]
    if key.type == "member_expression" and (
        any(c.type in ("optional_chain", "?.") for c in key.children)
        or (key.child_by_field_name("object") or key).type != "identifier"
        or (key.child_by_field_name("property") or key).type != "property_identifier"
    ):
        return None
    return _text(named[0]), key


def saga_read(argument: Node, accessors: Iterable[str]) -> Node | None:
    """The ``call(...)`` whose key is ``argument`` (or, for ``ns.NAME``, whose
    key holds it), when the shape is a read through a listed accessor."""
    node = argument
    if node.parent is not None and node.parent.type == "member_expression" and node.parent.child_by_field_name("object") == node:
        node = node.parent  # `ns` of `ns.NAME`
    args = node.parent
    call = args.parent if args is not None and args.type == "arguments" else None
    if call is None:
        return None
    shape = _shape(call)
    if shape is None or shape[1] != node or shape[0] not in plain_accessors(accessors):
        return None
    return call


def is_saga_read(argument: Node, accessors: Iterable[str]) -> bool:
    """Whether ``argument`` is the key of a proven ``yield call(<accessor>, KEY)``."""
    call = saga_read(argument, accessors)
    return call is not None and proven(call)


def _string(node: Node) -> str | None:
    parts = [c for c in node.named_children]
    if any(c.type != "string_fragment" for c in parts):
        return None
    return "".join(_text(c) for c in parts)


def _root(node: Node) -> Node:
    while node.parent is not None:
        node = node.parent
    return node


def _effects_import(specifier: Node) -> bool:
    statement = specifier.parent
    while statement is not None and statement.type != "import_statement":
        statement = statement.parent
    if statement is None or any(c.type == "type" for c in statement.children):
        return False
    source = statement.child_by_field_name("source")
    fragment = [c for c in source.named_children if c.type == "string_fragment"] if source is not None else []
    return len(fragment) == 1 and _text(fragment[0]) == EFFECTS_MODULE and len(source.named_children) == 1


def proven(call: Node) -> bool:
    """Whether the ``call`` of ``call`` is redux-saga's, by the file's own binding."""
    root = _root(call)
    binders = [n for n in ts_syntax.all_binding_nodes(root) if _text(n) == _EFFECT]
    if len(binders) != 1:
        return False
    specifier = binders[0].parent
    if (
        specifier is None
        or specifier.type != "import_specifier"
        or specifier.child_by_field_name("alias") is not None
        or specifier.child_by_field_name("name") != binders[0]
        or any(c.type == "type" for c in specifier.children)
        or not _effects_import(specifier)
    ):
        return False
    for node in _walk(root):
        if node.type == "with_statement":
            return False
        if node.type in ("identifier", "shorthand_property_identifier", "shorthand_property_identifier_pattern") and _text(node) == _EFFECT:
            if node.id == binders[0].id:
                continue
            parent = node.parent
            if node.type == "identifier" and parent is not None and parent.type == "call_expression" and parent.child_by_field_name("function") == node:
                continue
            return False
    return True


def refusals(paths: Iterable[str], accessors: Iterable[str], flag_key: str, parse) -> dict[str, str]:
    """``{path: reason}`` for each file holding the shape for a listed accessor,
    its key the flag's string or a name that may hold it, whose ``call`` is not
    shown to be redux-saga's. ``parse(path)`` gives the file's tree or ``None``."""
    plain = plain_accessors(accessors)
    if not plain:
        return {}
    found: dict[str, str] = {}
    for path in paths:
        root = parse(path)
        if root is None:
            continue
        for node in _walk(root):
            shape = _shape(node)
            if shape is None or shape[0] not in plain:
                continue
            if shape[1].type == "string" and _string(shape[1]) != flag_key:
                continue
            if not proven(node):
                found[path] = (
                    f"line {node.start_point[0] + 1}: `yield call({shape[0]}, …)` reads the flag only when `call` is "
                    f"redux-saga's, imported unrenamed from `{EFFECTS_MODULE}` and bound nowhere else in the file"
                )
                break
    return found
