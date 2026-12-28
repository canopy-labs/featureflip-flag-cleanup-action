"""What type a C# value has where no declaration spells it on the value itself.

:func:`cs_typeless_arms._type_of` reads a type off a declaration: a local, a
parameter, a member, a method's result. This module adds what C# derives from
such a type by a fixed rule: the element a ``foreach`` or a LINQ lambda is given,
the element of a tuple, what ``v.Value``, ``list[i]`` and ``a ?? b`` give, and the
result of arithmetic on two read numbers.

A type read wrongly ends as a wrong cast in the customer's code, so every rule
gives up where the platform's meaning isn't certain: a type the checkout
declares or an alias names has its own indexer, enumerator, ``Deconstruct`` and
operators, and an extension method may hide the platform's.
"""

from __future__ import annotations

import re

from tree_sitter import Node

from flag_cleanup import cs_platform_members, cs_receiver_types
from flag_cleanup import cs_typeless_arms as arms
from flag_cleanup.cs_typeless_arms import _LAMBDAS, _WIDER, Written, _flat, _text, _type_arguments

#: The platform's collections of one type argument, which is their element.
_SEQUENCES = frozenset({
    "List", "IList", "IReadOnlyList", "ICollection", "IReadOnlyCollection", "IEnumerable", "HashSet", "ISet",
    "IReadOnlySet", "SortedSet", "Queue", "Stack", "LinkedList", "IQueryable", "IOrderedEnumerable", "IOrderedQueryable",
})
#: Those with an ``int`` indexer and nothing else in brackets.
_INDEXED = frozenset({"List", "IList", "IReadOnlyList"})
#: Those with a ``Count`` of their own.
_COUNTED = _SEQUENCES - {"IEnumerable", "IQueryable", "IOrderedEnumerable", "IOrderedQueryable"} | {
    "Dictionary", "IDictionary", "IReadOnlyDictionary",
}
_MAPS = frozenset({"Dictionary", "IDictionary", "IReadOnlyDictionary", "SortedDictionary"})
#: The LINQ methods whose lambda of one parameter is given an element of the
#: receiver, and those whose lambda of two is given its position as well.
_OVER_ELEMENTS = frozenset({
    "Select", "SelectMany", "Where", "Any", "All", "Count", "LongCount", "Sum", "Average", "Min", "Max", "MinBy", "MaxBy",
    "First", "FirstOrDefault", "Single", "SingleOrDefault", "Last", "LastOrDefault", "OrderBy", "OrderByDescending",
    "SkipWhile", "TakeWhile", "DistinctBy", "ToDictionary", "ToLookup", "GroupBy",
})
_WITH_POSITION = frozenset({"Select", "SelectMany", "Where", "SkipWhile", "TakeWhile"})
_ARITHMETIC = frozenset({"+", "-", "*", "/", "%"})
#: What a constant ``int`` may be to convert to each of these.
_LARGEST = {"sbyte": 127, "byte": 255, "short": 32767, "ushort": 65535, "uint": 2147483647, "ulong": 2147483647}
_COMPARISONS = frozenset({"==", "!=", "<", ">", "<=", ">="})


def type_of(node: Node, path: str, types, depth: int) -> Written | None:
    """The type of ``node``, by a rule of the language or the platform."""
    kind = node.type
    if kind == "identifier":
        return _variable(node, path, types, depth)
    if kind == "ref_expression":
        return arms._type_of(node.named_children[0], path, types, depth + 1)
    if kind == "member_access_expression":
        named = node.child_by_field_name("name")
        receiver = node.child_by_field_name("expression")
        return _member(receiver, _text(named), path, types, depth) if named.type == "identifier" else None
    if kind == "conditional_access_expression":
        return _member_after_a_question(node, path, types, depth)
    if kind == "invocation_expression":
        return _unwrapped(node, path, types, depth) or cs_platform_members.called(node, path, types, depth)
    if kind == "element_access_expression":
        return _indexed(node, path, types, depth)
    if kind == "binary_expression":
        return _operated(node, path, types, depth)
    if kind == "prefix_unary_expression":
        return _signed(node, path, types, depth)
    if kind in ("is_expression", "is_pattern_expression"):
        return Written("bool", path, node)
    return None


def _platform(held: Written | None, names: frozenset[str], types) -> tuple[str, list[str]] | None:
    """The name and the type arguments of ``held`` where it is the platform's
    generic type of one of ``names``."""
    if held is None:
        return None
    match = re.fullmatch(r"(?:(?:global::)?[\w.]+\.)?(\w+)\s*<.+>\s*\??", held.text.strip(), re.S)
    if match is None or match[1] not in names or not _is_platform(match[1], held, types):
        return None
    return match[1], _type_arguments(held.text)


def _is_platform(name: str, held: Written, types) -> bool:
    return types.declared(name) == [] and name not in types.imports(held.path)[1] and not arms._type_parameter(name, held.at)


def _part(text: str, held: Written) -> Written:
    return Written(text, held.path, held.at)


# ---------------------------------------------------------------------------
# Collections


def _element(held: Written | None, types, awaited: bool = False) -> Written | None:
    """What a ``foreach`` over a value of the type ``held`` gives."""
    if held is None:
        return None
    if awaited:
        found = _platform(held, frozenset({"IAsyncEnumerable"}), types)
        return _part(found[1][0], held) if found is not None and len(found[1]) == 1 else None
    text = held.text.strip().rstrip("?").rstrip()
    if (array := _array(text)) is not None:
        return _part(array, held)
    if text == "string":
        return _part("char", held)
    found = _platform(held, _SEQUENCES, types)
    if found is not None and len(found[1]) == 1:
        return _part(found[1][0], held)
    found = _platform(held, _MAPS, types)
    if found is not None and len(found[1]) == 2 and types.declared("KeyValuePair") == []:
        return _part(f"KeyValuePair<{', '.join(found[1])}>", held)
    return None


def _array(text: str) -> str | None:
    """The element type of the array type ``text`` of one dimension. Of
    ``int[][,]`` the first brackets are the outer ones, so only plain ones."""
    match = re.fullmatch(r"(.*[^\s\]\[])\s*((?:\[\s*\]\s*)+)", text, re.S)
    if match is None:
        return None
    return match[1] + "[]" * (match[2].count("[") - 1)


def _indexed(node: Node, path: str, types, depth: int) -> Written | None:
    """The type of ``a[i]``."""
    listed = node.child_by_field_name("subscript")
    given = [a for a in listed.named_children if a.type == "argument"] if listed is not None else []
    if len(given) != 1 or len(given[0].named_children) != 1:
        return None
    held = arms._type_of(node.child_by_field_name("expression"), path, types, depth + 1)
    if held is None:
        return None
    found = _platform(held, _MAPS, types)
    if found is not None:
        return _part(found[1][1], held) if len(found[1]) == 2 else None
    if (found := _platform(held, _INDEXED, types)) is not None:
        return _part(found[1][0], held) if len(found[1]) == 1 else None
    text = held.text.strip().rstrip("?").rstrip()
    element = "char" if text == "string" else _array(text)
    if element is None or not _is_position(given[0].named_children[0], path, types, depth):
        return None  # `a[1..3]` is an array too
    return _part(element, held)


def _is_position(index: Node, path: str, types, depth: int) -> bool:
    index = arms._bare(index)
    if index.type == "prefix_unary_expression" and _text(index).startswith("^"):
        return True
    found = arms._type_of(index, path, types, depth + 1)
    return found is not None and _flat(found.text) in _WIDER


# ---------------------------------------------------------------------------
# Variables without a written type


def _variable(name: Node, path: str, types, depth: int) -> Written | None:
    if arms._names_a_member(name):
        return None
    bound = arms._sole_binding(name, _text(name))
    if bound is None:
        return _in_every_build(name, path)
    kind = bound.type
    if kind == "variable_declarator":
        named = bound.parent.child_by_field_name("type")
        if not _is_var(named):
            return Written(_text(named), path, named)
        values = [c for c in bound.named_children if c != bound.child_by_field_name("name") and c.type != "comment"]
        return arms._type_of(values[0], path, types, depth + 1) if len(values) == 1 and name.start_byte >= bound.end_byte else None
    if kind == "foreach_statement":
        if not _is_var(bound.child_by_field_name("type")):
            return None
        held = arms._type_of(bound.child_by_field_name("right"), path, types, depth + 1)
        return _element(held, types, _is_awaited(bound))
    if kind == "from_clause":
        if bound.child_by_field_name("type") is not None or len(bound.named_children) != 2:
            return None
        return _element(arms._type_of(bound.named_children[1], path, types, depth + 1), types)
    if kind == "implicit_parameter" or kind == "parameter" and bound.child_by_field_name("type") is None:
        return _lambda_parameter(bound, path, types, depth)
    return _deconstructed(bound, path, types, depth)


def _is_var(named: Node | None) -> bool:
    if named is not None and named.type == "ref_type":
        named = named.child_by_field_name("type")
    return named is not None and named.type == "implicit_type"


def _is_awaited(loop: Node) -> bool:
    return any(_text(c) == "await" for c in loop.children)


def _in_every_build(name: Node, path: str) -> Written | None:
    """The type of a variable that several parts of a ``#if`` declare alike."""
    member = arms._outermost(name)
    named = arms._named_in(member).get(_text(name), ()) if member is not None else ()
    found = [bound for n in named if (bound := arms._binds(n)) is not None and arms._in_scope(name, bound)]
    if len(found) < 2 or any(b.type != "variable_declarator" or not _in_directive(b, member) for b in found):
        return None
    written = [b.parent.child_by_field_name("type") for b in found]
    if any(_is_var(w) for w in written) or len({_flat(_text(w)) for w in written}) != 1:
        return None
    return Written(_text(written[0]), path, written[0])


def _in_directive(node: Node, member: Node) -> bool:
    while (node := node.parent) is not None and node != member:
        if node.type.startswith("preproc_"):
            return True
    return False


def _lambda_parameter(bound: Node, path: str, types, depth: int) -> Written | None:
    """The type of the lambda's parameter ``bound``: of the delegate the lambda
    is given to, or the element a LINQ call hands it."""
    function = arms._within(bound, _LAMBDAS)
    listed = [bound] if bound.type == "implicit_parameter" else [p for p in bound.parent.named_children if p.type == "parameter"]
    at = listed.index(bound)
    given = arms.given_type(arms.place_of(function), path, types)
    if given is not None:
        return _delegate_parameter(given, at, len(listed), types)
    argument = arms._wrapped(function).parent
    call = argument.parent.parent if argument is not None and argument.type == "argument" else None
    if call is None or call.type != "invocation_expression":
        return None
    receiver, named = cs_receiver_types.call_parts(call)
    method = _text(named)
    methods = types.methods(method) if method in _OVER_ELEMENTS else None
    if receiver is None or methods is None or any(arms._extends(m) for m, _ in methods):
        return None
    if len(listed) != 1 and (len(listed) != 2 or method not in _WITH_POSITION or argument != argument.parent.named_children[0]):
        return None
    if at == 1:
        return Written("int", path, bound) if _element(arms._type_of(receiver, path, types, depth + 1), types) is not None else None
    return _element(arms._type_of(receiver, path, types, depth + 1), types)


def _delegate_parameter(given: Written, at: int, count: int, types) -> Written | None:
    """The type of the parameter ``at`` of the ``count`` the delegate ``given`` has."""
    unwrapped = _platform(given, frozenset({"Expression"}), types)
    if unwrapped is not None:
        given = _part(unwrapped[1][0], given)
    found = _platform(given, frozenset({"Func", "Action", "Predicate"}), types)
    if found is not None:
        parameters = found[1][:-1] if found[0] == "Func" else found[1]
        return _part(parameters[at], given) if len(parameters) == count else None
    parts = types.meant(_flat(given.text).rstrip("?"), given.path, given.at) if re.fullmatch(r"[\w.:]+\??", _flat(given.text)) else None
    if not parts or parts[0].kind != "delegate" or arms._has_type_parameters(parts[0].node):
        return None
    parameters = arms._parameters(parts[0].node)
    named = parameters[at].child_by_field_name("type") if len(parameters) == count else None
    return Written(_text(named), parts[0].path, named) if named is not None else None


# ---------------------------------------------------------------------------
# Tuples


def _elements(value: Node | None, path: str, types, depth: int) -> list[tuple[Written | None, str]] | None:
    """The types and names of the elements of the tuple ``value``."""
    if value is None or depth > 12:
        return None
    value = arms._bare(value)
    if value.type == "tuple_expression":
        found = []
        for element in (a for a in value.named_children if a.type == "argument"):
            label, held = element.child_by_field_name("name"), arms._bare(element.named_children[-1])
            called = label or (held if held.type == "identifier" else held.child_by_field_name("name")
                               if held.type == "member_access_expression" else None)
            found.append((arms._type_of(held, path, types, depth + 1), _text(called)))
        return found
    held = arms._type_of(value, path, types, depth + 1)
    if held is not None:
        return _parts(held)
    if value.type == "identifier":
        bound = arms._sole_binding(value, _text(value))
        if bound is not None and bound.type == "variable_declarator" and _is_var(bound.parent.child_by_field_name("type")) \
                and len(bound.named_children) == 2 and arms._bare(bound.named_children[1]).type == "tuple_expression":
            return _elements(bound.named_children[1], path, types, depth + 1)
    return None


def _parts(held: Written) -> list[tuple[Written | None, str]] | None:
    """The elements of the tuple type ``held``."""
    text = held.text.strip()
    if re.fullmatch(r"\(.*\)", text, re.S) is None:
        return None
    found = []
    for part in arms._split(text[1:-1]):
        match = re.fullmatch(r"(.*?)(?:(?<=[\w>\])?])\s+@?(\w+))?", part.strip(), re.S)
        found.append((_part(match[1], held), match[2] or ""))
    return found


def _deconstructed(bound: Node, path: str, types, depth: int) -> Written | None:
    """The type of a variable that ``var (a, b) = t`` or ``(var a, var b) = t`` declares."""
    listed, value, held = bound.parent, None, None
    if listed is None:
        return None
    if listed.type == "tuple_pattern":
        names = listed.named_children
        outer = listed.parent
        if outer.type == "variable_declarator":
            value = outer.named_children[-1]
        elif outer.type == "foreach_statement" and _is_var(outer.child_by_field_name("type")):
            held = _element(arms._type_of(outer.child_by_field_name("right"), path, types, depth + 1), types, _is_awaited(outer))
    elif bound.type == "declaration_expression" and listed.type == "argument" and listed.parent.type == "tuple_expression":
        if not _is_var(named := bound.child_by_field_name("type")):
            return Written(_text(named), path, named)
        names = [a for a in listed.parent.named_children if a.type == "argument"]
        bound, outer = listed, listed.parent.parent
        if outer.type == "assignment_expression" and listed.parent == outer.child_by_field_name("left"):
            value = outer.child_by_field_name("right")
    if value is None and held is None:
        return None
    if value is not None:
        found = _elements(value, path, types, depth + 1)
        held = arms._type_of(value, path, types, depth + 1) if found is None else None
    else:
        found = _parts(held)
    if found is None and (pair := _platform(held, frozenset({"KeyValuePair"}), types)) is not None:
        found = [(_part(a, held), "") for a in pair[1]]
    if found is None or len(found) != len(names) or bound not in names:
        return None
    return found[names.index(bound)][0]


# ---------------------------------------------------------------------------
# Members of platform types


def _member(receiver: Node, name: str, path: str, types, depth: int) -> Written | None:
    elements = _elements(receiver, path, types, depth + 1)
    if elements is not None:
        return _element_named(elements, name)
    held = arms._type_of(receiver, path, types, depth + 1)
    return _member_of(held, name, types) if held is not None else cs_platform_members.static_value(receiver, name, path, types)


def _member_after_a_question(node: Node, path: str, types, depth: int) -> Written | None:
    """The type of ``Name`` in ``a?.Name``. The reader adds the ``?``."""
    binding = node.named_children[-1]
    named = binding.child_by_field_name("name") if binding.type == "member_binding_expression" else None
    held = arms._type_of(node.child_by_field_name("condition"), path, types, depth + 1)
    if held is None or named is None or named.type != "identifier":
        return None
    if types.kind(held) == "nullable" or re.search(r"\)\s*\?$", held.text):
        held = _inner(held, types)
    elements = _parts(held)
    return _member_of(held, _text(named), types) if elements is None else _element_named(elements, _text(named))


def _element_named(elements: list[tuple[Written | None, str]], name: str) -> Written | None:
    position = re.fullmatch(r"Item([1-9])", name)
    if position is not None:
        return elements[int(position[1]) - 1][0] if int(position[1]) <= len(elements) else None
    named = [t for t, called in elements if called == name]
    return named[0] if len(named) == 1 else None


def _member_of(held: Written, name: str, types) -> Written | None:
    """The type of the member ``name`` of the platform's type ``held``."""
    text = _flat(held.text)
    if name in ("Value", "HasValue") and types.kind(held) == "nullable":
        return _part("bool", held) if name == "HasValue" else _inner(held, types)
    if name == "Length" and (text.rstrip("?") == "string" or _array(text.rstrip("?")) is not None):
        return _part("int", held)
    if name == "Count" and _platform(held, _COUNTED, types) is not None:
        return _part("int", held)
    if name in ("Key", "Value") and not text.endswith("?") and (pair := _platform(held, frozenset({"KeyValuePair"}), types)) is not None:
        return _part(pair[1][name == "Value"], held)
    return cs_platform_members.value_of(held, name, types)


def _inner(held: Written, types) -> Written:
    """What the nullable value type ``held`` holds."""
    arguments = _type_arguments(held.text) if types.simple(held) == "Nullable" else []
    return _part(arguments[0], held) if arguments else arms._unlifted(held)


def _unwrapped(call: Node, path: str, types, depth: int) -> Written | None:
    """``v.GetValueOrDefault(…)`` of a nullable value."""
    function = call.child_by_field_name("function")
    if function is None or function.type != "member_access_expression" or _text(function.child_by_field_name("name")) != "GetValueOrDefault":
        return None
    held = arms._type_of(function.child_by_field_name("expression"), path, types, depth + 1)
    return _inner(held, types) if held is not None and types.kind(held) == "nullable" else None


# ---------------------------------------------------------------------------
# Operators


def _operated(node: Node, path: str, types, depth: int) -> Written | None:
    operator = _text(node.child_by_field_name("operator"))
    left, right = node.child_by_field_name("left"), node.child_by_field_name("right")
    if operator == "??":
        return _coalesced(left, right, path, types, depth)
    a, b = (arms._type_of(n, path, types, depth + 1) for n in (left, right))
    if a is None or b is None:
        return None
    one, other = _flat(a.text), _flat(b.text)
    if operator in ("&&", "||"):
        return Written("bool", path, node) if one == other == "bool" else None
    if operator == "+" and "string" in (one.rstrip("?"), other.rstrip("?")) and \
            {one.rstrip("?"), other.rstrip("?")} <= {"string", "bool", *_WIDER}:
        return Written("string", path, node)
    lifted = one.endswith("?") or other.endswith("?")
    one, other = one.rstrip("?"), other.rstrip("?")
    if one not in _WIDER or other not in _WIDER:
        return None
    if operator in _COMPARISONS:
        return Written("bool", path, node)
    result = _promoted(left, one, right, other, path, types) if operator in _ARITHMETIC else None
    return Written(result + "?" * lifted, path, node) if result is not None else None


def _promoted(left: Node, one: str, right: Node, other: str, path: str, types) -> str | None:
    """The type C# calculates two numbers of the types ``one`` and ``other`` in."""
    both = {one, other}
    for wide in ("decimal", "double", "float"):
        if wide in both:
            return wide  # C# has no sum of a `decimal` and one of the others
    if not both & {"uint", "ulong"}:
        return "long" if "long" in both else "int"
    if one == other:
        return one
    # A constant that fits converts to the other's type, a variable doesn't.
    unsigned, value, held = (one, right, other) if one in ("uint", "ulong") else (other, left, one)
    if held in ("byte", "ushort", "char") or both == {"uint", "ulong"}:
        return "ulong" if "ulong" in both else "uint"
    value = arms._bare(value)
    if held == "int" and (value.type == "integer_literal" or value.type == "object_creation_expression" and not arms._varies(value, path, types)):
        return unsigned  # `new int()` is a 0
    return "long" if arms._varies(value, path, types) else None


def _signed(node: Node, path: str, types, depth: int) -> Written | None:
    operator, value = _text(node.children[0]), node.named_children[-1]
    held = arms._type_of(value, path, types, depth + 1)
    if held is None:
        return None
    text = _flat(held.text)
    if operator == "!":
        return held if text == "bool" else None
    bare = text.rstrip("?")
    if bare not in _WIDER:
        return None
    if operator in ("++", "--"):
        return held
    if operator not in ("-", "+", "~") or operator == "-" and bare == "ulong":
        return None
    small = "long" if operator == "-" and bare == "uint" else "int" if "int" in _WIDER[bare] else bare
    return Written(small + "?" * text.endswith("?"), path, node)


def _fits(value: Node, wanted: Written) -> bool:
    """Whether ``value`` is a plain number that converts to the smaller type ``wanted``."""
    largest = _LARGEST.get(_flat(wanted.text))
    digits = _text(value).replace("_", "")
    return largest is not None and value.type == "integer_literal" and digits.isdigit() and int(digits) <= largest


def _coalesced(left: Node, right: Node, path: str, types, depth: int) -> Written | None:
    """The type of ``left ?? right``: ``left``'s without its ``?`` where
    ``right`` converts to that, else ``left``'s own."""
    held = arms._type_of(left, path, types, depth + 1)
    kind = types.kind(held) if held is not None else ""
    if kind not in ("ref", "nullable"):
        return None
    inner = _inner(held, types) if kind == "nullable" else arms._unlifted(held)
    right = arms._bare(right)
    if right.type == "throw_expression":
        return inner
    typeless = arms.typeless_kind(right)
    if typeless is not None:
        if typeless == "null":
            return held
        return inner if typeless in ("default", "new") and kind == "nullable" or typeless == "collection" and kind == "ref" else None
    other = arms._type_of(right, path, types, depth + 1)
    if other is None:
        return None
    if kind == "nullable":
        if arms._same(other, held, types):
            return held
        fits = arms._same(other, inner, types) or _fits(right, inner) or arms._widens(right, other, inner, types)
        return inner if fits else None
    if arms._same(other, inner, types) or arms._widens(right, other, inner, types):
        return held if other.text.rstrip().endswith("?") else inner
    return None


# ---------------------------------------------------------------------------
# The platform's own base types

#: Of the generic types: the ones each converts to with the same type arguments.
_BASES = {
    "List": frozenset({"IList", "IReadOnlyList", "ICollection", "IReadOnlyCollection", "IEnumerable"}),
    "Dictionary": frozenset({"IDictionary", "IReadOnlyDictionary"}),
    "ICollection": frozenset({"IEnumerable"}),
}
#: The exceptions of the platform that derive from another than ``Exception``
#: or ``SystemException`` alone.
_NARROWER = {
    "ArgumentNullException": "ArgumentException",
    "ArgumentOutOfRangeException": "ArgumentException",
    "FileNotFoundException": "IOException",
}


def has_platform_base(own: Written, wanted: Written, types) -> bool:
    """Whether the platform's or the checkout's type ``own`` derives from the
    platform's type ``wanted``, or implements it."""
    generic = _platform(own, frozenset(_BASES), types)
    if generic is not None:
        other = _platform(wanted, _BASES[generic[0]], types)
        return other is not None and len(other[1]) == len(generic[1]) and all(
            arms._same_declared(_part(a, own), _part(b, wanted), types) for a, b in zip(generic[1], other[1]))
    name, target = types.simple(own), types.simple(wanted)
    if not _is_exception(target) or "<" in own.text or not _is_platform(target, wanted, types):
        return False
    waiting, seen = [own], set()
    while waiting:
        held = waiting.pop()
        name = types.simple(held)
        if name in seen:
            continue
        seen.add(name)
        if _is_exception(name) and _is_platform(name, held, types):
            if target in ("Exception", name, _NARROWER.get(name)):
                return True
            continue
        for part in types.meant(_flat(held.text).rstrip("?"), held.path, held.at) or ():
            waiting += [Written(base, part.path, part.node) for base in arms._base_names(part.node)]
    return False


def _is_exception(name: str) -> bool:
    return name in arms._PLATFORM and name.endswith("Exception")
