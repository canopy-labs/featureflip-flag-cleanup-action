"""The Minitest tests a class makes with ``define_method``.

``define_method(:test_a) do … end`` is ``def test_a`` in every way a removal cares about, and is
decided like one (:func:`name_of`).

``define_method("test_#{kind}") do … end`` makes one test per value of ``kind``, so there is no
one test to delete, and ``define_method(name)`` may make a test or a helper. No such definition
is ever cut. The finished file is asked about each one it holds
(:func:`flag_cleanup.mock_stubs.ruby_run_time_tests`): one whose name starts with ``test_`` in
the code (:func:`many`) refuses the flag when one of its tests may run with the removed value,
and any other (:func:`unread`) is only named in the pull request.

A class's own ``test`` macro makes no test itself: each call of it does, and is decided alone.
"""

from __future__ import annotations

import re

from tree_sitter import Node

from flag_cleanup.unused import _walk

#: What copies a method that is there already: another name for it, no test of its own.
_COPIES = frozenset({"instance_method", "public_instance_method", "method", "public_method"})
_RUNS = frozenset({"instance_eval", "instance_exec"})
#: All a test does that has no body yet, whatever the flag.
_UNWRITTEN = frozenset({"flunk", "skip"})
#: A class so named may be opened a second time here, without its superclass.
_TEST_CLASS = re.compile(r"Test|Spec|Case")
_METHODS = frozenset({"method", "singleton_method"})


def name_of(node: Node) -> str | None:
    """The name of the one test ``node`` makes; ``None`` when it makes none, or several."""
    name = spelled(node) if _defines(node) else None
    return name if name is not None and name.startswith("test_") else None


def makes_test(node: Node) -> bool:
    return name_of(node) is not None or many(node)


def many(node: Node) -> bool:
    """Whether ``node`` makes tests whose names start with ``test_`` in the code and end in
    something it puts together, right in a class that may run them."""
    return _kind(node) == "many"


def unread(node: Node) -> bool:
    """Whether ``node`` may make a test, but nothing in the code says so for sure."""
    return _kind(node) == "unread"


def may_make_test(node: Node) -> bool:
    return name_of(node) is not None or _kind(node) is not None


#: What :func:`_kind` has answered, by node, and the classes of a file, by its root. Each holds the
#: node it is about, so no other can have the same id.
_KINDS: dict[int, tuple[Node, str | None]] = {}
_CLASSES: dict[int, tuple[Node, dict[str, list[Node]]]] = {}


def _kind(node: Node) -> str | None:
    if not _defines(node):
        return None
    held = _KINDS.get(node.id)
    if held is None or held[0] != node:
        if len(_KINDS) > 20_000:
            _KINDS.clear()
        held = _KINDS[node.id] = (node, "many" if _is_many(node) else "unread" if _is_unread(node) else None)
    return held[1]


def _is_many(node: Node) -> bool:
    if not (_opening(node) or "").startswith("test_") or spelled(node) is not None:
        return False
    return not _unwritten_or_handed_on(node) and _method_around(node) is None and not _runs_no_tests(node)


def _is_unread(node: Node) -> bool:
    if spelled(node) is not None or _unwritten_or_handed_on(node):
        return False
    opening = _opening(node) or ""
    if not opening.startswith("test_") and not "test_".startswith(opening):
        return False
    return class_of(node) is not None and not _runs_no_tests(node)


def spelled(node: Node) -> str | None:
    """The method name that is all of the first argument of ``node``."""
    held = _arguments(node)
    return _plain(held[0]) if held else None


def written(node: Node) -> str:
    """The first argument of ``node``, as the code has it."""
    return _text(_arguments(node)[0])


def class_of(node: Node) -> Node | None:
    """The class or module around ``node``, or the call that makes it: ``Class.new(…) do``."""
    holder = node.parent
    while holder is not None:
        if holder.type in ("class", "module") and holder.is_named or holder.type == "call" and _makes_class(holder):
            return holder
        holder = holder.parent
    return None


def _defines(node: Node) -> bool:
    if node.type != "call" or _text(node.child_by_field_name("method")) != "define_method":
        return False
    receiver = node.child_by_field_name("receiver")
    if receiver is not None and receiver.type not in ("self", "constant", "scope_resolution"):
        return False
    held = _arguments(node)
    return bool(held) and (node.child_by_field_name("block") is not None or len(held) == 2 and not _copies(held[1]))


def _copies(node: Node) -> bool:
    return node.type == "call" and _text(node.child_by_field_name("method")) in _COPIES


def _plain(node: Node) -> str | None:
    if node.type == "simple_symbol":
        return _text(node)[1:]
    if node.type in ("string", "delimited_symbol"):
        held = node.named_children
        return _text(held[0]) if len(held) == 1 and held[0].type == "string_content" else None
    return None


def _opening(node: Node) -> str | None:
    """The first letters of the name, where the code spells them out."""
    first = _arguments(node)[0]
    while first.type == "binary" and (left := first.child_by_field_name("left")) is not None:
        first = left
    if first.type in ("string", "delimited_symbol") and first.named_children and first.named_children[0].type == "string_content":
        return _text(first.named_children[0]).split("%")[0]  # "test_%s" % kind
    return None


def _unwritten_or_handed_on(node: Node) -> bool:
    """Whether the body is only the block the macro around it was given
    (``def self.test(name, &body)``), or a ``flunk`` for want of one."""
    block = node.child_by_field_name("block")
    if block is None:
        given = _arguments(node)[1]
        return given.type == "block_argument" and _is_macro_block(node, given)
    body = next((c for c in block.named_children if c.type in ("block_body", "body_statement")), None)
    statements = [c for c in body.named_children if c.type != "comment"] if body is not None else []
    if len(statements) != 1:
        return False
    only = statements[0]
    if only.type == "identifier":
        return _text(only) in _UNWRITTEN
    receiver = only.child_by_field_name("receiver")
    if only.type != "call" or receiver is not None and receiver.type != "self":
        return False
    called = _text(only.child_by_field_name("method"))
    handed = [c for c in _arguments(only) if c.type == "block_argument"]
    return called in _UNWRITTEN or called in _RUNS and len(handed) == 1 and _is_macro_block(node, handed[0])


def _is_macro_block(node: Node, given: Node) -> bool:
    """Whether ``given`` is the block parameter of the method ``node`` is in, by name or a bare ``&``."""
    method = _method_around(node)
    parameters = method.child_by_field_name("parameters") if method is not None else None
    taken = [c for c in parameters.named_children if c.type == "block_parameter"] if parameters is not None else []
    return bool(taken) and _text(taken[0]).lstrip("&") == _text(given).lstrip("&")


def _method_around(node: Node) -> Node | None:
    around, holder = class_of(node), node.parent
    while holder is not None and (around is None or holder.id != around.id):
        if holder.type in _METHODS:
            return holder
        holder = holder.parent
    return None


def _runs_no_tests(node: Node) -> bool:
    """Whether ``node`` is in an RSpec group, or in a class this file shows to be built on nothing
    that runs tests. (A module, or a class opened here a second time, may be part of a test class.)"""
    receiver = node.child_by_field_name("receiver")
    around = class_of(node)
    if around is None:
        holder = node.parent
        while holder is not None and _text(holder.child_by_field_name("receiver")) != "RSpec":
            holder = holder.parent
        return holder is not None
    if around.type == "module" or receiver is not None and receiver.type != "self":
        return False
    if around.type == "call":
        return _text(around.child_by_field_name("receiver")) in ("Struct", "Data") or not _arguments(around)
    classes = _classes(around)
    pending, seen = [_last(around.child_by_field_name("name"))], set()
    while pending:
        name = pending.pop()
        if name in seen:
            continue
        seen.add(name)
        if name not in classes or _TEST_CLASS.search(name):
            return False
        for above in filter(None, (c.child_by_field_name("superclass") for c in classes[name])):
            base = above.named_children[0] if above.named_children else None
            if base is None or base.type == "call" and _text(base.child_by_field_name("receiver")) not in ("Struct", "Data"):
                return False
            if base.type != "call":
                pending.append(_last(base))
    return True


def _classes(node: Node) -> dict[str, list[Node]]:
    """The classes of the file ``node`` is in, by the last part of their names."""
    root = node
    while root.parent is not None:
        root = root.parent
    held = _CLASSES.get(root.id)
    if held is None or held[0] != root:
        found: dict[str, list[Node]] = {}
        for other in _walk(root):
            if other.type == "class" and other.is_named:
                found.setdefault(_last(other.child_by_field_name("name")), []).append(other)
        if len(_CLASSES) > 8:
            _CLASSES.clear()
        held = _CLASSES[root.id] = (root, found)
    return held[1]


def _makes_class(call: Node) -> bool:
    return (
        call.child_by_field_name("block") is not None
        and (_text(call.child_by_field_name("receiver")), _text(call.child_by_field_name("method")))
        in (("Class", "new"), ("Module", "new"), ("Struct", "new"), ("Data", "define"))
    )


def _arguments(call: Node) -> list[Node]:
    held = call.child_by_field_name("arguments")
    return [c for c in held.named_children if c.type != "comment"] if held is not None else []


def _last(name: Node | None) -> str:
    return _text(name).split("::")[-1]


def _text(node: Node | None) -> str:
    return node.text.decode("utf-8", "replace") if node is not None else ""
