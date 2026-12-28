"""What a member of one of .NET's own types gives: ``DateTimeOffset.UtcNow``,
``int.Parse(text)``, ``day.AddDays(1)``, ``Math.Min(a, b)``, ``xs.Sum(x => x.Price)``.

The members of 16 types are in ``cs_platform_members.json``, which
``scripts/generate_cs_platform_members.py`` reads from .NET. Two rules hold for
every answer: the name must mean the platform's type at that place, and an
instance call must fit a method of the type itself, as C# otherwise takes an
extension method, which a package may have too.
"""

from __future__ import annotations

import functools
import json
import re
from pathlib import Path

from tree_sitter import Node

from flag_cleanup import cs_receiver_types
from flag_cleanup import cs_typeless_arms as arms
from flag_cleanup.cs_typeless_arms import _LAMBDAS, _WIDER, Written, _flat, _text

_KEYWORDS = {
    "string": "String", "int": "Int32", "long": "Int64", "short": "Int16", "byte": "Byte", "decimal": "Decimal",
    "double": "Double", "bool": "Boolean",
}
#: Parameter types that aren't in the table: whose ``X.Name`` is a value of each.
_VALUES_OF = {
    **{name: (name, "System") for name in ("StringComparison", "StringSplitOptions", "MidpointRounding", "DateTimeKind")},
    "IFormatProvider": ("CultureInfo", "System.Globalization"),
}
#: What ``Sum`` gives for each number it is given.
_SUMS = {
    **dict.fromkeys(("sbyte", "byte", "short", "ushort", "char", "int"), "int"), **dict.fromkeys(("uint", "long"), "long"),
    "float": "float", "double": "double", "decimal": "decimal",
}


#: Of the methods that put something into a collection: which type argument of the
#: collection each parameter has, ``None`` for a position.
_PUT = {
    **{(owner, "Add"): (0,) for owner in ("List", "IList", "ICollection", "HashSet", "ISet")},
    **{(owner, "Insert"): (None, 0) for owner in ("List", "IList")},
    ("Dictionary", "Add"): (0, 1), ("IDictionary", "Add"): (0, 1), ("Dictionary", "TryAdd"): (0, 1),
}


@functools.cache
def _table() -> dict[str, dict[str, dict]]:
    whole = json.loads(Path(__file__).with_suffix(".json").read_text(encoding="utf-8"))
    return {owner.rpartition(".")[2]: {"namespace": owner.rpartition(".")[0], **groups} for owner, groups in whole.items()}


def value_of(held: Written, name: str, types) -> Written | None:
    """The type of the property ``name`` of a value of the type ``held``."""
    owner = _owner(held, types)
    given = _table()[owner].get("instance", {}).get(name) if owner else None
    return _given(given, held, types) if given else None


def static_value(receiver: Node, name: str, path: str, types) -> Written | None:
    """The type of ``receiver.name``, where ``receiver`` names the type itself."""
    owner = _named(receiver, path, types)
    given = _table()[owner].get("static", {}).get(name) if owner else None
    return _given(given, Written(owner, path, receiver), types) if given else None


def called(call: Node, path: str, types, depth: int) -> Written | None:
    """What ``M`` in the call ``x.M(…)`` or ``x?.M(…)`` gives. The reader adds
    the ``?`` of the latter."""
    receiver, named = cs_receiver_types.call_parts(call)
    if receiver is None or named.type != "identifier":
        return None
    name, given = _text(named), _arguments(call)
    if name in ("Min", "Max") and arms._means_platform(receiver, "Math", "System", path, types):
        return _wider(given, call, path, types, depth)
    held = arms._type_of(receiver, path, types, depth + 1)
    if held is None:
        owner = _named(receiver, path, types)
        found = _table()[owner].get("static()", {}).get(name) if owner else None
        if found is None or _is_extended(name, types):  # `extension(Guid) { public static int Parse(int a) }`
            return None
        return _given(found, Written(owner, path, receiver), types)
    if call.child_by_field_name("function").type == "conditional_access_expression" and types.kind(held) == "nullable":
        held = arms._unlifted(held)
    return _aggregated(held, name, given, call, path, types, depth) or _called_on(held, name, given, path, types, depth)


def _called_on(held: Written, name: str, given: list[Node], path: str, types, depth: int) -> Written | None:
    owner = _owner(held, types)
    found = _table()[owner].get("instance()", {}).get(name) if owner else None
    if found is None or _is_extended(name, types):
        return None
    if not any(_fits(takes.split("; ") if takes else [], given, path, types, depth) for takes in found[1:]):
        return None
    return _given(found[0], held, types)


# ---------------------------------------------------------------------------
# Whose member it is


def _named(receiver: Node, path: str, types) -> str | None:
    """The type of the table that ``receiver`` names."""
    text = _flat(_text(receiver)).removeprefix("global::")
    if text in _KEYWORDS:
        return _KEYWORDS[text]
    simple = text.rpartition(".")[2]
    known = _table().get(simple)
    return simple if known and arms._means_platform(receiver, simple, known["namespace"], path, types) else None


def _owner(held: Written, types) -> str | None:
    """The type of the table that ``held`` is."""
    text = _flat(held.text).removeprefix("global::")
    if text.endswith("?"):
        if types.kind(held) != "ref":
            return None
        text = text[:-1]
    if text in _KEYWORDS:
        return _KEYWORDS[text]
    space, _, simple = text.rpartition(".")
    known = _table().get(simple)
    if known is None or space not in ("", known["namespace"]) or not _is_platform(simple, held, types):
        return None
    return simple if space or _is_imported(known["namespace"], held, types) else None


def _is_platform(simple: str, held: Written, types) -> bool:
    return types.declared(simple) == [] and simple not in types.imports(held.path)[1] and not arms._type_parameter(simple, held.at)


def _is_imported(namespace: str, held: Written, types) -> bool:
    return namespace in types.scope(held.path, held.at) or types.implicit_usings(held.path)


def _given(name: str, at: Written, types) -> Written | None:
    """The type ``name`` of the table, as it is written where ``at`` is."""
    space, _, simple = name.rpartition(".")
    if space and not (_is_platform(simple.rstrip("?[]"), at, types) and _is_imported(space, at, types)):
        return None
    return Written(simple, at.path, at.at)


def _is_extended(name: str, types) -> bool:
    """Whether the checkout may have an extension method ``name``."""
    methods = types.methods(name)
    return methods is None or any(arms._extends(m) for m, _ in methods)


# ---------------------------------------------------------------------------
# What it is given


def _arguments(call: Node) -> list[Node]:
    listed = call.child_by_field_name("arguments")
    return [a for a in listed.named_children if a.type == "argument"] if listed is not None else []


def _fits(takes: list[str], given: list[Node], path: str, types, depth: int) -> bool:
    """Whether the arguments are proven to fit the parameters ``takes``."""
    if len(takes) == 1 and takes[0].startswith("params "):
        element = takes[0].removeprefix("params ").removesuffix("[]")
        return all(_converts(a, element, path, types, depth) for a in given)
    if len(given) > len(takes) or not all(t.startswith("= ") for t in takes[len(given):]):
        return False
    return all(_converts(a, t.removeprefix("= "), path, types, depth) for a, t in zip(given, takes))


def _converts(argument: Node, wanted: str, path: str, types, depth: int) -> bool:
    value = arms._bare(argument.children[-1])  # `this` is no named node
    if value.type in _LAMBDAS or len(argument.children) != 1:  # a `ref`, an `out`, a name
        return False
    typeless = arms.typeless_kind(value)
    if typeless is not None:
        return typeless == "null" and wanted in ("string", "object")
    if wanted == "object":
        return True
    space, _, simple = wanted.rpartition(".")
    if simple in _VALUES_OF:
        return _is_value_of(value, _VALUES_OF[simple], path, types)
    held = arms._type_of(value, path, types, depth + 1)
    if held is None:
        return False
    text = _flat(held.text)
    if text == wanted or text == "string?" == wanted + "?":
        return True
    return wanted in _WIDER.get(text, ()) or bool(space) and _owner(held, types) == simple


def _is_value_of(value: Node, owner: tuple[str, str], path: str, types) -> bool:
    return value.type == "member_access_expression" and arms._means_platform(value.child_by_field_name("expression"), *owner, path, types)


def is_known_value(value: Node, path: str, types) -> bool:
    """Whether ``value`` is a member of a type like ``StringComparison``, of
    which none is ``dynamic``."""
    return any(_is_value_of(value, owner, path, types) for owner in _VALUES_OF.values())


# ---------------------------------------------------------------------------
# Several overloads


def _wider(given: list[Node], call: Node, path: str, types, depth: int) -> Written | None:
    """What ``Math.Min(a, b)`` gives: the type of the one that the other converts to."""
    if len(given) != 2:
        return None
    values = [a.children[-1] for a in given]
    held = [arms._type_of(v, path, types, depth + 1) for v in values]
    if None in held:
        return None
    one, other = (_flat(h.text) for h in held)
    if not {one, other} <= set(_WIDER) - {"char"}:
        return None
    if one == other:
        return Written(one, path, call)
    for own, wanted, wide in ((one, other, values[1]), (other, one, values[0])):
        if wanted in _WIDER[own]:
            # A constant `int` converts to a smaller type too, and the call may be of that.
            return Written(wanted, path, call) if wanted != "int" or arms._varies(wide, path, types) else None
    return None


def _aggregated(held: Written, name: str, given: list[Node], call: Node, path: str, types, depth: int) -> Written | None:
    """What LINQ's ``Count``, ``Max``, ``Min`` and ``Sum`` over ``held`` give."""
    from flag_cleanup import cs_value_types  # it imports this module

    if name not in ("Count", "Max", "Min", "Sum") or len(given) > 1 or _is_extended(name, types):
        return None
    element = cs_value_types._element(held, types)
    if element is None or not _is_imported("System.Linq", Written("", path, call), types):
        return None
    if name == "Count":
        return Written("int", path, call)
    if given:
        lambda_ = given[0].children[-1]
        made = lambda_.child_by_field_name("body") if lambda_.type == "lambda_expression" else None
        if made is None or any(_text(c) == "async" for c in lambda_.children) or lambda_.child_by_field_name("type") is not None:
            return None  # `decimal (n) => n.Count`: the body has another type
        element = arms._type_of(made, path, types, depth + 1)
        if element is None:
            return None
    text = _flat(element.text)
    if name == "Sum":
        number = _SUMS.get(text.rstrip("?"))
        return Written(number + "?" * text.endswith("?"), path, call) if number is not None else None
    kind = types.kind(element)
    if kind == "ref":  # null for no elements
        return element if text.endswith("?") else Written(element.text + "?", element.path, element.at)
    return element if kind in ("value", "nullable") else None


def parameter_of(argument: Node, call: Node, path: str, types) -> Written | None:
    """The type a collection's own ``Add``, ``Insert`` or ``TryAdd`` takes
    ``argument`` as: ``T`` for ``xs.Add(…)`` of a ``List<T>``."""
    from flag_cleanup import cs_value_types  # it imports this module

    receiver, named = cs_receiver_types.call_parts(call)
    name, given = _text(named), _arguments(call)
    if receiver is None or name not in ("Add", "Insert", "TryAdd") or _is_extended(name, types) or argument.child_by_field_name("name") is not None:
        return None
    held = arms._type_of(receiver, path, types)
    found = cs_value_types._platform(held, frozenset(owner for owner, _ in _PUT), types)
    takes = _PUT.get((found[0], name), ()) if found is not None else ()
    if len(takes) != len(given) or takes[given.index(argument)] is None:
        return None
    return cs_value_types._part(found[1][takes[given.index(argument)]], held)
