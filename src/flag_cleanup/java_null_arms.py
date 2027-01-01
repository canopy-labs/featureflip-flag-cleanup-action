"""Keep the type a Java ``null`` had from the conditional around it.

``var x = <read> ? s.name() : null;`` folded to ``null`` does not compile, and
``one(<read> ? o : null)`` folded to ``one(null)`` may call the ``String``
overload where it called the ``Object`` one. Before the engine, each ``null``
arm of a conditional is written ``(__FfNullArm0__) null``; after it,
:meth:`Arms.settle` replaces every mark. One still in its conditional is
``null`` again. A freed one is ``null`` too, except where the place needs the
type (:meth:`Arms._needs_type`). There it gets the type the other arm showed,
and the flag is refused where that arm shows none.
"""

from __future__ import annotations

import contextlib
import contextvars
import re
from collections.abc import Iterator
from dataclasses import dataclass

from tree_sitter import Node

from flag_cleanup import mock_stubs, source_index, syntax

_PREFIX = "__FfNullArm"
_MARK = re.compile(r"\(__FfNullArm\d+__\) null")
#: A kept number that another number type would have widened is marked
#: ``(__FfNumArm0__) (k)``.
_NUMBER = "__FfNumArm"
#: Java's binary numeric promotion, widest first.
_WIDEST = ("double", "float", "long", "int")
_PRIMITIVES = frozenset({"byte", "short", "char", "int", "long", "float", "double"})
_RANGES = {"byte": (-128, 127), "short": (-32768, 32767), "char": (0, 65535)}
_BOXED = {
    "boolean": "Boolean", "byte": "Byte", "short": "Short", "char": "Character", "int": "Integer",
    "long": "Long", "float": "Float", "double": "Double",
}
_UNBOXED = {boxed: primitive for primitive, boxed in _BOXED.items() if primitive != "boolean"}
_NUMBERS = frozenset(_UNBOXED.values())
#: Parents that take an expression whole, so a cast there needs no parentheses.
_WHOLE = ("variable_declarator", "return_statement", "argument_list", "assignment_expression")
_CLASSES = ("class_declaration", "record_declaration", "enum_declaration", "interface_declaration")
#: JDK methods with overloads or a varargs form that a bare ``null`` chooses among.
_JDK_OVERLOADED = frozenset({
    "print", "println", "printf", "format", "append", "insert", "valueOf", "asList", "of", "hash", "addAll", "log",
})
#: JDK types a call may start at without an import.
_JAVA_LANG = frozenset({"System", "String", "Objects", "Math", "Integer", "Long", "Boolean", "Double", "Character"})
#: Library methods every overload of which returns an ``int``, or a ``long``.
_SIZED = frozenset({
    "String", "StringBuilder", "StringBuffer", "CharSequence", "Collection", "List", "ArrayList", "LinkedList",
    "Set", "HashSet", "LinkedHashSet", "TreeSet", "Map", "HashMap", "LinkedHashMap", "TreeMap", "ConcurrentHashMap",
    "Queue", "Deque", "ArrayDeque",
})
#: Library types whose ``size()`` or ``length()`` is no ``int``.
_COUNTED_IN_LONG = frozenset({
    "File", "RandomAccessFile", "FileChannel", "SeekableByteChannel", "AsynchronousFileChannel", "FileLock", "Blob",
    "Clob", "NClob", "BasicFileAttributes", "PosixFileAttributes", "DosFileAttributes", "Cache", "LoadingCache",
    "ByteSource", "CharSource", "Buffer", "S3Object",
    *(f"Vector{size}{kind}" for size in "234" for kind in "fdiL"),
})
#: The same for ``length()`` alone: ``java.util.Vector`` counts its ``size()`` in an ``int``.
_LENGTH_NOT_IN_INT = _COUNTED_IN_LONG | {"Vector"}
_INT_METHODS = frozenset({"indexOf", "lastIndexOf", "hashCode", "compareTo", "compare", "ordinal", "intValue"})
_LONG_METHODS = frozenset({"nanoTime", "currentTimeMillis", "longValue"})
#: Library methods every overload of which returns a ``String``.
_STRING_METHODS = frozenset({"toString", "strip", "trim", "substring", "toUpperCase", "toLowerCase", "repeat"})
#: Calls that may hand back a boxed number that is ``null``.
_MAY_BE_NULL = frozenset({
    "get", "getOrDefault", "poll", "peek", "pop", "remove", "first", "last", "getValue", "getKey", "orElse",
    "apply", "put", "merge", "compute", "computeIfAbsent",
})
#: Library methods that take an ``int`` wherever a number goes.
_INT_PARAMETERS = frozenset({"substring", "charAt", "StringBuilder", "subList", "codePointAt"})
#: Targets a number keeps its value in, whatever wider type it was worked out as.
_INTEGRAL = frozenset({"byte", "short", "char", "int"})
#: The same as boxes, which also hold the ``null`` an unboxing threw on.
_BOXED_INTEGRAL = frozenset({"Byte", "Short", "Character", "Integer"})
#: A call a static import may take from any class: every candidate counts.
_POOLED = "<pooled>"
#: Calls of a generic value whose result is the same whatever it holds.
_TYPELESS_USES = frozenset({"isPresent", "isEmpty"})
#: The JDK interfaces that hand a class no method but their own, each with its
#: package and its methods: one of them among a class's supertypes brings no
#: overload of a call by another name.
_PLAIN_JDK_INTERFACES = {
    "Serializable": ("java.io", ()),
    "Closeable": ("java.io", ("close",)),
    "AutoCloseable": ("java.lang", ("close",)),
    "Cloneable": ("java.lang", ()),
    "Comparable": ("java.lang", ("compareTo",)),
    "Runnable": ("java.lang", ("run",)),
    "Callable": ("java.util.concurrent", ("call",)),
    **{
        name: ("java.util.function", tuple(methods.split()))
        for name, methods in {
            "Function": "apply andThen compose", "BiFunction": "apply andThen",
            "UnaryOperator": "apply andThen compose", "BinaryOperator": "apply andThen",
            "Supplier": "get", "Consumer": "accept andThen", "BiConsumer": "accept andThen",
            "Predicate": "test and or negate", "BiPredicate": "test and or negate",
            "IntFunction": "apply", "LongFunction": "apply", "DoubleFunction": "apply",
            "ToIntFunction": "applyAsInt", "ToLongFunction": "applyAsLong", "ToDoubleFunction": "applyAsDouble",
            "IntSupplier": "getAsInt", "LongSupplier": "getAsLong", "DoubleSupplier": "getAsDouble",
            "BooleanSupplier": "getAsBoolean", "IntConsumer": "accept andThen", "LongConsumer": "accept andThen",
            "DoubleConsumer": "accept andThen", "IntPredicate": "test and or negate",
            "LongPredicate": "test and or negate", "DoublePredicate": "test and or negate",
            "IntUnaryOperator": "applyAsInt andThen compose", "LongUnaryOperator": "applyAsLong andThen compose",
            "DoubleUnaryOperator": "applyAsDouble andThen compose", "IntBinaryOperator": "applyAsInt",
            "LongBinaryOperator": "applyAsLong", "DoubleBinaryOperator": "applyAsDouble",
        }.items()
    },
}
#: What marks a supertype as one of those, as the file that names it resolves it.
_JDK = "jdk:"
#: A receiver whose methods are not the checkout's.
_FOREIGN = "<foreign>"
#: Generic ones whose result takes its type from the argument.
_INFERRING = frozenset({
    "of", "ofNullable", "just", "justOrEmpty", "completedFuture", "completedStage", "singleton", "singletonList",
    "requireNonNull", "requireNonNullElse",
})
#: Functional interfaces whose lambda gives a primitive.
_PRIMITIVE_LAMBDAS = re.compile(
    r"(?:Int|Long|Double|Boolean)Supplier|To(?:Int|Long|Double)(?:Bi)?Function|(?:Int|Long|Double)(?:Unary|Binary)Operator"
    r"|(?:Int|Long|Double|Bi)?Predicate"
)


@dataclass(frozen=True)
class _Arm:
    #: A ``null``: the type the other arm shows. A number: the type the whole
    #: conditional has. ``None`` when that is not told.
    type: str | None
    line: int


def _text(node: Node) -> str:
    return node.text.decode("utf-8", errors="replace")


def _walk(node: Node) -> Iterator[Node]:
    stack = [node]
    while stack:
        found = stack.pop()
        yield found
        stack.extend(found.named_children)


def _parts(node: Node) -> list[Node]:
    """The named children of ``node`` that are no comment."""
    return [c for c in node.named_children if "comment" not in c.type]


def _bare(node: Node) -> Node:
    while node.type == "parenthesized_expression" and len(_parts(node)) == 1:
        node = _parts(node)[0]
    return node


def _null(node: Node) -> bool:
    """Whether ``node`` is ``null``, marked or not, in parentheses or not."""
    node = _bare(node)
    if node.type == "cast_expression":
        written = node.child_by_field_name("type")
        return written is not None and _text(written).startswith(_PREFIX)
    return node.type == "null_literal"


def restored(text: str) -> str:
    """``text`` with every mark back to what it stands for."""
    if _PREFIX in text:
        text = _MARK.sub("null", text)
    while _NUMBER in text:
        data = text.encode("utf-8")
        found = _innermost(syntax._parse(text, "java"))
        if not found:
            break
        for node in reversed(found):
            data = data[: node.start_byte] + _value(node).text + data[node.end_byte :]
        text = data.decode("utf-8")
    return text


def _innermost(root: Node) -> list[Node]:
    """The number marks that hold no other one, in order."""
    marks = [n for n in _walk(root) if _number_mark(n) is not None]
    marks.sort(key=lambda n: n.start_byte)
    return [m for i, m in enumerate(marks) if i + 1 == len(marks) or marks[i + 1].start_byte >= m.end_byte]


def _value(mark: Node) -> Node:
    """What a number mark stands for."""
    value = mark.child_by_field_name("value")
    return _parts(value)[0] if value.type == "parenthesized_expression" else value


def _number_mark(node: Node) -> int | None:
    """The index of the number mark ``node`` is."""
    if node.type != "cast_expression":
        return None
    written = node.child_by_field_name("type")
    if written is None or not _text(written).startswith(_NUMBER):
        return None
    return int(_text(written)[len(_NUMBER):-2])


# -- the type an expression shows


def _declared(written: Node | None, declarator: Node) -> str | None:
    """The type a declaration writes, or ``None`` for ``var`` or none."""
    if written is None or _text(written) == "var":
        return None
    dimensions = declarator.child_by_field_name("dimensions")
    return _text(written) + (_text(dimensions) if dimensions is not None else "")


def _declarations(node: Node) -> Iterator[tuple[str, str | None]]:
    """``(name, type)`` of what ``node`` itself declares."""
    if node.type in ("local_variable_declaration", "field_declaration", "constant_declaration"):
        for declarator in node.children_by_field_name("declarator"):
            name = declarator.child_by_field_name("name")
            yield _text(name), _declared(node.child_by_field_name("type"), declarator)
    elif node.type in ("formal_parameter", "enhanced_for_statement", "resource"):
        name = node.child_by_field_name("name")
        if name is not None:
            yield _text(name), _declared(node.child_by_field_name("type"), node)
    elif node.type == "spread_parameter":
        declarator = next((c for c in _parts(node) if c.type == "variable_declarator"), None)
        written = next((c for c in _parts(node) if c.type not in ("modifiers", "variable_declarator")), None)
        if declarator is not None:
            found = None if written is None else _declared(written, declarator)
            yield _text(declarator.child_by_field_name("name")), None if found is None else found + "[]"
    elif node.type == "inferred_parameters":
        for name in node.named_children:
            yield _text(name), None


def _bound_elsewhere(name: str, at: Node) -> bool:
    """Whether a pattern or a ``catch`` in the member around ``at`` binds
    ``name``: which one is meant there is not worked out."""
    member = at
    while member.parent is not None and member.parent.type not in ("class_body", "program"):
        member = member.parent
    for node in _walk(member):
        if node.type == "instanceof_expression":
            bound = node.child_by_field_name("name")
            if bound is not None and _text(bound) == name:
                return True
        elif node.type in ("type_pattern", "record_pattern_component", "catch_formal_parameter"):
            if any(c.type == "identifier" and _text(c) == name for c in node.named_children):
                return True
    return False


@dataclass
class _Binding:
    """The declaration a name means. ``value`` is what it is set to there."""

    type: str | None = None
    final: bool = False
    value: Node | None = None


_UNKNOWN = _Binding()


def _supertype(node: Node) -> Node:
    """The name of the type ``node``, without its annotations and type
    arguments: ``Base`` of ``extends pkg.Base<Long>``."""
    while node.type in ("annotated_type", "generic_type"):
        node = node.named_children[-1 if node.type == "annotated_type" else 0]
    return node


def _supertype_name(node: Node, imports: list[str]) -> str:
    """The simple name of the supertype ``node``, marked when the file's
    ``imports`` make it a JDK interface of :data:`_PLAIN_JDK_INTERFACES`."""
    written = "".join(_text(node).split())
    name = written.rsplit(".", 1)[-1]
    known = _PLAIN_JDK_INTERFACES.get(name)
    if known is None:
        return name
    full = f"{known[0]}.{name}"
    if written != name:
        return _JDK + name if written == full else name
    single = [i for i in imports if i.rsplit(".", 1)[-1] == name]
    if single:
        return _JDK + name if single == [full] else name
    return _JDK + name if known[0] == "java.lang" or f"{known[0]}.*" in imports else name


def _inherits(holder: Node) -> bool:
    """Whether the type body of ``holder`` may be handed members by a supertype."""
    return (
        holder.type == "object_creation_expression"
        or holder.child_by_field_name("superclass") is not None
        or holder.child_by_field_name("interfaces") is not None
        or any(c.type == "extends_interfaces" for c in holder.named_children)
    )


def _binding(name: str, at: Node) -> _Binding | None:
    """The declaration ``name`` means at ``at``, the nearest one: every binder
    is walked. ``None`` when this file shows none up to a class that may inherit
    it, and an empty binding for one that is not worked out."""
    if _bound_elsewhere(name, at):
        return _UNKNOWN  # a pattern or a `catch`: where it reaches is not told
    child, above = at, at.parent
    while above is not None:
        near: list[Node] = []
        kind = above.type
        if kind in ("block", "constructor_body", "switch_block_statement_group"):
            near = [c for c in above.named_children if c.start_byte < at.start_byte]
        elif kind == "switch_block":
            # A local of an earlier `case` group is in scope in a later one.
            near = [
                c for group in above.named_children if group.type == "switch_block_statement_group"
                for c in group.named_children if c.start_byte < at.start_byte
            ]
        elif kind == "for_statement":
            near = above.children_by_field_name("init")
        elif kind == "enhanced_for_statement" and child == above.child_by_field_name("body"):
            near = [above]
        elif kind == "try_with_resources_statement":
            resources = above.child_by_field_name("resources")
            near = list(resources.named_children) if resources is not None else []
        elif kind in ("method_declaration", "constructor_declaration", "lambda_expression"):
            parameters = above.child_by_field_name("parameters")
            if parameters is not None and parameters.type == "identifier":
                if _text(parameters) == name:
                    return _UNKNOWN
            elif parameters is not None:
                near = [parameters] if parameters.type == "inferred_parameters" else list(parameters.named_children)
        elif kind == "compact_constructor_declaration":
            record = above.parent.parent
            near = list(record.child_by_field_name("parameters").named_children)
        elif kind in ("class_body", "enum_body", "enum_body_declarations", "interface_body"):
            near = [c for c in above.named_children if c.type in ("field_declaration", "constant_declaration")]
            if kind == "enum_body":
                # A constant's body sees what the enum declares after the constants.
                near += [
                    c for d in above.named_children if d.type == "enum_body_declarations"
                    for c in d.named_children if c.type == "field_declaration"
                ]
            holder = above.parent.parent if kind == "enum_body_declarations" else above.parent
            if holder.type == "record_declaration":
                near += list(holder.child_by_field_name("parameters").named_children)
            constants = above.parent if kind == "enum_body_declarations" else above
            if any(
                c.type == "enum_constant" and _text(c.child_by_field_name("name")) == name
                for c in constants.named_children
            ):
                return _UNKNOWN
        for node in reversed(near):
            for declared, written in _declarations(node):
                if declared == name:
                    return _bound(node, name, written)
        if kind in ("class_body", "enum_body", "interface_body") and above.parent is not None and _inherits(above.parent):
            return None  # an inherited field of the name would come first
        child, above = above, above.parent
    return None


def _bound(node: Node, name: str, written: str | None) -> _Binding:
    modifiers = next((c for c in node.named_children if c.type == "modifiers"), None)
    final = node.type == "constant_declaration" or modifiers is not None and "final" in _text(modifiers).split()
    value = None
    for declarator in node.children_by_field_name("declarator"):
        if _text(declarator.child_by_field_name("name")) == name:
            value = declarator.child_by_field_name("value")
    return _Binding(written, final, value)


def _variable(name: str, at: Node) -> str | None:
    """The written type of the local, parameter or field ``name`` means at ``at``."""
    found = _binding(name, at)
    return None if found is None else found.type


def _parameters(method: Node) -> tuple[tuple[str, ...], bool]:
    """The written parameter types of a method, and whether the last is varargs."""
    listed = method.child_by_field_name("parameters")
    types: list[str] = []
    varargs = False
    for parameter in _parts(listed) if listed is not None else ():
        if parameter.type == "spread_parameter":
            varargs = True
            written = next((c for c in _parts(parameter) if c.type not in ("modifiers", "variable_declarator")), None)
        elif parameter.type == "formal_parameter":
            written = parameter.child_by_field_name("type")
        else:
            continue
        types.append(_text(written) if written is not None else "?")
    return tuple(types), varargs


def _type_variables(node: Node) -> set[str]:
    listed = next((c for c in node.named_children if c.type == "type_parameters"), None)
    return set() if listed is None else {_text(n) for n in _walk(listed) if n.type == "type_identifier"}


def _returned(name: str, count: int, holder: Node, at: Node) -> str | None:
    """The one type every method ``name`` of ``holder`` that takes ``count``
    arguments returns, where the name means the same type at ``at``."""
    body = holder.child_by_field_name("body")
    if body is None or _inherits(holder):
        return None  # an inherited overload may be the one meant
    found: set[str | None] = set()
    for method in body.named_children:
        if method.type != "method_declaration" or _text(method.child_by_field_name("name")) != name:
            continue
        types, varargs = _parameters(method)
        if len(types) != count and not (varargs and count >= len(types) - 1):
            continue
        written = method.child_by_field_name("type")
        named = {_text(n) for n in _walk(written) if n.type == "type_identifier"}
        inside = {
            _text(n.child_by_field_name("name")) for n in _walk(body) if n.type in _CLASSES
        }
        around = at
        while around is not None and around.id != holder.id:
            around = around.parent
        if named & (_type_variables(holder) | _type_variables(method)) or around is None and named & inside:
            found.add(None)
        else:
            found.add(_declared(written, method))
    return found.pop() if len(found) == 1 else None


def _enclosing_class(node: Node) -> Node | None:
    while node is not None and node.type not in _CLASSES:
        if node.type == "class_body" and node.parent.type == "object_creation_expression":
            return None
        node = node.parent
    return node


def _class_of(receiver: Node | None, at: Node) -> Node | None:
    """The class of this file a call's receiver is of."""
    if receiver is None or receiver.type == "this":
        return _enclosing_class(at)
    if receiver.type != "identifier":
        return None
    binding = _binding(_text(receiver), at)
    name = _text(receiver) if binding is None else binding.type
    root = at
    while root.parent is not None:
        root = root.parent
    found = [
        n for n in _walk(root)
        if n.type in _CLASSES and _text(n.child_by_field_name("name")) == name
    ]
    return found[0] if len(found) == 1 else None


def _shown(node: Node) -> str | None:
    """The type ``node`` shows, as this file writes it."""
    node = _bare(node)
    kind, text = node.type, _text(node)
    if kind == "string_literal":
        return "String"
    if kind == "character_literal":
        return "char"
    if kind in ("true", "false"):
        return "boolean"
    if kind.endswith("_integer_literal"):
        return "long" if text[-1] in "lL" else "int"
    if kind.endswith("_floating_point_literal"):
        return "float" if text[-1] in "fF" else "double"
    if kind == "binary_expression":
        sides = [node.child_by_field_name(s) for s in ("left", "right")]
        operator = _text(node.child_by_field_name("operator"))
        if operator == "+" and any(_bare(s).type == "string_literal" for s in sides):
            return "String"
        if operator in ("+", "-", "*", "/", "%"):
            return _binary_promotion(_shown(sides[0]), _shown(sides[1]))
        if operator in ("<<", ">>", ">>>"):
            return _binary_promotion(_shown(sides[0]), "int")
        if operator in ("&", "|", "^"):
            types = [_shown(side) for side in sides]
            if all(t in ("boolean", "Boolean") for t in types):
                return "boolean"
            return _binary_promotion(*types)
        return "boolean"
    if kind == "instanceof_expression":
        return "boolean"
    if kind == "unary_expression":
        if _text(node.child_by_field_name("operator")) == "!":
            return "boolean"
        return _binary_promotion(_shown(node.child_by_field_name("operand")), "int")
    if kind == "object_creation_expression":
        written = node.child_by_field_name("type")
        return _text(written) if written is not None and "<>" not in _text(written) else None
    if kind == "cast_expression":
        written = node.children_by_field_name("type")
        if _number_mark(node) is not None:
            return _shown(node.child_by_field_name("value"))
        return _text(written[0]) if len(written) == 1 and not _text(written[0]).startswith(_PREFIX) else None
    if kind == "identifier":
        binding = _binding(text, node)
        if binding is not None:
            return binding.type
        holder = _enclosing_class(node)
        return None if holder is None else current()._field(_text(holder.child_by_field_name("name")), text)
    if kind == "field_access":
        return _shown_field(node)
    if kind == "array_access":
        found = _shown(node.child_by_field_name("array"))
        return found[:-2] if found is not None and found.endswith("[]") else None
    if kind == "ternary_expression":
        return _joined([node.child_by_field_name(f) for f in ("consequence", "alternative")])
    if kind == "switch_expression":
        return _joined(list(_arm_values(node)))
    if kind == "method_invocation":
        return _shown_call(node)
    return None


def _shown_call(node: Node) -> str | None:
    receiver = node.child_by_field_name("object")
    method = _text(node.child_by_field_name("name"))
    arguments = _parts(node.child_by_field_name("arguments"))
    written = None if receiver is None else _text(receiver)
    if written in _UNBOXED:
        if method == "valueOf":
            return written
        if method.startswith("parse"):
            return _UNBOXED[written]
    holder = _class_of(receiver, node)
    if holder is not None:
        found = _returned(method, len(arguments), holder, node)
        if found is not None:
            return found
    counts = method in ("length", "size") and receiver is not None and not arguments
    if counts:
        of = _shown(receiver)
        if of is not None and of.split("<")[0].rsplit(".", 1)[-1] in _SIZED:
            return "int"
    found = current().returned_elsewhere(node)
    if counts and found is None:
        return "int" if current().counts_in_int(method, _shown(receiver), node) else None
    if found is not None or current().declares(method):
        return found
    if method in _INT_METHODS:
        return "int"
    if method in _LONG_METHODS:
        return "long"
    if method in _STRING_METHODS or method in ("valueOf", "format", "join") and written == "String":
        return "String"
    if written == "Math" and method in ("max", "min", "abs"):
        types = [_shown(a) for a in arguments]
        if len(types) == 1:
            return _binary_promotion(types[0], "int")
        return _binary_promotion(*types) if len(types) == 2 else None
    return None


def _shown_field(node: Node) -> str | None:
    holder, name = node.child_by_field_name("object"), _text(node.child_by_field_name("field"))
    if holder.type == "this":
        around = _enclosing_class(node)
        return None if around is None else current()._field(_text(around.child_by_field_name("name")), name)
    written = _text(holder)
    if written in _UNBOXED and name in ("MAX_VALUE", "MIN_VALUE", "SIZE", "BYTES", "NaN", "POSITIVE_INFINITY"):
        return "int" if name in ("SIZE", "BYTES") else _UNBOXED[written]
    if written in ("BigDecimal", "BigInteger"):
        return written
    of = _shown(holder) if holder.type in ("identifier", "field_access", "array_access", "method_invocation") else None
    if of is not None and of.endswith("[]") and name == "length":
        return "int"
    named = written if of is None and holder.type == "identifier" else of  # a static field of the class named
    found = None if named is None else current()._field(named.split("<")[0].rsplit(".", 1)[-1], name)
    if found is None and name == "length" and current().counts_in_int(name, of, node, field=True):
        return "int"
    return found


def _joined(values: list[Node]) -> str | None:
    """The number type a conditional or ``switch`` of ``values`` has."""
    types = [_shown(v) for v in values]
    if not types or None in types:
        return None
    if len(set(types)) == 1:
        return types[0]
    found = types[0]
    for other in types[1:]:
        found = _binary_promotion(found, other)
    return found


def _constant(node: Node, depth: int = 0) -> int | None:
    """The value of an ``int`` or ``char`` literal, with a minus or not, or of a
    ``final`` primitive set to one. ``None`` for anything else: an expression
    of constants is not worked out."""
    node = _bare(node)
    sign = 1
    if node.type == "unary_expression" and _text(node.child_by_field_name("operator")) == "-":
        sign, node = -1, _bare(node.child_by_field_name("operand"))
        if not node.type.endswith(("_integer_literal", "character_literal")):
            return None
    text = _text(node).replace("_", "")
    if node.type.endswith("_integer_literal") and text[-1] not in "lL":
        value = int(text, 8) if node.type == "octal_integer_literal" else int(text, 0)
        value = sign * value
        return (value + 2**31) % 2**32 - 2**31
    if node.type == "character_literal":
        inner = node.text.decode("utf-8", "replace")[1:-1]
        return sign * ord(inner) if len(inner) == 1 else None
    if node.type == "identifier" and depth < 8:
        binding = _binding(text, node)
        if binding is not None and binding.final and binding.type in _PRIMITIVES and binding.value is not None:
            return _constant(binding.value, depth + 1)
    return None


def _surely_not_constant(node: Node, depth: int = 0) -> bool:
    """Whether Java cannot take ``node`` for a constant expression: it calls,
    creates, indexes or reads a variable that is set at run time."""
    for part in _walk(node):
        if part.type in (
            "method_invocation", "object_creation_expression", "array_access", "array_creation_expression",
            "assignment_expression", "update_expression",
        ):
            return True
        if part.type != "identifier":
            continue
        parent = part.parent
        if parent.type == "field_access" and parent.child_by_field_name("field") == part:
            continue
        binding = _binding(_text(part), part)
        if binding is None or binding is _UNKNOWN:
            continue
        if not binding.final or binding.value is None:
            return True
        if depth < 8 and _surely_not_constant(binding.value, depth + 1):
            return True
    return False


def _binary_promotion(first: str | None, second: str | None) -> str | None:
    """What arithmetic on the two types gives, ``None`` if one is no number."""
    sides = {_UNBOXED.get(t, t) for t in (first, second)}
    if not sides <= _NUMBERS:
        return None
    return next((w for w in _WIDEST if w in sides), "int")


def _may_be_null(node: Node) -> bool:
    node = _bare(node)
    return node.type == "method_invocation" and _text(node.child_by_field_name("name")) in _MAY_BE_NULL


def _conditional_number(kept: Node, other: Node) -> tuple[bool, str | None]:
    """``(may differ, type)``: whether a conditional of the two arms may have
    another type than ``kept`` alone, and which, where that is told."""
    types = [_shown(kept), _shown(other)]
    mine, theirs = (None if t is None else _UNBOXED.get(t, t) for t in types)
    if mine is None:
        if theirs not in _NUMBERS:
            return False, None
        if theirs in ("long", "float", "double"):
            return True, None
        # Beside an ``int`` the kept arm has the conditional's type already,
        # unless it can be a ``null`` that the conditional unboxed.
        return _may_be_null(kept), None
    if theirs is None:
        # Only a wider number than the kept one can change it.
        return mine in _NUMBERS and mine != "double", None
    if mine not in _NUMBERS or theirs not in _NUMBERS:
        return False, None
    if types[0] == types[1]:
        return False, types[0]
    if mine == theirs:
        found = mine
    elif {mine, theirs} == {"byte", "short"}:
        found = "short"
    else:
        found = None
        for narrow, beside, node in ((mine, theirs, other), (theirs, mine, kept)):
            if narrow not in _RANGES or beside != "int":
                continue
            value = _constant(node)
            if value is not None:
                low, high = _RANGES[narrow]
                found = narrow if low <= value <= high else "int"
            elif not _surely_not_constant(node):
                return True, None  # whether it fits is not told
            break
        if found is None:
            found = _binary_promotion(mine, theirs)
    return types[0] != found, found


def type_of(node: Node) -> str | None:
    """:func:`_shown` as a reference type."""
    found = _shown(node)
    return None if found is None else _BOXED.get(found, found)


# -- where a freed null stands


def _typed_declarator(node: Node) -> Node | None:
    """The written type of the declarator ``node`` is the whole value of."""
    parent = node.parent
    if parent is None or parent.type != "variable_declarator" or parent.child_by_field_name("value") != node:
        return None
    return parent.parent.child_by_field_name("type")


def _returns_from(node: Node) -> Node | None:
    while node is not None and node.type not in ("method_declaration", "lambda_expression"):
        node = node.parent
    return node


def _arm_values(switch: Node) -> Iterator[Node]:
    """What each arm of a ``switch`` expression can give."""
    stack = list(switch.child_by_field_name("body").named_children)
    while stack:
        node = stack.pop()
        if node.type == "switch_rule":
            body = _parts(node)[-1]
            if body.type == "expression_statement":
                yield _parts(body)[0]
            elif body.type != "throw_statement":
                stack.append(body)
        elif node.type == "yield_statement":
            yield _parts(node)[0]
        elif node.type not in ("switch_expression", "lambda_expression", "class_body"):
            stack.extend(node.named_children)


def _place(node: Node) -> Node | None:
    """The outermost expression whose value the freed null at ``node`` is, or
    ``None`` where a conditional or ``switch`` around it has another value to
    take its type from."""
    while node.parent is not None:
        parent = node.parent
        if parent.type == "parenthesized_expression" and len(_parts(parent)) == 1:
            node = parent
            continue
        if parent.type == "ternary_expression" and parent.child_by_field_name("condition") != node:
            arms = [parent.child_by_field_name(f) for f in ("consequence", "alternative")]
            if any(not _null(a) for a in arms):
                return None
            node = parent
            continue
        holder = parent.parent if parent.type in ("yield_statement", "expression_statement") else None
        if holder is not None and (parent.type == "yield_statement" or holder.type == "switch_rule"):
            while holder is not None and holder.type != "switch_expression":
                holder = holder.parent
            if holder is not None and holder.parent.type not in ("block", "switch_block_statement_group"):
                if any(not _null(v) for v in _arm_values(holder)):
                    return None
                node = holder
                continue
        break
    return node


def _read_as_an_object(node: Node) -> bool:
    """Whether any type of ``node`` does where it stands: compared with
    ``null``, printed, joined to a string or cast."""
    parent = node.parent
    if parent.type == "binary_expression":
        other = parent.child_by_field_name("left")
        if other == node:
            other = parent.child_by_field_name("right")
        operator = _text(parent.child_by_field_name("operator"))
        return operator in ("==", "!=") and _null(other) or operator == "+" and _shown(other) == "String"
    if parent.type == "argument_list":
        return _text(parent.parent.child_by_field_name("name") or parent) == "println"
    return parent.type == "cast_expression"


def _reached_by(roots, markers) -> tuple[frozenset[str], frozenset[str]]:
    """``(names the flag may reach, names the files declare)``: a variable or
    method reaches it when what it is set to, or returns, names a marker or a
    name that does."""
    sources: dict[str, set[str]] = {}
    declared: set[str] = set()
    for root in roots:
        for node in _walk(root):
            name = value = None
            if node.type == "variable_declarator":
                name, value = node.child_by_field_name("name"), node.child_by_field_name("value")
            elif node.type == "assignment_expression":
                name, value = node.child_by_field_name("left"), node.child_by_field_name("right")
                name = name.child_by_field_name("field") or name
            elif node.type == "method_declaration":
                name, value = node.child_by_field_name("name"), node.child_by_field_name("body")
            elif node.type == "formal_parameter":
                name = node.child_by_field_name("name")
            if name is None:
                continue
            declared.add(_text(name))
            if value is not None:
                sources.setdefault(_text(name), set()).update(_names(value))
    reaching = {m.split("[", 1)[0].rsplit(".", 1)[-1] for m in markers if m}
    found = True
    while found:
        found = False
        for name, named in sources.items():
            if name not in reaching and named & reaching:
                reaching.add(name)
                found = True
    return frozenset(reaching), frozenset(declared)


def _names(node: Node) -> Iterator[str]:
    """The identifiers and string contents ``node`` spells."""
    for part in _walk(node):
        if part.type == "identifier":
            yield _text(part)
        elif part.type == "string_literal":
            yield _text(part)[1:-1]


def _can_fold(condition: Node, reaching: frozenset[str], declared: frozenset[str]) -> bool:
    """Whether the flag's fold may decide ``condition``: it spells a name the
    flag reaches, or one declared in none of the run's files."""
    for part in _walk(condition):
        if part.type == "identifier":
            name = _text(part)
            called = part.parent.type == "method_invocation" and part.parent.child_by_field_name("name") == part
            if name in reaching or not called and name not in declared:
                return True
        elif part.type == "string_literal" and _text(part)[1:-1] in reaching:
            return True
    return False


def _given_to_a_call(node: Node) -> bool:
    """Whether ``node`` is what a lambda handed to a call gives: later calls of
    the chain take their type from it."""
    parent = node.parent
    if parent.type == "return_statement":
        parent = _returns_from(parent)
    if parent is None or parent.type != "lambda_expression" or parent.parent.type != "argument_list":
        return False
    return node != parent.child_by_field_name("parameters")


def _beside_a_primitive(node: Node) -> bool:
    """Whether a conditional or ``switch`` around ``node`` has a primitive as
    another value."""
    while node.parent is not None:
        parent = node.parent
        if parent.type == "ternary_expression" and parent.child_by_field_name("condition") != node:
            arms = [parent.child_by_field_name(f) for f in ("consequence", "alternative")]
            if any(not _null(a) and _primitive(_shown(a)) for a in arms):
                return True
        elif parent.type == "switch_expression":
            return any(not _null(v) and _primitive(_shown(v)) for v in _arm_values(parent))
        elif parent.type not in (
            "parenthesized_expression", "yield_statement", "expression_statement", "switch_rule",
            "switch_block", "block", "switch_block_statement_group",
        ):
            return False
        node = parent
    return False


def _static_import(at: Node, name: str) -> bool:
    """Whether the file of ``at`` imports ``name``, or everything of a class,
    statically."""
    root = at
    while root.parent is not None:
        root = root.parent
    return any(
        "static" in _text(c).split()[:2] and _text(c).rstrip("; ").endswith((".*", f".{name}"))
        for c in root.named_children if c.type == "import_declaration"
    )


def _may_fit(shown: str | None, parameter: str) -> bool:
    """``False`` where an argument of type ``shown`` cannot go to ``parameter``."""
    if shown is None:
        return True
    parameter = parameter.split("<")[0].rsplit(".", 1)[-1]
    number = _UNBOXED.get(shown, shown) in _NUMBERS
    if shown == "String":
        return not (_primitive(parameter) or parameter in _UNBOXED)
    return not (number and parameter == "String")


def _element_type(node: Node) -> str | None:
    """The written element type of the array initializer ``node``."""
    depth = 0
    while node.type == "array_initializer":
        depth, node = depth + 1, node.parent
    if node.type == "array_creation_expression":
        written = node.child_by_field_name("type")
        return None if written is None else _text(written)
    written = node.parent.child_by_field_name("type") if node.type == "variable_declarator" else None
    return None if written is None else _text(written).split("[")[0]


def _primitive(written: str | None) -> bool:
    return written in _BOXED


# -- the pass


class Arms:
    """One transform's marks."""

    def __init__(self, repo_dir: str) -> None:
        self.repo_dir = repo_dir
        #: Every class of the checkout with its supertypes, every method by name
        #: and every class's fields.
        self._index: tuple[dict[str, set[str]], dict[str, list[tuple]], dict[str, dict[str, str]]] | None = None
        self.arms: list[_Arm] = []
        #: The names each tree holds, by its text.
        self._names: dict[bytes, set[str]] = {}
        #: Each marked file's own text, and what it was marked as.
        self.files: dict[str, tuple[str, str]] = {}
        #: Why a file cannot keep what the fold left in it.
        self.refused: dict[str, str] = {}
        #: A ``var`` to write a type on, as ``(start, end, type)``.
        self._declared_as: tuple[int, int, str] | None = None

    def mark(self, paths, markers, *spans: dict[str, list]) -> None:
        """Mark the arms in ``paths`` a fold on ``markers`` (the key, the read
        names, the wrappers) could free, and move each of ``spans`` along."""
        texts: dict[str, str] = {}
        for path in dict.fromkeys(map(str, paths)):
            if not path.endswith(".java") or path in self.files:
                continue
            try:
                texts[path] = mock_stubs._read_exact(path)
            except (OSError, UnicodeDecodeError):
                continue
        trees = {path: syntax._parse(text, "java") for path, text in texts.items()}
        reaching, declared = _reached_by(trees.values(), markers)
        for path, text in texts.items():
            if "?" not in text or _PREFIX in text or _NUMBER in text:
                continue
            data = text.encode("utf-8")
            edits: list[tuple[int, int, bytes]] = []
            for node in _walk(trees[path]):
                if node.type != "ternary_expression" or not _can_fold(
                    node.child_by_field_name("condition"), reaching, declared
                ):
                    continue
                arms = [node.child_by_field_name(f) for f in ("consequence", "alternative")]
                if not any(_null(a) for a in arms):
                    for arm, other in (arms, arms[::-1]):
                        differs, found = _conditional_number(arm, other)
                        if not differs:
                            continue
                        head = f"({_NUMBER}{len(self.arms)}__) (".encode()
                        edits.append((arm.start_byte, arm.start_byte, head))
                        edits.append((arm.end_byte, arm.end_byte, b")"))
                        self.arms.append(_Arm(found if _shown(arm) is not None else None, node.start_point[0] + 1))
                    continue
                for arm, other in (arms, arms[::-1]):
                    null = _bare(arm)
                    if null.type != "null_literal":
                        continue
                    edits.append((null.start_byte, null.end_byte, f"({_PREFIX}{len(self.arms)}__) null".encode()))
                    self.arms.append(_Arm(type_of(other), node.start_point[0] + 1))
            if not edits:
                continue
            for start, end, new in sorted(edits, key=lambda e: e[:2], reverse=True):
                data = data[:start] + new + data[end:]
            marked = data.decode("utf-8")
            self.files[path] = text, marked
            mock_stubs._write_exact(path, marked)
            for held in spans:
                if path in held:
                    held[path] = [_moved(span, edits) for span in held[path]]

    def settle(self, summaries: list, rewrite) -> list:
        """The summaries with every mark replaced, on disk too, and none in
        the "before" they carry."""
        result, seen = [], set()
        for s in summaries:
            path = str(s.path)
            seen.add(path)
            if path not in self.files and not any(m in s.content + s.original_content for m in (_PREFIX, _NUMBER)):
                result.append(s)
                continue
            text, marked = self.files.get(path, (None, None))
            before = text if s.original_content == marked else restored(s.original_content)
            content = before if s.content == s.original_content else self._settled(path, s.content)
            deleted = getattr(s, "deleted", False)
            if not deleted:
                mock_stubs._write_exact(path, content)
            result.append(rewrite(s.path, before, content, deleted))
        for path, (text, _marked) in self.files.items():
            if path not in seen:
                mock_stubs._write_exact(path, text)
        syntax.respell_engine_views(restored)
        return result

    def restore(self) -> None:
        """Put every marked file back, on the way out of a run that failed."""
        for path, (text, _marked) in self.files.items():
            mock_stubs._write_exact(path, text)

    def unmarked(self, value):
        """``value`` (report rows, a message) with no mark in it."""
        if isinstance(value, str):
            return restored(value)
        if isinstance(value, dict):
            return {self.unmarked(k): self.unmarked(v) for k, v in value.items()}
        if type(value) in (list, tuple, set, frozenset):
            return type(value)(self.unmarked(v) for v in value)
        return value

    def _declared_here(self) -> tuple[dict[str, set[str]], dict[str, list[tuple]], dict[str, dict[str, str]]]:
        """``({class: supertypes}, {method: [(class, parameter types, varargs,
        whether it returns a type variable, return type)]}, {class: {field:
        type}})`` of the checkout. An anonymous class is one too."""
        if self._index is not None:
            return self._index
        supers: dict[str, set[str]] = {}
        methods: dict[str, list[tuple]] = {}
        fields: dict[str, dict[str, str]] = {}
        anonymous = 0
        for file in source_index.files(self.repo_dir, (".java",)):
            path = str(file.path)
            try:
                text = self.files[path][0] if path in self.files else mock_stubs._read_exact(path)
            except (OSError, UnicodeDecodeError):
                continue
            root = syntax._parse(text, "java")
            imports = [
                "".join(_text(c).split()).removeprefix("import").removesuffix(";")
                for c in root.named_children if c.type == "import_declaration"
            ]
            for holder in _walk(root):
                if holder.type in _CLASSES:
                    own = _text(holder.child_by_field_name("name"))
                    above = [
                        _supertype(n)
                        for c in holder.named_children
                        if c.type in ("superclass", "super_interfaces", "extends_interfaces")
                        for listed in c.named_children
                        for n in (listed.named_children if listed.type == "type_list" else [listed])
                        if not n.type.endswith("comment")
                    ]
                    body = holder.child_by_field_name("body")
                elif holder.type == "class_body" and holder.parent.type == "object_creation_expression":
                    anonymous += 1
                    own = f"<anonymous {anonymous}>"
                    created = holder.parent.child_by_field_name("type")
                    above = [_supertype(created)]
                    body = holder
                else:
                    continue
                supers.setdefault(own, set()).update(_supertype_name(n, imports) for n in above)
                declared: dict[str, str | None] = {}
                if holder.type == "record_declaration":
                    # A component is a field and the method that reads it.
                    listed = holder.child_by_field_name("parameters")
                    for part in _parts(listed) if listed is not None else ():
                        if part.type == "formal_parameter":
                            name, written = _text(part.child_by_field_name("name")), _text(part.child_by_field_name("type"))
                            declared[name] = written
                            methods.setdefault(name, []).append((own, (), False, False, written))
                members = [] if body is None else list(body.named_children)
                members += [d for m in members if m.type == "enum_body_declarations" for d in m.named_children]
                for method in members:
                    if method.type in ("field_declaration", "constant_declaration"):
                        for name, written in _declarations(method):
                            declared[name] = written
                    if method.type not in ("method_declaration", "constructor_declaration"):
                        continue
                    written = method.child_by_field_name("type")
                    variables = _type_variables(method)
                    generic = written is not None and any(
                        n.type == "type_identifier" and _text(n) in variables for n in _walk(written)
                    )
                    methods.setdefault(_text(method.child_by_field_name("name")), []).append(
                        (own, *_parameters(method), generic, None if written is None else _text(written))
                    )
                if own not in fields:
                    fields[own] = declared
                else:
                    # Which class of the name is meant is not told.
                    before = fields[own]
                    fields[own] = {n: before.get(n) if before.get(n) == declared.get(n) else None
                                   for n in {*before, *declared}}
        # A class of the checkout by such a name is the one that is followed.
        for above in supers.values():
            for one in [a for a in above if a.startswith(_JDK) and a.removeprefix(_JDK) in supers]:
                above.remove(one)
                above.add(one.removeprefix(_JDK))
        self._index = supers, methods, fields
        return self._index

    def counts_in_int(self, name: str, of: str | None, at: Node, *, field: bool = False) -> bool:
        """Whether ``x.size()``, ``x.length()`` or ``x.length``, ``x`` of the type
        ``of`` where that is told, is an ``int``: it is but for a few library
        types, and for what the checkout declares under the name."""
        _supers, methods, fields = self._declared_here()
        if field:
            declared = {of_class[name] for of_class in fields.values() if name in of_class}
        else:
            declared = {m[4] for m in methods.get(name, ()) if not m[1]}
        if declared - {"int"}:
            return False
        others = _LENGTH_NOT_IN_INT if name == "length" else _COUNTED_IN_LONG
        if of is not None:
            named = {of.split("<")[0].rsplit(".", 1)[-1]}
        else:
            root = at
            while root.parent is not None:
                root = root.parent
            key = root.text  # root-text-ok: only a dictionary key, no offsets
            if key not in self._names:
                self._names[key] = {_text(n) for n in _walk(root) if n.type in ("identifier", "type_identifier")}
            named = self._names[key]
        # A class of the checkout counts as what it extends does.
        return not any(self._lineage(one) & others for one in named)

    def declares(self, method: str) -> bool:
        """Whether a class of the checkout has a method ``method``."""
        return method in self._declared_here()[1]

    def returned_elsewhere(self, call: Node) -> str | None:
        """The type every method a ``call`` on another file's class can mean
        returns: a primitive or a ``java.lang`` name, which means the same here."""
        receiver = self._receiver(call)
        if receiver in (None, _FOREIGN, _POOLED) or not self._lineage(receiver) <= set(self._declared_here()[0]):
            return None  # an inherited overload of a library may be the one meant
        shown = [_shown(a) for a in _parts(call.child_by_field_name("arguments"))]
        candidates = self._candidates(_text(call.child_by_field_name("name")), receiver)
        if any(m[2] and len(shown) >= len(m[1]) - 1 for m in candidates):
            return None  # a varargs form takes the count too
        found = {m[4] for m in candidates if len(m[1]) == len(shown) and all(map(_may_fit, shown, m[1]))}
        only = found.pop() if len(found) == 1 else None
        return only if only in _BOXED or only in _UNBOXED or only in ("String", "Boolean") else None

    def _field(self, holder: str | None, name: str) -> str | None:
        """The written type of ``holder``'s own or inherited field ``name``."""
        if holder is None:
            return None
        fields = self._declared_here()[2]
        found = {fields[c][name] for c in self._lineage(holder) if name in fields.get(c, {})}
        return found.pop() if len(found) == 1 else None

    def _lineage(self, own: str) -> set[str]:
        """``own`` and every supertype of it the checkout leads to."""
        supers = self._declared_here()[0]
        found: set[str] = set()
        pending = [own]
        while pending:
            now = pending.pop()
            if now not in found:
                found.add(now)
                pending += supers.get(now, ())
        return found

    def _receiver(self, call: Node) -> str | None:
        """The class the method of ``call`` is looked up in, ``_FOREIGN`` for
        one the checkout does not declare, ``None`` where that is not told."""
        supers, methods, _fields = self._declared_here()
        node = call.child_by_field_name("object")
        chained = False
        while node is not None and node.type in ("method_invocation", "field_access"):
            if node.type == "field_access" and node.child_by_field_name("object").type == "this":
                break
            node, chained = node.child_by_field_name("object"), True
        if node is None or node.type == "this":
            holder = _enclosing_class(call)
            if holder is None or chained:
                return None
            own = _text(holder.child_by_field_name("name"))
            name = _text(call.child_by_field_name("name"))
            declared = any(m[0] in self._lineage(own) for m in methods.get(name, ()))
            if declared:
                return own
            return _POOLED if node is None and _static_import(call, name) else None
        if node.type == "object_creation_expression":
            written = _text(node.child_by_field_name("type"))
        elif node.type == "field_access":
            written = _variable(_text(node.child_by_field_name("field")), call)
        elif node.type == "identifier":
            written = _variable(_text(node), call)
            if written is None:
                root = call
                while root.parent is not None:
                    root = root.parent
                imported = any(
                    _text(c).rstrip(";").endswith(f".{_text(node)}")
                    for c in root.named_children if c.type == "import_declaration"
                )
                written = _text(node) if _text(node) in supers or _text(node) in _JAVA_LANG or imported else None
        else:
            return None
        if written is None or written == "var":
            return None
        written = written.split("<")[0].rsplit(".", 1)[-1]
        if written not in supers:
            # A type variable is no type the checkout lacks.
            return None if len(written) <= 2 else _FOREIGN
        return None if chained else written

    def _candidates(self, name: str, receiver: str | None) -> list[tuple]:
        found = self._declared_here()[1].get(name, [])
        if receiver in (None, _POOLED):
            return found
        lineage = set() if receiver == _FOREIGN else self._lineage(receiver)
        return [m for m in found if m[0] in lineage]

    def _overloaded(self, candidates, receiver: str | None, count: int, index: int, listed=()) -> bool:
        """Whether a ``null`` at ``index`` could mean another of ``candidates``
        that ``count`` arguments fit, or none of them: a varargs form, two
        types there, or a primitive. ``listed`` are the arguments: a method
        another one of them cannot go to does not count."""
        shown = [None if i == index or _null(a) else _shown(a) for i, a in enumerate(listed)]
        candidates = [
            m for m in candidates
            if m[2] or len(m[1]) != len(shown) or all(map(_may_fit, shown, m[1]))
        ]
        if receiver == _POOLED:
            groups = [candidates]
        else:
            holders = {receiver} if receiver not in (None, _FOREIGN) else {m[0] for m in candidates}
            groups = [[m for m in candidates if m[0] in self._lineage(own)] for own in holders]
        for group in groups:
            types: set[str] = set()
            for _holder, parameters, varargs, _generic, _returns in group:
                if varargs and count >= len(parameters) - 1 and index >= len(parameters) - 1:
                    return True
                if len(parameters) == count:
                    types.add(parameters[index].split("<")[0].rsplit(".", 1)[-1])
            if len(types) > 1 or any(map(_primitive, types)):
                return True
        return False

    def _argument_decides(self, node: Node) -> bool:
        """Whether what a call means, or gives, depends on the type of its
        argument ``node``."""
        arguments = node.parent
        call = arguments.parent
        listed = _parts(arguments)
        index, count = listed.index(node), len(listed)
        if call.type == "method_invocation":
            name = _text(call.child_by_field_name("name"))
            receiver = self._receiver(call)
        elif call.type == "object_creation_expression":
            name = receiver = _text(call.child_by_field_name("type")).split("<")[0].rsplit(".", 1)[-1]
        elif call.type == "enum_constant":
            holder = _enclosing_class(call)
            name = receiver = "" if holder is None else _text(holder.child_by_field_name("name"))
        elif call.type == "explicit_constructor_invocation":
            holder = _enclosing_class(call)
            if holder is None:
                return True
            written = holder.child_by_field_name("superclass") if _text(call).startswith("super") else None
            name = (
                _text(holder.child_by_field_name("name")) if written is None
                else _text(_parts(written)[0]).split("<")[0].rsplit(".", 1)[-1]
            )
            receiver = name
        else:
            return True
        candidates = self._candidates(name, receiver)
        if call.type == "method_invocation":
            once = receiver not in (None, _FOREIGN, _POOLED) and len(candidates) == 1 and not candidates[0][2]
            # A format argument is `null` either way; only the format itself chooses.
            formatted = name in ("format", "printf") and index > 0
            if name in _JDK_OVERLOADED and not once and not formatted:
                return True
            if name in _INFERRING or any(m[3] for m in candidates):
                others = [a for i, a in enumerate(listed) if i != index and not _null(a)]
                if not (name.startswith("requireNonNull") and any(_shown(a) for a in others)):
                    if self._result_needs_type(call):
                        return True
        elif call.type == "object_creation_expression":
            written = call.child_by_field_name("type")
            if "<>" in _text(written) and self._result_needs_type(call):
                return True
            # A JDK throwable takes a message or a cause.
            if name not in self._declared_here()[0] and count == 1 and name.endswith(("Exception", "Error", "Throwable")):
                return True
        return self._overloaded(candidates, receiver, count, index, listed)

    def _result_needs_type(self, call: Node) -> bool:
        """Whether what a generic ``call`` gives is used for its type."""
        outer, kind = call.parent, call.parent.type
        if kind in ("method_invocation", "field_access") and outer.child_by_field_name("object") == call:
            used = outer.child_by_field_name("name") or outer.child_by_field_name("field")
            arguments = outer.child_by_field_name("arguments")
            if _text(used) == "orElse" and arguments is not None and all(map(_null, _parts(arguments))):
                # A receiver has no target type, so `null` compiles only where
                # what the chain gives is read as any object.
                return not _read_as_an_object(outer)
            return _text(used) not in _TYPELESS_USES
        declared = _typed_declarator(call)
        if declared is not None:
            return _text(declared) == "var"
        if kind == "argument_list":
            return self._argument_decides(call)
        if kind == "enhanced_for_statement":
            return outer.child_by_field_name("value") == call
        if kind == "binary_expression":
            return _text(outer.child_by_field_name("operator")) not in ("==", "!=")
        return False

    def _needs_type(self, node: Node) -> bool:
        """Whether a bare ``null`` at ``node`` fails to compile, or could mean
        something else than the typed value did."""
        parent = node.parent
        if parent is None:
            return False
        kind = parent.type
        written = _typed_declarator(node)
        if written is not None:
            return _text(written) == "var" or _primitive(_text(written))
        if kind == "resource":
            declared = parent.child_by_field_name("type")
            return declared is not None and _text(declared) == "var"
        if kind == "cast_expression":
            return any(_primitive(_text(t)) for t in parent.children_by_field_name("type"))
        if kind in ("return_statement", "lambda_expression"):
            function = parent if kind == "lambda_expression" else _returns_from(parent)
            if function is None:
                return False
            if function.type == "method_declaration":
                return _primitive(_text(function.child_by_field_name("type")))
            target = _typed_declarator(function)
            if target is None:
                return False
            interface = _text(target).split("<")[0].rsplit(".", 1)[-1]
            return _PRIMITIVE_LAMBDAS.fullmatch(interface) is not None or any(
                m[0] == interface and _primitive(m[4]) for found in self._declared_here()[1].values() for m in found
            )
        if kind == "array_initializer":
            return _primitive(_element_type(parent))
        if kind == "assignment_expression" and parent.child_by_field_name("right") == node:
            left = parent.child_by_field_name("left")
            if _text(parent.child_by_field_name("operator")) != "=":
                return _shown(left) != "String"
            if left.type == "array_access":
                holder = _shown(left.child_by_field_name("array"))
                return holder is not None and _primitive(holder.removesuffix("[]"))
            found = _shown(left) if left.type in ("identifier", "field_access") else None
            if left.type == "field_access" and found is None:
                holder = _shown(left.child_by_field_name("object"))
                found = self._field(holder, _text(left.child_by_field_name("field")))
            return _primitive(found)
        if kind in ("field_access", "method_invocation") and parent.child_by_field_name("object") == node:
            return True
        if kind == "array_access" and parent.child_by_field_name("array") == node:
            return True
        if kind == "enhanced_for_statement":
            return parent.child_by_field_name("value") == node
        if kind in ("method_reference", "unary_expression", "synchronized_statement"):
            return True
        if node.type == "parenthesized_expression" and kind in (
            "switch_expression", "if_statement", "while_statement", "do_statement", "synchronized_statement"
        ):
            return True
        if kind in ("for_statement", "ternary_expression"):
            return parent.child_by_field_name("condition") == node
        if kind == "binary_expression":
            operator = _text(parent.child_by_field_name("operator"))
            other = parent.child_by_field_name("left")
            if other == node:
                other = parent.child_by_field_name("right")
            if operator in ("==", "!="):
                counted = _bare(other)
                if counted.type == "method_invocation" and _text(counted.child_by_field_name("name")) in ("length", "size"):
                    return True
                return _primitive(_shown(other))
            return not (operator == "+" and _shown(other) == "String")
        if kind == "argument_list":
            return self._argument_decides(node)
        return False

    def _number(self, path: str, node: Node) -> str:
        """What the number mark ``node`` becomes."""
        arm = self.arms[_number_mark(node)]
        inner = _value(node)
        place = _place(node)
        if place is None:
            return _text(inner)
        if arm.type is None:
            if not self._shows_a_width(place, inner):
                return _text(inner)
            self.refused[path] = (
                f"the conditional on line {arm.line} may have a wider number type than the branch that is kept, "
                "and which one is not told; write it on the branch, such as `(double) x`"
            )
            return _text(inner)
        if not self._needs_number(place):
            return _text(inner)
        declared = _typed_declarator(place)
        if declared is not None and _text(declared) == "var" and place.start_byte == _outer(node).start_byte:
            self._declared_as = declared.start_byte, declared.end_byte, arm.type
            return _text(inner)
        simple = ("identifier", "method_invocation", "field_access", "array_access", "parenthesized_expression")
        literal = inner.type.endswith("_literal")
        written = _text(inner) if inner.type in simple or literal else f"({_text(inner)})"
        cast = f"({arm.type}) {written}"
        around = node.parent
        return f"({cast})" if around.type in ("method_invocation", "field_access", "array_access") else cast

    def _shows_a_width(self, node: Node, kept: Node) -> bool:
        """Whether ``kept`` alone at ``node`` may be told from what a wider, or
        an unboxing, conditional gave there."""
        constant = _constant(kept) is not None
        arithmetic = False
        while True:
            parent = node.parent
            if parent.type == "parenthesized_expression" and parent.parent.type not in (
                "switch_expression", "synchronized_statement"
            ):
                node = parent
            elif parent.type == "unary_expression":
                node = parent
            elif parent.type == "ternary_expression" and parent.child_by_field_name("condition") != node:
                node = parent
            elif parent.type == "binary_expression":
                operator = _text(parent.child_by_field_name("operator"))
                other = parent.child_by_field_name("left")
                if other == node:
                    other = parent.child_by_field_name("right")
                if operator in ("==", "!=", "<", ">", "<=", ">="):
                    return arithmetic or not constant  # the same number compares the same
                if operator not in ("+", "-", "*", "/", "%") or operator == "+" and _shown(other) == "String":
                    return True
                node, arithmetic = parent, True
            else:
                break
        parent = node.parent
        target = None
        written = _typed_declarator(node)
        if written is not None:
            target = _text(written)
        elif parent.type in ("return_statement", "lambda_expression"):
            function = parent if parent.type == "lambda_expression" else _returns_from(parent)
            if function is not None and function.type == "method_declaration":
                target = _text(function.child_by_field_name("type"))
            elif function is not None:
                declared = _typed_declarator(function)
                interface = None if declared is None else _text(declared)
                if interface is not None and re.fullmatch(r"(?:[\w.]*\.)?(?:Int(?:Supplier|UnaryOperator|BinaryOperator)|ToInt\w*(?:<.*>)?|Supplier<Integer>)",
                    interface,):
                    target = "int"
        elif parent.type == "assignment_expression" and parent.child_by_field_name("right") == node:
            if _text(parent.child_by_field_name("operator")) != "=":
                return True
            left = parent.child_by_field_name("left")
            target = _shown(left)
        elif parent.type == "array_initializer":
            target = _element_type(parent)
        elif parent.type == "argument_list":
            # A literal under an operator is worked out before it is widened.
            wanted = _INTEGRAL | {"long", "double"} if constant and not arithmetic else _INTEGRAL
            return not self._takes_an_int(node, wanted)
        elif parent.type == "array_access" or parent.type == "dimensions_expr":
            return False  # an index is an `int`
        if target is None or target == "var":
            return True
        # A number of the kept literal's value is the same in any primitive, and
        # an `int` target says the other arm was no wider.
        if target in _INTEGRAL or target in _BOXED_INTEGRAL and not _may_be_null(kept):
            return False
        if target == "long" and not arithmetic:
            return False  # a wider arm than a `long` would not have compiled
        return not (constant and target in _NUMBERS and not arithmetic)

    def _takes_an_int(self, node: Node, wanted: frozenset[str]) -> bool:
        """Whether a number at ``node``, an argument, can only be an ``int``, or
        goes to the one parameter a ``wanted`` primitive."""
        call = node.parent.parent
        named = call.child_by_field_name("name") or call.child_by_field_name("type")
        if named is not None and _text(named) in _INT_PARAMETERS and not self.declares(_text(named)):
            return True
        return self._widened_by_parameter(node, wanted)

    def _needs_number(self, node: Node) -> bool:
        """Whether a narrower number at ``node`` could give another result."""
        parent = node.parent
        written = _typed_declarator(node)
        if written is not None:
            return _text(written) not in _NUMBERS
        if parent.type in ("return_statement", "lambda_expression"):
            function = parent if parent.type == "lambda_expression" else _returns_from(parent)
            return not (
                function is not None and function.type == "method_declaration"
                and _text(function.child_by_field_name("type")) in _NUMBERS
            )
        if parent.type == "array_initializer":
            return _element_type(parent) not in _NUMBERS
        if parent.type == "assignment_expression" and parent.child_by_field_name("right") == node:
            left = parent.child_by_field_name("left")
            if _text(parent.child_by_field_name("operator")) != "=":
                return True
            return _shown(left) not in _NUMBERS
        if parent.type == "argument_list":
            return not self._widened_by_parameter(node, _NUMBERS)
        return True

    def _widened_by_parameter(self, node: Node, wanted: frozenset[str]) -> bool:
        """Whether the one method a call can mean takes a ``wanted`` primitive
        at ``node``, which widens the value as the conditional did."""
        arguments = node.parent
        call = arguments.parent
        listed = _parts(arguments)
        if call.type != "method_invocation":
            return False
        receiver = self._receiver(call)
        if receiver in (None, _FOREIGN):
            return False
        if receiver != _POOLED and self._may_inherit_an_overload(receiver, _text(call.child_by_field_name("name"))):
            return False  # an inherited overload of a library may be the one meant
        candidates = self._candidates(_text(call.child_by_field_name("name")), receiver)
        types = {m[1][listed.index(node)] for m in candidates if len(m[1]) == len(listed) and not m[2]}
        return len(types) == 1 and not any(m[2] for m in candidates) and types <= wanted

    def _may_inherit_an_overload(self, receiver: str, name: str) -> bool:
        """Whether a supertype of ``receiver`` outside the checkout may declare
        a method ``name``."""
        declared = self._declared_here()[0]
        return any(
            not one.startswith(_JDK) or name in _PLAIN_JDK_INTERFACES[one.removeprefix(_JDK)][1]
            for one in self._lineage(receiver) - set(declared)
        )

    def _settled(self, path: str, text: str) -> str:
        """``text`` with every mark replaced, each judged where it now stands."""
        data = text.encode("utf-8")
        marks: list[tuple[Node, _Arm]] = []
        for node in _walk(syntax._parse(text, "java")):
            if node.type == "cast_expression":
                written = node.child_by_field_name("type")
                if written is not None and _text(written).startswith(_PREFIX):
                    marks.append((node, self.arms[int(_text(written)[len(_PREFIX):-2])]))
        while _NUMBER in text:
            data = text.encode("utf-8")
            edits: list[tuple[int, int, str]] = []
            for node in _innermost(syntax._parse(text, "java")):
                edits.append((node.start_byte, node.end_byte, self._number(path, node)))
                if self._declared_as is not None:
                    edits.append(self._declared_as)
                    self._declared_as = None
            if not edits:
                break
            for start, end, new in sorted(edits, reverse=True):
                data = data[:start] + new.encode() + data[end:]
            text = data.decode("utf-8")
        data = text.encode("utf-8")
        if _PREFIX not in text:
            return text
        #: One place may hold two marks; the one whose arm shows a type speaks for both.
        marks.sort(key=lambda m: (m[1].type is None, m[0].start_byte))
        edits: dict[tuple[int, int], str] = {(n.start_byte, n.end_byte): "null" for n, _ in marks}
        judged: set[int] = set()
        for node, arm in marks:
            place = _place(node)
            if place is None:
                # Beside a primitive the typed value was unboxed: a bare
                # `null` there would make the whole conditional a reference.
                place = _outer(node) if _beside_a_primitive(node) else None
                if place is None or place.id in judged:
                    continue
            elif place.id in judged or not (self._needs_type(place) or arm.type is not None and _given_to_a_call(place)):
                continue
            judged.add(place.id)
            if arm.type is None:
                self.refused[path] = (
                    f"the `null` of the conditional on line {arm.line} would be left where its type is needed, "
                    "and the deleted branch shows none; write the type on it, such as `(String) null`"
                )
                continue
            declared = _typed_declarator(place)
            if declared is not None and _text(declared) == "var" and place.start_byte == _outer(node).start_byte:
                edits[declared.start_byte, declared.end_byte] = arm.type
            else:
                edits[node.start_byte, node.end_byte] = f"({arm.type}) null"
        for (start, end), new in sorted(edits.items(), reverse=True):
            data = data[:start] + new.encode() + data[end:]
        return data.decode("utf-8")


def _outer(node: Node) -> Node:
    while node.parent is not None and node.parent.type == "parenthesized_expression":
        node = node.parent
    return node


def _moved(span, edits: list[tuple[int, int, bytes]]):
    def at(offset: int) -> int:
        return offset + sum(len(new) - (end - start) for start, end, new in edits if end <= offset)

    if hasattr(span, "_replace"):
        return span._replace(start=at(span.start), end=at(span.end))
    return (at(span[0]), at(span[1]), *span[2:])


_RUN: contextvars.ContextVar[Arms] = contextvars.ContextVar("java_null_arms")


@contextlib.contextmanager
def scope(repo_dir: str) -> Iterator[Arms]:
    """One transform's marks. Whatever ends it early puts the marked files
    back first, and no error leaves it quoting a mark."""
    arms = Arms(repo_dir)
    token = _RUN.set(arms)
    try:
        yield arms
    except BaseException as error:
        arms.restore()
        error.args = arms.unmarked(error.args)
        if hasattr(error, "reasons"):
            error.reasons = arms.unmarked(error.reasons)
        raise
    finally:
        _RUN.reset(token)


def current() -> Arms:
    return _RUN.get()
