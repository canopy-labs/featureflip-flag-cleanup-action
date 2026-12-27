"""A second check beside a Dart accessor's lookup, dropped when the flag is off.

``m(p) && <lookup>`` is false once the lookup is, whatever ``m`` answers. The
read can go only if running ``m`` has no effect and cannot throw. This does not
work that out for code in general: it accepts ONE shape, written out in full,
and :mod:`~flag_cleanup.dart_entry_accessors` judges anything else as if this
module did not exist::

    class A {                              // no type parameters
      final C f;
      bool m(Owner p) => switch (p) {
        Owner.other => ...,                // plain arms of other entries
        Owner.entry => f.g,
        ...
      };
      bool accessor(Owner q) => m(q) && <lookup>;
    }
    class C { final bool g; }              // no type parameters

- ``f`` and ``g`` are plain ``final`` fields: not ``late``, ``static``,
  ``external``, ``abstract`` or nullable;
- no subtype of ``A`` or ``C``, nor a mixin one applies, declares ``f``, ``g``,
  ``m`` or ``noSuchMethod``, and nothing implements ``C``. A mock that only
  implements ``A`` and declares none of them is fine: it runs none of this code;
- ``C`` and ``Owner`` are the checkout's only types of their names, and what the
  names mean in ``A``'s file: declared there, or brought by a direct import
  without a prefix. No parameter, member or prefix there takes one of the names;
- every Dart file spelling either class's name parses, and both files have null
  safety, without which ``f`` may hold null.

Every node is compared with a written-out tree (:func:`_match`): a child more or
less, a comment included, refuses. Source text is never joined or searched, where
``throw _c.g`` could pass for ``throw_c.g``.

To accept another shape, add it here in full; never evaluate a part of it.
"""

from __future__ import annotations

import re
from pathlib import Path

from tree_sitter import Node

from flag_cleanup import cross_file_dart, dart_namespace, source_index
from flag_cleanup import dart_entry_accessors as dea

_text = dea._text
_NULL_SAFETY = (2, 12)
_VERSION_COMMENT = re.compile(rb"^[ \t]*//[ \t]*@dart[ \t]*=[ \t]*(\d+)\.(\d+)", re.MULTILINE)
_LOWER_BOUND = re.compile(r"(?:\^|>=?|^)\s*(\d+)\.(\d+)")

#: In a tree for :func:`_match`: any one name, handed back.
_ANY = object()
_NAME = ("identifier", _ANY)


def rest_of(
    ctx: dea._Context, decl: dea._Decl, parameter: str, entry: dea.Entry, expression: list[Node]
) -> list[Node] | None:
    """The other operand, ``<lookup>``, when the accessor's body ``expression``
    is ``m(p) && <lookup>`` and ``m(p)`` has the accepted shape."""
    sides = _split(expression)
    holder = decl.holder
    if sides is None or holder is None or not _plain_class(holder):
        return None
    check, rest = sides
    method = _own_call(check, parameter)
    if method is None:
        return None
    read = _arm(ctx, (decl.path, holder), method, entry)
    if read is None:
        return None
    field, value, inner_parameter = read
    # The names the shape relies on, and what else could take one of them.
    if {parameter, inner_parameter} & {field, method, entry.owner, "bool"}:
        return None
    class_name = _field_type(holder, field)
    if class_name is None:
        return None
    located = _the_type(ctx, decl.path, class_name)
    if located is None or not _plain_class(located[1]) or _field_type(located[1], value) != "bool":
        return None
    if _the_type(ctx, decl.path, entry.owner) is None or not dea._no_type(ctx, "bool"):
        return None
    if _member_names(holder) & {class_name, entry.owner, "bool"} or "bool" in _member_names(located[1]):
        return None
    if not all(_null_safe(ctx, path) for path in (decl.path, located[0])):
        return None
    if not _inherited(ctx, (decl.path, holder), {field, method}, implementers=True):
        return None
    return rest if _inherited(ctx, located, {value}, implementers=False) else None


# -- the shape -------------------------------------------------------------------


def _match(nodes: list[Node], trees: list) -> list[str] | None:
    """The names standing at each ``_ANY``, in order, when ``nodes`` are exactly
    ``trees``: ``"type"`` for a token, ``(type, text)`` for a leaf, and
    ``(type, [children])`` for a node with exactly those children."""
    if len(nodes) != len(trees):
        return None
    names: list[str] = []
    for node, tree in zip(nodes, trees):
        kind, inside = (tree, tree) if isinstance(tree, str) else tree
        if node.type != kind:
            return None
        if isinstance(inside, list):
            below = _match(node.children, inside)
            if below is None:
                return None
            names += below
        elif node.children or inside is not _ANY and _text(node) != inside:
            return None
        elif inside is _ANY:
            names.append(_text(node))
    return names


def _split(expression: list[Node]) -> tuple[list[Node], list[Node]] | None:
    """The two sides of ``a && b``."""
    if len(expression) != 1 or expression[0].type != "logical_and_expression":
        return None
    children = expression[0].children
    operators = [i for i, c in enumerate(children) if c.type == "logical_and_operator"]
    return (children[: operators[0]], children[operators[0] + 1 :]) if len(operators) == 1 else None


def _own_call(nodes: list[Node], parameter: str) -> str | None:
    """``m`` of a bare ``m(p)``."""
    arguments = ("arguments", ["(", ("argument", [("identifier", parameter)]), ")"])
    names = _match(nodes, [_NAME, ("selector", [("argument_part", [arguments])])])
    return None if names is None else names[0]


def _arm(
    ctx: dea._Context, located: tuple[str, Node], method: str, entry: dea.Entry
) -> tuple[str, str, str] | None:
    """``(f, g, p)`` of ``bool m(Owner p) => switch (p) { ... Owner.entry => f.g``."""
    members = dea._members(ctx, located, method)
    if members is None or len(members) != 1 or members[0].external or members[0].body is None:
        return None
    formal = ("formal_parameter", [("type_identifier", entry.owner), _NAME])
    heading = [("type_identifier", "bool"), ("identifier", method), ("formal_parameter_list", ["(", formal, ")"])]
    signature, body = members[0].signature, members[0].body.children
    # A `static` stands beside the signature.
    names = _match(signature.parent.children, [("function_signature", heading)])
    if names is None or [c.type for c in body] != ["=>", "switch_expression", ";"]:
        return None
    subject = ("parenthesized_expression", ["(", ("identifier", names[0]), ")"])
    if _match(body[1].children[:3], ["switch", subject, "{"]) is None:
        return None
    others = dea._other_entries(ctx, entry)
    pattern = ("constant_pattern", [("qualified", [("type_identifier", entry.owner), ".", _NAME])])
    member = ("selector", [("unconditional_assignable_selector", [".", _NAME])])
    for case in (c for c in body[1].named_children[1:] if c.type not in dea._COMMENTS):
        named = _match(case.children[:2], [pattern, "=>"]) if case.type == "switch_expression_case" else None
        if named is None:
            return None
        if named[0] == entry.name:
            read = _match(case.children[2:], [_NAME, member])
            return None if read is None else (read[0], read[1], names[0])
        if named[0] not in others:
            return None
    return None


def _plain_class(holder: Node) -> bool:
    return holder.type == "class_definition" and not any(c.type == "type_parameters" for c in holder.named_children)


def _body(holder: Node) -> Node | None:
    return next((c for c in holder.named_children if c.type in dea._BODIES), None)


def _field_type(holder: Node, name: str) -> str | None:
    """The type of the plain ``final T name`` the class itself declares."""
    body = _body(holder)
    found: list[str | None] = []
    for declaration in () if body is None else body.named_children:
        for held in (c for c in declaration.children if c.type == "initialized_identifier_list"):
            if any(_match(i.children[:1], [("identifier", name)]) is not None for i in held.named_children):
                plain = _match(declaration.children[:-1], [("final_builtin", ["final"]), ("type_identifier", _ANY)])
                found.append(plain[0] if plain is not None and declaration.children[-1].id == held.id else None)
    return found[0] if len(found) == 1 else None


# -- what the names mean, and what may stand in for the members --------------------


def _member_names(holder: Node) -> set[str]:
    body = _body(holder)
    return set() if body is None else dart_namespace.member_names(body)


def _the_type(ctx: dea._Context, path: str, name: str) -> tuple[str, Node] | None:
    """``(file, declaration)`` of the checkout's only type called ``name``,
    when that is what the name means in ``path``."""
    declared = dea._type_declarations(ctx, name)
    if dea._files_spelling(ctx, name) is None or declared is None or len(declared) != 1:
        return None
    home, program = dea._path_of(ctx, declared[0]), _program(ctx, path)
    if home is None or program is None:
        return None
    imports = cross_file_dart._imports(program)
    if any(i.prefix == name for i in imports):
        return None
    if home != path:
        root = Path(source_index.checkout_root(ctx.repo_dir)).resolve()
        leads = [
            dart_namespace.locate(i.uris[0], Path(path), root)
            for i in imports
            if i.prefix is None and len(i.uris) == 1 and i.uris[0] is not None and i.brings(name)
        ]
        if not any(lead is not None and lead.resolve() == Path(home).resolve() for lead in leads):
            return None
    return home, declared[0].parent


def _program(ctx: dea._Context, path: str) -> Node | None:
    data = next((d for p, d in dea._texts(ctx) or () if p == path), None)
    program = None if data is None else dea._parse(ctx, path, data)
    return None if program is None or program.has_error else program


def _inherited(ctx: dea._Context, located: tuple[str, Node], names: set[str], *, implementers: bool) -> bool:
    """Whether every subtype of the class at ``located`` keeps its ``names``, and
    unless ``implementers`` are allowed, none implements it. ``_subtypes`` is None
    when a Dart file spelling the class's name does not parse."""
    class_name = dea._name_of(located[1])
    subtypes = None if class_name is None else dea._subtypes(ctx, class_name)
    if subtypes is None or dea._members(ctx, located, "noSuchMethod") != []:
        return False
    for subtype in subtypes:
        applied = dea._mixins_of(ctx, subtype)
        if applied is None:
            return False
        for held in (subtype, *applied):
            if any(dea._members(ctx, held, name) != [] for name in (*names, "noSuchMethod")):
                return False
        heading = [c for c in dea._named_holder(subtype[1]).named_children if c.type not in dea._BODIES]
        if not implementers and any(n.type in ("interfaces", "mixin_on") for c in heading for n in dea._walk(c)):
            return False
    return True


def _null_safe(ctx: dea._Context, path: str) -> bool:
    """Whether ``path`` is certainly in a language version with null safety: by
    its package's SDK constraint, and by its own ``// @dart=`` comment."""
    root = Path(source_index.checkout_root(ctx.repo_dir)).resolve()
    home = dart_namespace.package_root(Path(path).resolve(), root)
    data = next((d for p, d in dea._texts(ctx) or () if p == path), b"")
    try:
        pubspec = None if home is None else dart_namespace._pubspec(home, root)
        environment = (pubspec or {}).get("environment")
        constraint = environment.get("sdk") if isinstance(environment, dict) else None
        bound = _LOWER_BOUND.search(str(constraint or ""))
        versions = [bound, *_VERSION_COMMENT.finditer(data)]
        return all(v is not None and (int(v.group(1)), int(v.group(2))) >= _NULL_SAFETY for v in versions)
    except (ValueError, LookupError, AttributeError, RecursionError):
        return False  # a value YAML or Python cannot make (`!!bool maybe`), or nesting too deep
