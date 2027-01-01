"""An ``enum`` entry is taken to keep its value while the program runs.

The compiler refuses a write to one, so the run assumes it too where nothing
can be read either way: at a load of a file whose name only the run knows
(``require(path)``), and at ``Object.keys``, ``Object.values`` and
``Object.entries`` of the enum, taken to be the language's own. Both are
reported, and neither keeps the reads of the entry
(:attr:`flag_cleanup.cross_file_keys.Refusal.unread`).

Only of an ``enum`` with one declaration: not of an ``as const`` object or a
class, nor of an enum merged with a second one or a namespace. And only while no
file shows a write (:func:`written`). A write through a name the run follows to
the enum is judged by the escape scan (``cross_file_ts.enum_escapes``); this
looks for one through any other object, by the names it spells. Not seen: a
write by a name put together at run time or held in another file.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from pathlib import Path

from tree_sitter import Node

from flag_cleanup import cross_file_keys as xk
from flag_cleanup import cross_file_ts as cft
from flag_cleanup import source_index, ts_scope, ts_syntax

_LISTS = frozenset({"keys", "values", "entries"})
#: Calls that write a property of what they are handed, by their last name.
_WRITERS = frozenset({
    "assign", "defineProperty", "defineProperties", "set", "setProperty", "deleteProperty", "extend", "merge",
    "replaceProperty", "spyOn", "stub", "replace", "replaceGetter", "define", "mock", "__defineGetter__",
})
_KEYS = frozenset({"property_identifier", "shorthand_property_identifier", "string_fragment"})
_PATTERN_KEYS = frozenset({"property_identifier", "shorthand_property_identifier_pattern", "string"})


def constant(decl: xk.KeyDeclaration) -> bool:
    """Whether the owner of ``decl`` is an ``enum`` its module declares once."""
    return cft._plain_enum(decl, once=True)


def listed(node: Node, root: Node) -> bool:
    """Whether the whole use at ``node`` (casts unwrapped) is the one argument
    of ``Object.keys``, ``.values`` or ``.entries``, whose ``Object`` the file
    binds to nothing."""
    outer = cft._outer(node)
    arguments = outer.parent
    call = arguments.parent if arguments is not None and arguments.type == "arguments" else None
    if call is None or call.type != "call_expression" or [
        c for c in arguments.named_children if c.type != "comment"
    ] != [outer]:
        return False
    function = call.child_by_field_name("function")
    if function is None or function.type != "member_expression":
        return False
    obj, prop = function.child_by_field_name("object"), function.child_by_field_name("property")
    return (
        obj is not None and obj.type == "identifier" and cft._text(obj) == "Object"
        and prop is not None and cft._text(prop) in _LISTS
        and not ts_scope.bindings(root, "Object")
    )


def written(path: str, source: str, entries: Iterable[xk.KeyDeclaration]) -> set[str]:
    """The entries (``Owner.NAME``) of ``entries`` that ``source`` shows a
    write of, through any object, or whose owner it takes whole off one."""
    names: dict[str, set[str]] = {}
    owners: dict[str, set[str]] = {}
    for decl in entries:
        for name in (decl.name, decl.owner):
            if name and name != "default" and name in source:
                names.setdefault(name, set()).add(decl.entry)
        if decl.owner in names:
            owners.setdefault(decl.owner, set()).add(decl.entry)
    if not names:
        return set()
    every = {e for found in names.values() for e in found}
    if Path(path).suffix in source_index.COMPONENT_SUFFIXES:
        # Its markup is not parsed: any spelling beside a write counts.
        return every if re.search(rf"(?<![=!<>])=(?![=>])|\bdelete\b|\b(?:{'|'.join(_WRITERS)})\b", source) else set()
    root = ts_syntax._parse(source, cft._language(path))
    if root.has_error:
        return every
    found: set[str] = set()
    # Code in a string (`new Function("o.FollowSort = 'x'")`).
    spelled = "|".join(map(re.escape, sorted(names)))
    in_text = re.compile(rf"\.\s*({spelled})\s*(?:[-+*/%&|^?]+)?=(?![=>])")
    held = _held(root, names.keys())
    for node in cft._walk(root):
        if node.type in ("member_expression", "subscript_expression"):
            name = _member(node)
            if name is None and not cft._hands_on_member(node):  # `x[K] = ...`
                found |= {e for n in held.get(cft._text(node.child_by_field_name("index")), ()) for e in names[n]}
            if name in names and not cft._hands_on_member(node):
                found |= names[name]
            if name in owners and _taken_whole(node, root):
                found |= owners[name]
        elif node.type == "call_expression":
            found |= {e for name in _named_by(node, held) & names.keys() for e in names[name]}
        elif node.type == "object_pattern":
            found |= {e for name in _pattern_keys(node) & owners.keys() for e in owners[name]}
        elif node.type == "enum_declaration" and cft._text(node.child_by_field_name("name")) in owners:
            if cft._within(node, ("ambient_declaration",)) is not None:
                found |= owners[cft._text(node.child_by_field_name("name"))]
        elif node.type == "string_fragment":
            for match in in_text.finditer(cft._text(node)):
                found |= names[match.group(1)]
    return found


def _member(node: Node) -> str | None:
    if node.type == "member_expression":
        return cft._text(node.child_by_field_name("property"))
    return cft._literal(node.child_by_field_name("index"))


def _taken_whole(node: Node, root: Node) -> bool:
    """Whether ``node``, an object's member named like the owner, is used as
    more than the object of a read."""
    return not (
        cft._taken_member(node) is not None
        or cft._read_only_use(node)
        or cft._copied(node)
        or listed(node, root)
        or cft._in_type(node)
    )


def _spelled(value: Node) -> set[str]:
    """Each string, each step of a path in one (``"Flags.X"``) and each key of
    an object in ``value``."""
    return {
        step for n in cft._walk(value)
        if n.type in _KEYS and not (n.parent is not None and n.parent.type == "member_expression")
        for step in re.split(r"[.\[\]]", cft._text(n))
    }


def _held(root: Node, names: Iterable[str]) -> dict[str, set[str]]:
    """The ``names`` the value of each variable of the file spells."""
    wanted = set(names)
    found: dict[str, set[str]] = {}
    for node in cft._walk(root):
        if node.type == "variable_declarator" and (value := node.child_by_field_name("value")) is not None:
            if value.type in cft._FUNCTION_NODES:
                continue
            if any(name in cft._text(value) for name in wanted) and (hit := _spelled(value) & wanted):
                found.setdefault(cft._text(node.child_by_field_name("name")), set()).update(hit)
    return found


def _named_by(call: Node, held: dict[str, set[str]]) -> set[str]:
    """The names a call that may write a property spells among its arguments,
    or hands on in a variable of the file."""
    function = call.child_by_field_name("function")
    if function is None or cft._text(function).rpartition(".")[2].strip("\"'`[]() ") not in _WRITERS:
        return set()
    arguments = call.child_by_field_name("arguments")
    if arguments is None:
        return set()
    return _spelled(arguments).union(
        *(held.get(cft._text(n), ()) for n in cft._walk(arguments) if n.type == "identifier")
    )


def _pattern_keys(pattern: Node) -> set[str]:
    """The names ``pattern`` takes off an object, unless that is a module
    loaded by a plain name, whose uses the escape scan judges."""
    holder = pattern.parent
    value = holder.child_by_field_name("value") if holder is not None and holder.type == "variable_declarator" else None
    if value is not None and re.search(r"\b(?:require|import)\s*\(\s*(['\"])[^'\"]*\1\s*\)\s*$", cft._text(value)):
        return set()
    keys = (p.child_by_field_name("key") or p for p in pattern.named_children)
    return {cft._text(k).strip("'\"") for k in keys if k.type in _PATTERN_KEYS}
