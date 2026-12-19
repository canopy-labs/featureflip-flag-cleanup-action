"""A Swift ternary on the flag folds only when the fold keeps the program's types.

Swift joins a ternary's type from both arms, and a "context-typed" arm takes
its type from that join: a number, string or boolean literal, an implicit
``.member``, ``nil``, a tuple, an array or dictionary literal, a closure, a
magic literal like ``#line``, alone, in parentheses or in a ternary of them.
Kept alone, it loses that type. ``let a = <read> ? 1 : 2.5`` is the Double
``1.0``, and ``let a = 1`` the Int ``1``: it compiles, and prints ``1``.
``(<read> ? nil : s)?.count`` becomes ``(nil)?.count``, which does not compile.

This check does not ask the engine anything. For each changed Swift file it
takes every ternary of the file as it was whose condition reads the flag, works
out which arm the run kept, and refuses the flag unless that fold keeps the
type. A fold keeps the type when:

- the kept arm is not context-typed (a name, a member chain or call rooted at
  one, an operator expression with such an operand, a comparison) and the
  dropped arm holds no ``nil`` (``<read> ? x : nil`` is an ``Int?``, ``x`` an
  ``Int``);
- or the two arms are literals of one kind: integer, float, string, boolean,
  implicit member, bare, signed, in parentheses, or a ternary of two of one
  kind;
- or the ternary, through parentheses, is directly in a typed position: the
  value of a binding with a concrete annotation (not ``Any``, ``AnyObject``,
  ``AnyHashable``, ``any …``, ``some …``, nor a bare ``Optional``, with the
  file's own ``typealias`` declarations resolved), the right of ``x = …``, or
  what a ``func`` or computed property with a concrete declared type returns.
  A closure, an argument (a generic parameter rejects ``nil``), a collection
  element, ``_ =`` and an ``if``/``switch`` expression branch are not typed
  positions. A kept ``nil`` is typed only by a binding or return whose type is
  one visible optional (``X?``, ``Optional<X>``) of a standard type, an array
  or dictionary type, or a type the file itself declares: ``x = …`` may remove
  an entry (``d[k] = nil``), ``String??`` takes it as the outer optional, and a
  name from another file may be an alias of ``Any``;
- or a kept ``nil`` is an operand of ``==`` or ``!=``, or of ``??`` beside an
  operand that is not context-typed;
- or the ternary is an untyped ``let``/``var``'s whole value, the kept arm a
  literal and the dropped arm a name (or ``self.name``) whose one possible
  binding in this file declares the literal's default type (``String``,
  ``Int``, ``Double``, ``Bool``): the join is that type, and the literal alone
  takes it too (as an argument it may pick another overload). A kept name declared ``X?`` folds beside a
  dropped ``nil`` the same way, and a non-empty array or dictionary literal
  beside an empty one, which has no type of its own (``_declaration_of``).

A ternary the grammar reads as a trailing closure's callee
(``<read off> ? 2.5 : make { 1 }``, which Swift reads as
``… : (make { 1 })``) keeps a call, and a generic call takes its type from the
join, so it folds only in a typed position.

Everything is decided by node kinds and fields; a kind this does not know is
context-typed, so it refuses. Over-refusing is the safe direction: a fold that
changes a type is a build error or, worse, a program that prints something
else, and an unneeded refusal is a note to the reviewer.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable

import contextvars
import re

from tree_sitter import Node

from flag_cleanup import syntax, wrapper_swift

REASON = (
    "a Swift ternary on the flag would fold to an arm whose type came from the "
    "other arm: {arm} (a literal, tuple, closure or `nil` kept where its context "
    "does not fix its type changes the program)"
)

_LITERALS = frozenset(
    {
        "integer_literal",
        "hex_literal",
        "oct_literal",
        "bin_literal",
        "real_literal",
        "line_string_literal",
        "multi_line_string_literal",
        "raw_string_literal",
        "boolean_literal",
        "nil_literal",
        "special_literal",
        "regex_literal",
        "array_literal",
        "dictionary_literal",
    }
)

_NOT_CONCRETE_WORDS = frozenset({"Any", "AnyObject", "AnyHashable", "any", "some"})
_BARE_GENERICS = frozenset(
    {
        "Optional",
        "Array",
        "Dictionary",
        "Set",
        "Result",
        "Range",
        "ClosedRange",
        "ContiguousArray",
        "ArraySlice",
        "Slice",
    }
)

_OPEN_DECLARATIONS = frozenset(
    {
        "lambda_literal",
        "init_declaration",
        "deinit_declaration",
        "subscript_declaration",
        "computed_setter",
        "computed_modify",
        "willset_didset_block",
        "willset_clause",
        "didset_clause",
        "protocol_function_declaration",
        "source_file",
    }
)


def _text(node: Node) -> str:
    return node.text.decode("utf-8", "replace") if node.text is not None else ""


def _is_paren(node: Node) -> bool:
    return (
        node.type == "tuple_expression"
        and node.named_child_count == 1
        and node.child_by_field_name("name") is None
    )


def _unparen(node: Node) -> Node:
    while _is_paren(node):
        node = node.named_children[0]
    return node


def _is_nil(node: Node) -> bool:
    return _unparen(node).type == "nil_literal"


def _holds_nil(node: Node) -> bool:
    node = _unparen(node)
    if node.type == "nil_literal":
        return True
    if node.type == "ternary_expression":
        return any(
            arm is not None and _holds_nil(arm)
            for arm in (node.child_by_field_name("if_true"), node.child_by_field_name("if_false"))
        )
    return False


def _context_typed(node: Node | None) -> bool:
    """Whether ``node``'s type can come from its context rather than itself."""
    if node is None:
        return True
    node = _unparen(node)
    kind = node.type
    if kind in _LITERALS:
        return True
    if kind in ("simple_identifier", "self_expression", "super_expression"):
        return _text(node) in ("nil", "true", "false")
    if kind in ("tuple_expression", "lambda_literal", "key_path_expression", "key_path_string_expression"):
        return True
    if kind == "prefix_expression":
        operation = node.child_by_field_name("operation")
        op = _text(operation) if operation is not None else None
        if op == "!":
            return False
        if op in ("-", "+", "~"):
            return _context_typed(node.child_by_field_name("target"))
        return True
    if kind in ("navigation_expression", "postfix_expression"):
        return _context_typed(node.child_by_field_name("target"))
    if kind == "call_expression":
        callee = node.children[0] if node.children else None
        if callee is not None and callee.is_named and callee.type != "call_suffix":
            return _context_typed(callee)
        return True
    if kind == "constructor_expression":
        return False
    if kind in (
        "comparison_expression",
        "equality_expression",
        "conjunction_expression",
        "disjunction_expression",
        "check_expression",
        "as_expression",
    ):
        return False
    if kind in ("try_expression", "await_expression"):
        return _context_typed(node.child_by_field_name("expr"))
    if kind in ("additive_expression", "multiplicative_expression", "bitwise_operation", "infix_expression"):
        return _all_context_typed(node, ("lhs", "rhs"))
    if kind == "range_expression":
        return _all_context_typed(node, ("start", "end"))
    if kind == "nil_coalescing_expression":
        return _all_context_typed(node, ("value", "if_nil"))
    if kind == "ternary_expression":
        return any(
            _context_typed(node.child_by_field_name(field)) for field in ("if_true", "if_false")
        )
    return True


def _all_context_typed(node: Node, fields: tuple[str, ...]) -> bool:
    return all(_context_typed(node.child_by_field_name(field)) for field in fields)


def _literal_kind(node: Node | None) -> str | None:
    """The literal kind ``node`` is, through parentheses and a sign; a ternary
    of two of one kind is that kind. A tuple, closure, array or dictionary has none."""
    if node is None:
        return None
    node = _unparen(node)
    kind = node.type
    if kind in ("integer_literal", "hex_literal", "oct_literal", "bin_literal"):
        return "integer"
    if kind == "real_literal":
        return "float"
    if kind in ("line_string_literal", "multi_line_string_literal", "raw_string_literal"):
        return "text"
    if kind == "boolean_literal":
        return "boolean"
    if kind == "prefix_expression":
        operation = node.child_by_field_name("operation")
        target = node.child_by_field_name("target")
        if operation is None or target is None:
            return None
        op = _text(operation)
        if op in ("-", "+"):
            inner = _literal_kind(target)
            return inner if inner in ("integer", "float") else None
        if op == "." and target.type == "simple_identifier":
            return "member"
        return None
    if kind == "ternary_expression":
        a = _literal_kind(node.child_by_field_name("if_true"))
        b = _literal_kind(node.child_by_field_name("if_false"))
        return a if a is not None and a == b else None
    return None


def _outermost_paren(node: Node) -> Node:
    """The ternary, or the outermost parentheses around it; a ternary the grammar
    reads as a trailing closure's callee stands for that call."""
    while node.parent is not None:
        parent = node.parent
        callee = (
            parent.type == "call_expression"
            and node.type == "ternary_expression"
            and parent.children
            and parent.children[0].id == node.id
        )
        if not _is_paren(parent) and not callee:
            break
        node = parent
    return node


class _FileTypes:
    """The ``typealias`` declarations (``{name: type}``) and the ``struct``,
    ``class``, ``enum`` and ``actor`` names of one file."""

    def __init__(self, root: Node) -> None:
        self.aliases: dict[str, str] = {}
        self.declared: set[str] = set()
        #: The file names `ExpressibleByNilLiteral`: `nil` may then build a value.
        self.nil_literal = b"ExpressibleByNilLiteral" in (root.text or b"")  # root-text-ok: substring test, no offsets
        for current in _walk(root):
            if current.type == "typealias_declaration":
                name = next((c for c in current.children if c.type == "type_identifier"), None)
                equals = next((c for c in current.children if c.type == "="), None)
                if name is not None and equals is not None:
                    value = current.text[equals.end_byte - current.start_byte :].decode("utf-8", "replace")
                    self.aliases.setdefault(_text(name), value.strip())
            elif current.type == "class_declaration":
                kind = current.child_by_field_name("declaration_kind")
                name = current.child_by_field_name("name")
                if (
                    kind is not None
                    and name is not None
                    and _text(kind) in ("struct", "class", "enum", "actor")
                    and name.type == "type_identifier"
                    # A generic type named bare (`Box?` for `Box<T>`) has no fixed type.
                    and not any(c.type == "type_parameters" for c in current.children)
                ):
                    self.declared.add(_text(name))
        self._root = root
        self._bindings: dict[str, list[tuple[Node, Node | None]]] | None = None

    def bindings(self, name: str) -> list[tuple[Node, Node | None]]:
        """Every place this file binds ``name``, with the binding's scope
        (:func:`_scope`): one walk of the file, the first time a name is asked about."""
        if self._bindings is None:
            index: dict[str, list[tuple[Node, Node | None]]] = {}
            for node in _walk(self._root):
                if node.type == "simple_identifier" and _is_binding(node):
                    index.setdefault(_text(node), []).append((node, _scope(node)))
            self._bindings = index
        return self._bindings.get(name, [])


#: The file :func:`unsafe_folds` is judging, and its `_FileTypes` once read: read
#: once per file, and only when an annotation is checked.
_FILE: contextvars.ContextVar[list | None] = contextvars.ContextVar("_swift_ternary_file", default=None)


def _file_types(root: Node) -> _FileTypes:
    current = _FILE.get()
    if current is None:
        return _FileTypes(root)
    if current[0] is None:
        current[0] = _FileTypes(root)
    return current[0]


def _resolve(ty: str, aliases: dict[str, str]) -> str:
    """``ty`` with each word naming a same-file alias replaced by its type, in
    parentheses, a few levels deep."""
    ty = ty.strip()
    for _ in range(4):
        out, word, changed = [], [], False

        def flush() -> None:
            nonlocal changed
            name = "".join(word)
            if name in aliases:
                out.append("(" + aliases[name] + ")")
                changed = True
            else:
                out.append(name)
            word.clear()

        for ch in ty:
            if ch.isalnum() or ch == "_":
                word.append(ch)
            else:
                flush()
                out.append(ch)
        flush()
        ty = "".join(out)
        if not changed:
            break
    return ty


class _Types:
    """The file (its aliases and declarations, read only when an annotation is
    checked), and whether the kept arm holds a ``nil``."""

    def __init__(self, ternary: Node, kept: Node) -> None:
        root = ternary
        while root.parent is not None:
            root = root.parent
        self.root = root
        self.kept_nil = _holds_nil(kept)

    def file(self) -> _FileTypes:
        return _file_types(self.root)


_STANDARD_TYPES = frozenset(
    {
        "String", "Substring", "Character", "Bool", "Int", "Int8", "Int16", "Int32",
        "Int64", "UInt", "UInt8", "UInt16", "UInt32", "UInt64", "Float", "Float16",
        "Float32", "Float64", "Float80", "Double", "CGFloat", "Date", "URL", "Data",
        "UUID",
    }
)


def _nil_fits(ty: str, types: _Types) -> bool:
    """One visible optional level (``X?``, ``X!``, ``Optional<X>``,
    ``Swift.Optional<X>``) over an ``X`` known not to be optional or open: a
    standard type, an array or dictionary type, or a ``struct``, ``class``,
    ``enum`` or ``actor`` this file declares and does not also alias. A type from
    another file may be an alias of ``Any`` or of an optional, so it withholds."""
    ty = ty.strip()
    if ty.endswith("?") or ty.endswith("!"):
        inner = ty[:-1].strip()
    else:
        for prefix in ("Swift.Optional", "Optional"):
            rest = ty[len(prefix) :].lstrip() if ty.startswith(prefix) else ""
            if rest.startswith("<") and rest.endswith(">"):
                inner = rest[1:-1].strip()
                break
        else:
            return False
    if inner.endswith("?") or inner.endswith("!") or "Optional" in inner:
        return False
    file = types.file()
    # `nil` may build a value of a type conforming to `ExpressibleByNilLiteral`, and a
    # same-file alias may shadow a standard name (`typealias URL = String?`).
    if file.nil_literal or inner in file.aliases:
        return False
    if inner in _STANDARD_TYPES:
        return True
    if inner.startswith("[") and inner.endswith("]"):
        return True
    if not inner or not all(c.isalnum() or c == "_" for c in inner):
        return False
    return inner in file.declared


def _type_concrete(ty: str, types: _Types) -> bool:
    """For a kept ``nil``, :func:`_nil_fits`. Otherwise not ``Any``, ``AnyObject``,
    ``AnyHashable``, an ``any``/``some`` type, nor a generic standard type named
    bare, with the file's aliases resolved."""
    if types.kept_nil:
        return _nil_fits(ty, types)
    ty = ty.strip()
    if not ty:
        return False

    def open_words(t: str) -> bool:
        words = {w for w in "".join(c if c.isalnum() or c == "_" else " " for c in t).split()}
        return bool(words & _NOT_CONCRETE_WORDS)

    if open_words(ty):
        return False
    aliases = types.file().aliases
    if aliases:
        ty = _resolve(ty, aliases).strip()
        if open_words(ty):
            return False
    return ty.lstrip("(").rstrip(")") not in _BARE_GENERICS


def _annotation_concrete(annotation: Node, types: _Types) -> bool:
    ty = _text(annotation).lstrip()
    return _type_concrete(ty[1:] if ty.startswith(":") else ty, types)


def _declared_concrete(declaration: Node, types: _Types) -> bool:
    kind = declaration.type
    if kind == "function_declaration":
        children = declaration.children
        for i, child in enumerate(children):
            if child.type == "->":
                return i + 1 < len(children) and _type_concrete(_text(children[i + 1]), types)
        return False
    if kind == "computed_getter":
        return declaration.parent is not None and _declared_concrete(declaration.parent, types)
    if kind == "computed_property":
        prop = declaration.parent
        if prop is None or prop.type != "property_declaration":
            return False
        annotation = next((c for c in prop.children if c.type == "type_annotation"), None)
        return annotation is not None and _annotation_concrete(annotation, types)
    return False


def _returns_concrete(statement: Node, types: _Types) -> bool:
    node = statement
    while node.parent is not None:
        parent = node.parent
        if parent.type in ("function_declaration", "computed_property", "computed_getter"):
            return _declared_concrete(parent, types)
        if parent.type in _OPEN_DECLARATIONS:
            return False
        node = parent
    return False


def _is_callee(ternary: Node) -> bool:
    parent = ternary.parent
    return (
        parent is not None
        and parent.type == "call_expression"
        and bool(parent.children)
        and parent.children[0].id == ternary.id
    )


def _typed_position(ternary: Node, kept: Node) -> bool:
    slot = _outermost_paren(ternary)
    parent = slot.parent
    if parent is None:
        return False
    types = _Types(ternary, kept)
    kind = parent.type
    if kind == "property_declaration":
        equals = slot.prev_sibling
        annotation = equals.prev_sibling if equals is not None else None
        return (
            equals is not None
            and equals.type == "="
            and annotation is not None
            and annotation.type == "type_annotation"
            and _annotation_concrete(annotation, types)
        )
    if kind == "assignment":
        if types.kept_nil:
            return False
        result = parent.child_by_field_name("result")
        operator = parent.child_by_field_name("operator")
        target = parent.child_by_field_name("target")
        return (
            result is not None
            and result.id == slot.id
            and operator is not None
            and _text(operator) == "="
            and target is not None
            and _text(target).strip() != "_"
        )
    if kind == "control_transfer_statement":
        result = parent.child_by_field_name("result")
        return (
            result is not None
            and result.id == slot.id
            and bool(parent.children)
            and _text(parent.children[0]) == "return"
            and _returns_concrete(parent, types)
        )
    if kind == "statements":
        body = parent.parent
        if parent.named_child_count != 1 or body is None:
            return False
        if body.type == "function_body":
            return body.parent is not None and _declared_concrete(body.parent, types)
        if body.type in ("computed_property", "computed_getter"):
            return _declared_concrete(body, types)
    return False


def _nil_operand(ternary: Node) -> bool:
    slot = _outermost_paren(ternary)
    parent = slot.parent
    if parent is None:
        return False
    if parent.type == "equality_expression":
        op = parent.child_by_field_name("op")
        return op is not None and _text(op) in ("==", "!=")
    if parent.type == "infix_expression":
        op = parent.child_by_field_name("op")
        return op is not None and _text(op) == "!="
    if parent.type == "nil_coalescing_expression":
        value = parent.child_by_field_name("value")
        other = (
            parent.child_by_field_name("if_nil")
            if value is not None and value.id == slot.id
            else value
        )
        return other is not None and not _context_typed(other) and not _holds_nil(other)
    return False


#: The type a literal of each kind takes where nothing else fixes it.
_DEFAULT_TYPES = {
    "integer": ("Int", "Swift.Int"),
    "float": ("Double", "Swift.Double"),
    "text": ("String", "Swift.String"),
    "boolean": ("Bool", "Swift.Bool"),
}

#: The nodes a binding's scope is taken from: the nearest one around the
#: binding. Each is at least as wide as the binding's real scope (an `if let`
#: binds in the `if`'s body, which is inside the `statements` that hold it), so
#: a binding that could be visible at a ternary is always counted.
_SCOPES = frozenset(
    {
        "statements",
        "class_body",
        "enum_class_body",
        "protocol_body",
        "source_file",
        "function_declaration",
        "init_declaration",
        "deinit_declaration",
        "subscript_declaration",
        "lambda_literal",
        "computed_property",
        "computed_getter",
        "computed_setter",
        "computed_modify",
        "willset_didset_block",
    }
)

#: Types and extensions, whose members a bare name may resolve to (inherited,
#: or added by an extension in another file) before a file-scope declaration.
_TYPE_DECLARATIONS = frozenset({"class_declaration", "protocol_declaration"})

#: Names Swift binds without a declaration: in a setter or observer, a `catch`,
#: a closure, a method.
_IMPLICIT_NAMES = frozenset({"newValue", "oldValue", "error", "self", "Self", "super"})


def _is_binding(node: Node) -> bool:
    """Whether ``node`` (a ``simple_identifier``) is where a name is bound: a
    pattern's name, a parameter's, a closure parameter's, a capture, a function's
    or an enum case's. Counting a label or two too many only withholds more."""
    parent = node.parent
    if parent is None:
        return False
    field = None
    for i, child in enumerate(parent.children):
        if child.id == node.id:
            field = parent.field_name_for_child(i)
            break
    if field == "bound_identifier":
        return True
    if parent.type in ("pattern", "capture_list_item", "enum_type_parameters", "lambda_parameter", "parameter"):
        return field != "external_name"
    if parent.type in ("computed_setter", "willset_clause", "didset_clause"):
        # `set(n)`, `willSet(n)`, `didSet(n)`: the accessor's own name for the value.
        return True
    return field == "name" and parent.type not in ("navigation_suffix", "value_argument_label")


def _scope(node: Node) -> Node | None:
    """The scope node of the binding ``node``: of a function's or case's name, the
    scope around that declaration."""
    current = node.parent
    if current is not None and current.type in _SCOPES and current.type != "source_file":
        # `func N` / `init`: the name is visible around the declaration, not in it
        # only; a parameter's parent is the `parameter`, not the function.
        current = current.parent
    while current is not None and current.type not in _SCOPES:
        current = current.parent
    return current


def _ancestors(node: Node) -> list[Node]:
    out = []
    current = node.parent
    while current is not None:
        out.append(current)
        current = current.parent
    return out


def _nearest_type(node: Node) -> Node | None:
    current = node.parent
    while current is not None and current.type not in _TYPE_DECLARATIONS:
        current = current.parent
    return current


def _binding_type(binding: Node) -> str | None:
    """The declared type of ``binding``, squashed: a parameter's annotation (no
    modifier, no ``!``/``...`` after it), a single binding's annotation, or the
    default type of the literal a single unannotated binding is initialised from.
    ``None`` when none of those says."""
    parent = binding.parent
    if parent is None:
        return None
    if parent.type == "parameter":
        if any(c.type == "parameter_modifiers" for c in parent.children):
            return None
        types = [c for c in parent.children_by_field_name("name") if c.id != binding.id]
        if len(types) != 1:
            return None
        ty = types[0]
        default = parent.child_by_field_name("default_value")
        end = default.start_byte if default is not None else parent.end_byte
        rest = (parent.text or b"")[ty.end_byte - parent.start_byte : end - parent.start_byte]
        if _squash(rest.decode("utf-8", "replace")) not in ("", "="):
            return None
        return _squash(_text(ty))
    if parent.type != "pattern" or parent.parent is None or parent.parent.type != "property_declaration":
        return None
    declaration = parent.parent
    if len(declaration.children_by_field_name("name")) != 1 or parent.named_child_count != 1:
        return None
    annotation = next((c for c in declaration.children if c.type == "type_annotation"), None)
    if annotation is not None:
        ty = annotation.child_by_field_name("name")
        if ty is None or _squash(_text(annotation)) != ":" + _squash(_text(ty)):
            return None
        return _squash(_text(ty))
    kind = _literal_kind(declaration.child_by_field_name("value"))
    return _DEFAULT_TYPES[kind][0] if kind in _DEFAULT_TYPES else None


def _declaration_of(name: Node) -> Node | None:
    """The one binding a bare name or ``self.name`` (``name``, through
    parentheses) resolves to in this file, or ``None`` when that is not certain:
    no binding or more than one could be visible, the name is one Swift binds
    implicitly, or a member from elsewhere could stand in front of it."""
    name = _unparen(name)
    explicit_self = False
    if name.type == "navigation_expression":
        target = name.child_by_field_name("target")
        suffix = name.child_by_field_name("suffix")
        member = suffix.child_by_field_name("suffix") if suffix is not None else None
        if target is None or target.type != "self_expression" or member is None:
            return None
        if member.type != "simple_identifier" or _text(suffix).strip() != "." + _text(member):
            return None
        name, explicit_self = member, True
    elif name.type != "simple_identifier":
        return None
    spelled = _text(name)
    if spelled in _IMPLICIT_NAMES or spelled.startswith("$") or spelled.startswith("`"):
        return None
    root = name
    while root.parent is not None:
        root = root.parent
    owner = _nearest_type(name)
    around = {a.id for a in _ancestors(name)}
    visible = []
    for node, scope in _file_types(root).bindings(spelled):
        if node.id == name.id:
            continue
        if scope is None:
            return None
        if explicit_self:
            # `self.N` skips locals: only the nearest type's own members count.
            if scope.type in ("class_body", "enum_class_body") and scope.parent is not None and owner is not None and scope.parent.id == owner.id:
                visible.append((node, scope))
        elif scope.id in around:
            visible.append((node, scope))
    if len(visible) != 1:
        return None
    binding, scope = visible[0]
    if scope.type in ("class_body", "enum_class_body"):
        # A stored or typed member of the type the ternary is in, not of an outer one.
        return binding if owner is not None and scope.parent is not None and scope.parent.id == owner.id else None
    if scope.type == "protocol_body":
        return None
    if scope.type == "source_file" or (scope.type == "statements" and scope.parent is not None and scope.parent.type == "source_file"):
        # A file-scope name loses to any member of an enclosing type.
        return binding if owner is None else None
    if explicit_self:
        return None
    return binding


def _name_typed(name: Node, accept: Callable[[str], bool]) -> bool:
    """Whether ``name`` resolves to one binding of this file whose declared type
    (squashed) ``accept`` takes."""
    binding = _declaration_of(name)
    if binding is None:
        return False
    ty = _binding_type(binding)
    return ty is not None and accept(ty)


def _default_type(kind: str, types: _Types) -> Callable[[str], bool]:
    """``ty`` is the default type of a ``kind`` literal, and the file does not
    declare or alias a type of that name."""

    def accept(ty: str) -> bool:
        if ty not in _DEFAULT_TYPES[kind]:
            return False
        file = types.file()
        return _DEFAULT_TYPES[kind][0] not in file.aliases and _DEFAULT_TYPES[kind][0] not in file.declared

    return accept


def _optional_type(ty: str) -> bool:
    """One visible optional at the top of a squashed type: ``X?`` (not a function
    type returning one, ``()->X?``) or ``Optional<X>``. Not ``X!``."""
    if ty.endswith("?"):
        depth = 0
        for ch in ty:
            if ch in "([<":
                depth += 1
            elif ch in ")]>":
                depth -= 1
            elif ch == "-" and depth == 0:
                return False
        return True
    return any(ty.startswith(prefix) and ty.endswith(">") for prefix in ("Swift.Optional<", "Optional<"))


def fold_keeps_type(ternary: Node, kept_field: str) -> bool:
    """Whether folding ``ternary`` to its ``kept_field`` arm (``"if_true"`` or
    ``"if_false"``) keeps the program's types. The engine's
    ``swift_ternary_keeps_type`` filter decides the same way."""
    dropped_field = "if_false" if kept_field == "if_true" else "if_true"
    kept = ternary.child_by_field_name(kept_field)
    dropped = ternary.child_by_field_name(dropped_field)
    if kept is None or dropped is None:
        return False
    if _typed_position(ternary, kept):
        return True
    if _is_callee(ternary):
        return False
    if _is_nil(kept):
        return _nil_operand(ternary)
    if not _context_typed(kept) and not _holds_nil(dropped):
        return True
    if _is_nil(dropped) and _name_typed(kept, _optional_type):
        # `c ? s : nil` with `s: X?` is an `X?`, and so is `s`.
        return True
    a, b = _literal_kind(kept), _literal_kind(dropped)
    if a is not None and a == b:
        return True
    bare_kept, bare_dropped = _unparen(kept), _unparen(dropped)
    if (
        bare_dropped.type in ("array_literal", "dictionary_literal")
        and bare_dropped.named_child_count == 0
        and bare_kept.type == bare_dropped.type
        and bare_kept.named_child_count > 0
    ):
        # `c ? [x] : []`: an empty `[]` (`[:]`) has no type of its own to give the
        # join, so the other literal alone takes the type the ternary had.
        return True
    # A literal beside a name declared with the literal's own default type
    # (`c ? "fast" : fallback`, `fallback: String`): the join is that type, and
    # the literal alone takes it too, but only where nothing else picks its type.
    # As an argument the literal may choose another overload than the name did
    # (`Text(c ? "Hello" : title)`: `Text("Hello")` takes a `LocalizedStringKey`).
    return (
        a in _DEFAULT_TYPES
        and _untyped_binding_value(ternary)
        and _name_typed(dropped, _default_type(a, _Types(ternary, kept)))
    )


def _untyped_binding_value(ternary: Node) -> bool:
    """Whether ``ternary``, through parentheses, is the whole value of a
    ``let``/``var`` with no annotation: the one place a literal's type comes from
    the literal alone."""
    slot = _outermost_paren(ternary)
    parent = slot.parent
    if parent is None or parent.type != "property_declaration":
        return False
    value = parent.child_by_field_name("value")
    return (
        value is not None
        and value.id == slot.id
        and len(parent.children_by_field_name("name")) == 1
        and not any(c.type == "type_annotation" for c in parent.children)
    )


def _walk(node: Node) -> Iterable[Node]:
    stack = [node]
    while stack:
        current = stack.pop()
        yield current
        stack.extend(reversed(current.children))


def _squash(text: str) -> str:
    return "".join(text.split())


def _kept_fields(ternary: Node, data: bytes, squashed_after: str) -> tuple[str, ...]:
    """The arm(s) the run may have kept for ``ternary``: the one whose text now
    stands where the ternary stood, judged on a window of the text around it
    with whitespace squashed (``squashed_after``), or both when that does not
    decide it."""
    before = data[max(0, ternary.start_byte - 24) : ternary.start_byte].decode("utf-8", "replace")
    following = data[ternary.end_byte : ternary.end_byte + 24].decode("utf-8", "replace")
    pre = _squash(before)[-8:]
    post = _squash(following)[:8]
    found = []
    for field in ("if_true", "if_false"):
        arm = ternary.child_by_field_name(field)
        if arm is not None and (pre + _squash(_text(arm)) + post) in squashed_after:
            found.append(field)
    return tuple(found) if len(found) == 1 else ("if_true", "if_false")


def _bound_to_reads(root: Node, read_markers: tuple[str, ...]) -> tuple[str, ...]:
    """Names a ``let``/``var`` of the file binds to an expression that reads the
    flag (``let on = <read>``): a ternary on one of them is a ternary on the flag
    once the engine inlines the name."""
    names = []
    for node in _walk(root):
        if node.type != "property_declaration":
            continue
        value = node.child_by_field_name("value")
        pattern = node.child_by_field_name("name")
        if value is None or pattern is None:
            continue
        # The read itself (possibly negated or in parentheses), not an
        # expression that holds one: `let v = <read> ? a : b` binds a value.
        if _unparen(value).type not in _READ_KINDS or not syntax.reads_flag(_text(value), read_markers):
            continue
        names.extend(_text(n) for n in _walk(pattern) if n.type == "simple_identifier")
    return tuple(names)


_READ_KINDS = frozenset(
    {"call_expression", "navigation_expression", "prefix_expression", "simple_identifier", "await_expression", "try_expression"}
)


def unsafe_folds(
    source: str,
    after: str,
    read_markers: tuple[str, ...],
    approved: frozenset[tuple[str, str]] = frozenset(),
) -> list[str]:
    """The arms, as written, of the ternaries in ``source`` whose condition reads
    the flag whose fold to the arm the run kept (``after``) changes a type.

    Every such ternary is judged, folded or not: one the run withheld leaves its
    literal, which the residue count refuses anyway, and a condition that only
    lost the read (``<read> && x`` became ``x``) is judged as if it had folded,
    which can only refuse more."""
    root = wrapper_swift.parse(source)
    bound = _bound_to_reads(root, read_markers)
    bound_pattern = (
        re.compile(r"(?<![A-Za-z0-9_$])(" + "|".join(map(re.escape, bound)) + r")(?![A-Za-z0-9_$?!])")
        if bound
        else None
    )
    candidates = []
    for node in _walk(root):
        if node.type != "ternary_expression":
            continue
        a, b = node.child_by_field_name("if_true"), node.child_by_field_name("if_false")
        condition = node.child_by_field_name("condition")
        if a is None or b is None or condition is None:
            continue
        if tuple(sorted((_squash(_text(a)), _squash(_text(b))))) in approved:
            # The run wrote the dead arm's declared type beside the `[]`
            # (:mod:`flag_cleanup.swift_empty_ternary`).
            continue
        text = _text(condition)
        if syntax.reads_flag(text, read_markers) or (bound_pattern is not None and bound_pattern.search(text)):
            candidates.append(node)
    if not candidates:
        return []
    data = source.encode("utf-8")
    squashed_after = _squash(after)
    unsafe = []
    token = _FILE.set([None])
    try:
        for node in candidates:
            for field in _kept_fields(node, data, squashed_after):
                if not fold_keeps_type(node, field):
                    unsafe.append(_text(node.child_by_field_name(field)))
                    break
    finally:
        _FILE.reset(token)
    return unsafe


def refusals(
    changed: Iterable,
    read_markers: tuple[str, ...],
    deleted: Callable[[object], bool],
    approved: dict[str, frozenset[tuple[str, str]]] | None = None,
) -> dict[str, str]:
    """``{path: reason}`` for each changed Swift file that folded a ternary on the
    flag to an arm whose type the fold changes. ``changed`` are the run's summaries
    (``path``, ``original_content``, ``content``); ``deleted(s)`` says a summary's
    file was deleted whole."""
    reasons: dict[str, str] = {}
    for s in changed:
        if not str(s.path).endswith(".swift") or deleted(s):
            continue
        unsafe = unsafe_folds(s.original_content, s.content, read_markers, (approved or {}).get(s.path, frozenset()))
        if unsafe:
            reasons[s.path] = REASON.format(arm=f"`{unsafe[0]}`")
    return reasons
