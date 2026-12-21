"""A flag forced off in a listed flag map: ``featureToggles = { ...featureToggles, [K]: false }``.

Under ``flag-maps`` a flag-keyed entry of an object literal refuses the flag,
since it may write the flag into a map whose reads the run folds. One shape
writes exactly the value a removal turning the flag OFF folds every read to:
an entry ``[K]: false`` (or ``'key': false``) of an object literal that is the
whole new value of a listed map, assigned by a plain ``=`` to its name or
declaring it. Removed as off, every read of ``K`` is already ``false``, so the
entry is seen only by something enumerating the map. That CAN tell it from its
absence (the key is listed with ``false``, then not at all). It is harmless
while the server serves the removed flag as off, as a removal says it does, so
the entry is deleted with the flag and listed in the pull request for review.
Removed as on, the entry switches the flag back off under some condition,
which the removal cannot keep, so the flag is refused, naming the line.

The proof, for each such entry, all of:

* not in a test file (:func:`ts_table_reads.is_test_path`); a test's pins are
  judged as pins;
* the object's every member is a spread or a plain pair (no getter, setter or
  method, which runs code when the object is built or read);
* the key is the flag's: a string literal of it, or a name whose ONE binding
  in the file is a top-level ``const`` holding the key, or an unrenamed import
  of such a ``const`` from the file declaring it.

A forced-off entry is otherwise accounted like a defaults-table entry
(:mod:`ts_defaults_tables`): the same :class:`~ts_defaults_tables.Entry`, the
same proving state for key-constant accounting, and a clone of the computed-key
delete rule restricted to the map's assignment or declaration.
"""

from __future__ import annotations

import os

from tree_sitter import Node

from flag_cleanup import ts_flag_maps, ts_syntax, ts_table_reads
from flag_cleanup.ts_defaults_tables import (
    Entry,
    _bindings,
    _resolves_to,
    _statement_source,
    _top_const,
    _top_string_consts,
)
from flag_cleanup.ts_flag_maps import _string_value, _text, decoded

#: Members an object literal may hold beside the entry: a spread or a plain pair.
_PLAIN_MEMBERS = frozenset({"spread_element", "pair", "comment"})


def _target(obj: Node) -> tuple[str, str] | None:
    """``(map name, kind)`` when ``obj`` is the whole new value of a listed map:
    ``kind`` is ``"assignment"`` for ``M = {…}`` and ``"table"`` for a
    declaration ``M = {…}``. ``None`` otherwise."""
    parent = obj.parent
    if parent is None:
        return None
    if parent.type == "assignment_expression" and parent.child_by_field_name("right") == obj:
        target, kind = parent.child_by_field_name("left"), "assignment"
    elif parent.type == "variable_declarator" and parent.child_by_field_name("value") == obj:
        target, kind = parent.child_by_field_name("name"), "table"
    else:
        return None
    if target is None or target.type != "identifier":
        return None
    name = _text(target)
    return (name, kind) if name in ts_flag_maps.names() else None


def _type_only(specifier: Node) -> bool:
    """Whether the import specifier imports a type only (``import type``, ``type X``)."""
    node: Node | None = specifier
    while node is not None and node.type != "import_statement":
        if any(c.type == "type" for c in node.children):
            return True
        node = node.parent
    return node is not None and any(c.type == "type" for c in node.children)


def _key_consts(code: dict[str, str], parse) -> dict[str, dict[str, str]]:
    """``{path: {name: value}}`` of each file's top-level string ``const``s."""
    return {path: _top_string_consts(parse(path)) for path in code}


def _is_flag_key(key: Node, path: str, root: Node, flag_key: str, consts: dict[str, dict[str, str]]) -> str | None:
    """The spelling of ``key`` when it is provably the flag's key, else ``None``."""
    if key.type == "string":
        return flag_key if _string_value(key) == flag_key else None
    if key.type != "computed_property_name":
        return None
    named = [c for c in key.named_children if c.type != "comment"]
    if len(named) != 1 or named[0].type != "identifier":
        return None
    name = _text(named[0])
    if decoded(name) != name:
        return None
    bindings = _bindings(root, name)
    if len(bindings) != 1:
        return None
    holder = bindings[0].parent
    if holder is None:
        return None
    if holder.type == "variable_declarator":
        return name if _top_const(holder) and consts.get(path, {}).get(name) == flag_key else None
    if holder.type != "import_specifier" or holder.child_by_field_name("alias") is not None:
        return None
    if _type_only(holder):
        return None
    source = _statement_source(holder)
    if source is None:
        return None
    for other, held in consts.items():
        if held.get(name) == flag_key and _resolves_to(source, path, other):
            return name
    return None


def entries(repo_dir: str, flag_key: str) -> list[Entry]:
    """Every forced-off entry for ``flag_key`` in the checkout's non-test code."""
    if not ts_flag_maps.names():
        return []
    code: dict[str, str] = {}
    for path in ts_flag_maps.listing(repo_dir):
        if path.endswith(ts_flag_maps.CODE_SUFFIXES):
            text = ts_flag_maps._read(path)
            if text is not None:
                code[path] = text
    parsed: dict[str, Node] = {}

    def parse(path: str) -> Node:
        if path not in parsed:
            parsed[path] = ts_syntax._parse(code[path], ts_flag_maps._language(path))
        return parsed[path]

    consts: dict[str, dict[str, str]] | None = None
    found: list[Entry] = []
    for path, text in code.items():
        if ts_table_reads.is_test_path(path, text, repo_dir):
            continue
        if not any(name in text for name in ts_flag_maps.names()):
            continue
        root = parse(path)
        for obj in ts_syntax._walk(root):
            target = _target(obj) if obj.type == "object" else None
            if target is None or any(m.type not in _PLAIN_MEMBERS for m in obj.named_children):
                continue
            for pair in obj.named_children:
                value = pair.child_by_field_name("value") if pair.type == "pair" else None
                key = pair.child_by_field_name("key") if pair.type == "pair" else None
                if value is None or value.type != "false" or key is None:
                    continue
                if consts is None:
                    # Only a file spelling the key can declare a constant of it.
                    consts = _key_consts({p: t for p, t in code.items() if flag_key in t}, parse)
                spelled = _is_flag_key(key, path, root, flag_key, consts)
                if spelled is None:
                    continue
                found.append(
                    Entry(
                        path, target[0], spelled, key.type == "computed_property_name",
                        pair.start_point[0] + 1, pair.start_byte, pair.end_byte, target[1],
                    )
                )
    return found
