"""A Go typed flag handle's key, read back through a getter (``flag.Key()``).

An accessor that takes a typed handle (``func (c *Client) BoolFlag(ctx
context.Context, flag BoolFlag) bool``) never sees the key as a string: it
reads it back from the handle, ``flag.Key()``, or hands the handle to a helper
that does. The key proof (:mod:`flag_cleanup.key_proof`) follows the key
untouched, and a method call on it is a use it cannot follow, so without this
every such accessor refuses.

``flag.Key()`` IS the key, untouched, when all of this holds:

* the accessor's own parameter at the key's position is declared as one named
  struct type ``H`` (or ``*H``) of the repository: declared once, not generic,
  with no embedded field. Go's types then make every value handed there an
  ``H``, and a helper the value is handed to unchanged still holds that ``H``,
  even behind an interface (``flag typedFlag[T]``): its methods are ``H``'s;
* ``H`` declares exactly one field of type ``string``, ``F``, unexported (only
  ``H``'s own package can set or write it), and the package declares none of
  ``string``, ``bool`` or the number types of its own;
* the method called is declared on ``H`` or ``*H`` exactly once across every
  file of the package (a twin behind a build constraint or in a test file
  could be the one that builds), takes nothing, returns ``string``, and its
  body is exactly ``return <receiver>.F``;
* nothing in the package (test files included) writes ``F`` (an assignment,
  ``++``/``--``, a ``range`` target) or takes its address, converts another
  value to ``H`` (``H(raw)``), imports ``unsafe``, declares an alias of ``H``
  (``type BF = H``, whose literals and conversions these checks would not
  see), builds an ``H`` with its type left out (``[]H{{…}}``), or builds an
  ``H`` whose ``F`` is anything but a string literal or the first ``string``
  parameter of a constructor that :func:`flag_cleanup.go_handles.carried` proves.

A handle the run folds is built by such a proven constructor from the key's
literal, so ``F`` holds the key, and nothing changes it after.

The same type's other getters (``Fallback()``, ``return f.fallback``) return a
field of a non-string basic type (``bool``, a number). Such a read neither is
nor tests the key: it is accepted as a value beside the read (the read's
default), on the read's error path (as a literal is there), and as an inert
value, never as the read itself. Any other use of the handle (another method,
a field written, the handle compared) is still a use the proof cannot follow,
and the handle itself, as a bare name, is never inert (:func:`bare_inert`):
printing it, or ``zap.Any`` of it, runs its methods.

What the handle is, and which parameter holds it in each function the proof
judges, is known only while one accessor declaration is judged
(:func:`judging`, :func:`note_parameter`), so a question asked outside one
(the context-free pre-filter judges each declaration on its own too, with the
same answer) proves nothing more than before.
"""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from contextvars import ContextVar
from dataclasses import dataclass, field

from tree_sitter import Node

from flag_cleanup import cross_file_keys

#: Field types whose value is a plain non-string value (a handle's default).
_PLAIN = frozenset(
    {"bool", "int", "int8", "int16", "int32", "int64", "uint", "uint8", "uint16", "uint32", "uint64",
     "uintptr", "float32", "float64"}
)

#: Statements whose left side is written.
_WRITERS = ("assignment_statement", "short_var_declaration", "range_clause")


def _text(node: Node) -> str:
    return node.text.decode("utf-8", "replace") if node.text is not None else ""


@dataclass(frozen=True)
class Handle:
    """A proven handle type: its key field and its getters."""

    #: ``(directory, clause, name)`` of the struct type.
    owner: tuple
    #: The one ``string`` field, which holds the key.
    key_field: str
    #: Fields of a plain non-string type (:data:`_PLAIN`).
    plain_fields: frozenset[str]
    #: ``method name -> field`` for each getter whose body is ``return r.<field>``.
    getters: dict = field(default_factory=dict)


@dataclass
class _Scope:
    handle: Handle | None
    #: ``declaration.where -> the parameter judged there`` (None: judged at two).
    parameters: dict = field(default_factory=dict)


_SCOPE: ContextVar[_Scope | None] = ContextVar("go_handle_keys_scope", default=None)

_AMBIGUOUS = object()


@contextlib.contextmanager
def judging(handle: Handle | None) -> Iterator[None]:
    """While one accessor declaration is judged, with the handle its key parameter holds."""
    token = _SCOPE.set(_Scope(handle))
    try:
        yield
    finally:
        _SCOPE.reset(token)


def note_parameter(declaration, parameter: str) -> None:
    """Record that ``declaration`` is judged with ``parameter`` holding the key."""
    scope = _SCOPE.get()
    if scope is None or scope.handle is None:
        return
    known = scope.parameters.get(declaration.where)
    if known is None:
        scope.parameters[declaration.where] = parameter
    elif known != parameter:
        scope.parameters[declaration.where] = _AMBIGUOUS


def _parameter_of(declaration) -> str | None:
    scope = _SCOPE.get()
    if scope is None or scope.handle is None:
        return None
    found = scope.parameters.get(declaration.where)
    return found if isinstance(found, str) else None


def bare_inert(declaration, parameter: str) -> bool:
    """Whether the judged ``parameter``, as a bare name, is as inert as a string key: false
    for one holding the typed handle (printing it, ``zap.Any`` of it, runs its methods)."""
    scope = _SCOPE.get()
    if scope is None or scope.handle is None:
        return True
    parameters = declaration.node.child_by_field_name("parameters")
    for item in parameters.named_children if parameters is not None else ():
        if item.type == "parameter_declaration" and any(_text(n) == parameter for n in item.children_by_field_name("name")):
            kind = item.child_by_field_name("type")
            return kind is not None and _text(kind) == "string"  # the key read back, handed on
    return False


def hands_handle(node: Node, declaration) -> bool:
    """Whether an expression mentions the judged parameter holding the typed handle other
    than through a proven getter or field (``flag``, ``[]any{flag}``)."""
    parameter = _parameter_of(declaration)
    if parameter is None or bare_inert(declaration, parameter):
        return False
    for found in cross_file_keys.walk(node):
        if found.type == "identifier" and _text(found) == parameter and use(found, declaration) is None:
            return True
    return False


def value_kind(node: Node, declaration) -> tuple[str, Node] | None:
    """``("key", n)`` when ``node`` (an expression) reads the key out of the handle held
    by the judged parameter (``flag.Key()``, ``flag.name``), ``("plain", n)`` when it
    reads a plain field of it (``flag.Fallback()``), else None. ``n`` is the whole read."""
    scope = _SCOPE.get()
    parameter = _parameter_of(declaration)
    if scope is None or parameter is None:
        return None
    handle = scope.handle
    while node.type == "parenthesized_expression" and node.named_children:
        node = node.named_children[0]
    selector = node
    whole = node
    if node.type == "call_expression":
        selector = node.child_by_field_name("function")
        arguments = node.child_by_field_name("arguments")
        if selector is None or arguments is None or arguments.named_children:
            return None
    if selector is None or selector.type != "selector_expression":
        return None
    operand = selector.child_by_field_name("operand")
    name = selector.child_by_field_name("field")
    if operand is None or name is None or operand.type != "identifier" or _text(operand) != parameter:
        return None
    from flag_cleanup import go_scope

    binders = go_scope.local_binders(operand, parameter)
    if len(binders) != 1 or binders[0].parent is None or binders[0].parent.type != "parameter_declaration":
        return None
    if not _within(binders[0], declaration.node):
        return None
    if whole.type == "call_expression":
        read = handle.getters.get(_text(name))
    else:
        read = _text(name)
        if not _value_read(selector):
            return None
    if read is None:
        return None
    if read == handle.key_field:
        return "key", whole
    if read in handle.plain_fields:
        return "plain", whole
    return None


def use(node: Node, declaration) -> tuple[str, Node] | None:
    """For an identifier ``node``, a use of the judged parameter: what the read it
    is the receiver of gives (:func:`value_kind`), or None."""
    parent = node.parent
    if parent is None or parent.type != "selector_expression" or parent.child_by_field_name("operand") != node:
        return None
    outer = parent
    if outer.parent is not None and outer.parent.type == "call_expression" and outer.parent.child_by_field_name("function") == outer:
        outer = outer.parent
    return value_kind(outer, declaration)


def _within(node: Node, outer: Node) -> bool:
    return outer.start_byte <= node.start_byte and node.end_byte <= outer.end_byte


def _value_read(selector: Node) -> bool:
    """``v.f`` read as a value: not written, addressed, called or parenthesised."""
    parent = selector.parent
    if parent is None or parent.type in ("inc_statement", "dec_statement", "parenthesized_expression"):
        return False
    if parent.type == "expression_list" and parent.parent is not None and parent.parent.type in _WRITERS:
        if parent.parent.child_by_field_name("left") == parent:
            return False
    if parent.type in _WRITERS and parent.child_by_field_name("left") == selector:
        return False
    if parent.type == "unary_expression" and parent.children and parent.children[0].type == "&":
        return False
    if parent.type == "call_expression" and parent.child_by_field_name("function") == selector:
        return False
    return True


# --- the proof of a handle type ------------------------------------------------


def handle_of(profile, declaration, position: int) -> Handle | None:
    """The proven handle type the parameter of ``declaration`` at ``position`` is
    declared as, or None (see the module docstring)."""
    index = declaration.slot(position)
    if index is None or declaration.variadic and index == len(declaration.parameters) - 1:
        return None
    context = declaration.context
    if not isinstance(context, tuple) or len(context) != 2:
        return None
    file, binders = context
    binder = binders[index] if index < len(binders) else None
    if binder is None or binder.parent is None or binder.parent.type != "parameter_declaration":
        return None
    written = binder.parent.child_by_field_name("type")
    if written is None:
        return None
    inner = written
    if inner.type == "pointer_type":
        if len(inner.named_children) != 1:
            return None
        inner = inner.named_children[0]
    if inner.type not in ("type_identifier", "qualified_type"):
        return None
    owner = profile.packages.resolve_type(written, file)
    if owner is None:
        return None
    cache = profile.__dict__.setdefault("_handle_types", {})
    if owner not in cache:
        cache[owner] = _prove(profile.packages, owner)
    return cache[owner]


def _prove(packages, owner) -> Handle | None:
    if any(packages.declares(owner.directory, owner.clause, n) for n in ("string", *_PLAIN)):
        return None  # the field types are read as written: no predeclared name redefined
    found = packages._struct(owner)
    if found is None:
        return None
    _, body = found
    listed = next((c for c in body.named_children if c.type == "field_declaration_list"), None)
    fields: list[tuple[str, str]] = []
    for item in listed.named_children if listed is not None else ():
        if item.type != "field_declaration":
            continue
        names = item.children_by_field_name("name")
        written = item.child_by_field_name("type")
        if not names or written is None:
            return None  # an embedded field promotes names the reads could mean
        fields.extend((_text(n), " ".join(_text(written).split())) for n in names)
    strings = [n for n, t in fields if t == "string"]
    if len(strings) != 1:
        return None
    key_field = strings[0]
    if not (key_field[:1].islower() or key_field[:1] == "_"):
        return None  # an exported field can be written from any package
    plain = frozenset(n for n, t in fields if t in _PLAIN)
    names = tuple(n for n, _ in fields)
    files = packages.package(owner.directory, owner.clause)
    getters: dict[str, str] = {}
    declared: dict[str, int] = {}
    for file in files:
        for node in file.root.named_children:
            if node.type == "method_declaration" and _receiver_named(node, owner.name):
                name = node.child_by_field_name("name")
                if name is not None:
                    # Every file of the package, test files and files behind a build
                    # constraint included: a method declared twice is no proven getter.
                    declared[_text(name)] = declared.get(_text(name), 0) + 1
                got = _getter(node, owner.name, dict(fields))
                if got is not None:
                    getters[got[0]] = got[1]
        for node in cross_file_keys.walk(file.root):
            if node.type == "type_alias" and any(
                n.type == "type_identifier" and _text(n) == owner.name for n in cross_file_keys.walk(node)
            ):
                return None  # `type BF = H`: an H built or converted under another name
            if node.type == "selector_expression":
                name = node.child_by_field_name("field")
                if name is not None and _text(name) == key_field and not _value_read(node) and not _called(node):
                    return None  # the key's field is written, or its address taken
            elif node.type == "import_spec":
                path = node.child_by_field_name("path")
                if path is not None and _text(path).strip('"`') == "unsafe":
                    return None  # memory the type system does not guard
            elif node.type == "call_expression":
                function = node.child_by_field_name("function")
                while function is not None and function.type in ("parenthesized_expression", "parenthesized_type") and function.named_children:
                    function = function.named_children[0]
                if function is not None and function.type in ("identifier", "type_identifier") and _text(function) == owner.name:
                    from flag_cleanup import go_scope

                    if go_scope.local_binding(function, owner.name) is None:
                        return None  # `H(raw)`: an H built from another value
            elif node.type == "composite_literal":
                written = node.child_by_field_name("type")
                if written is not None and written.type == "type_identifier" and _text(written) == owner.name:
                    if not _constructed(packages, file, node, names, key_field):
                        return None
                elif written is not None and _elided(node, owner.name):
                    return None  # `[]H{{name: …}}`: an H built with its type left out
    getters = {m: f for m, f in getters.items() if declared.get(m) == 1}
    if not any(f == key_field for f in getters.values()):
        return None
    return Handle((owner.directory, owner.clause, owner.name), key_field, plain, getters)


def _receiver_named(method: Node, owner: str) -> bool:
    receiver = method.child_by_field_name("receiver")
    for item in receiver.named_children if receiver is not None else ():
        kind = item.child_by_field_name("type") if item.type == "parameter_declaration" else None
        while kind is not None and kind.type in ("pointer_type", "parenthesized_type") and kind.named_children:
            kind = kind.named_children[-1]
        if kind is not None and kind.type == "type_identifier" and _text(kind) == owner:
            return True
    return False


def _elided(literal: Node, owner: str) -> bool:
    """Whether a composite of a type naming ``owner`` (``[]H``, ``map[string]H``) holds an
    element literal with its type left out (``{…}``), which builds an ``owner`` value."""
    written = literal.child_by_field_name("type")
    if written is None or not any(n.type == "type_identifier" and _text(n) == owner for n in cross_file_keys.walk(written)):
        return False
    body = literal.child_by_field_name("body")
    for node in cross_file_keys.walk(body) if body is not None else ():
        if node.type == "literal_value" and node.id != body.id and node.parent is not None and node.parent.type in ("literal_element", "keyed_element"):
            return True
    return False


def _called(selector: Node) -> bool:
    parent = selector.parent
    return parent is not None and parent.type == "call_expression" and parent.child_by_field_name("function") == selector


def _getter(method: Node, owner: str, fields: dict[str, str]) -> tuple[str, str] | None:
    """``(name, field)`` for ``func (r H) M() T { return r.f }`` (or ``*H``), ``T`` the
    field's own type, or None."""
    receiver = method.child_by_field_name("receiver")
    declared = [p for p in (receiver.named_children if receiver is not None else ()) if p.type == "parameter_declaration"]
    if len(declared) != 1:
        return None
    kind = declared[0].child_by_field_name("type")
    names = declared[0].children_by_field_name("name")
    if kind is not None and kind.type == "pointer_type" and len(kind.named_children) == 1:
        kind = kind.named_children[0]
    if kind is None or kind.type != "type_identifier" or _text(kind) != owner or len(names) != 1:
        return None
    receiver_name = _text(names[0])
    parameters = method.child_by_field_name("parameters")
    if parameters is None or any(c.type != "comment" for c in parameters.named_children):
        return None
    if method.child_by_field_name("type_parameters") is not None:
        return None
    result = method.child_by_field_name("result")
    body = method.child_by_field_name("body")
    name = method.child_by_field_name("name")
    if result is None or body is None or name is None:
        return None
    holder = next((c for c in body.named_children if c.type == "statement_list"), body)
    statements = list(holder.named_children)
    if len(statements) != 1 or statements[0].type != "return_statement":
        return None
    values = statements[0].named_children
    value = values[0] if len(values) == 1 else None
    if value is not None and value.type == "expression_list":
        value = value.named_children[0] if len(value.named_children) == 1 else None
    if value is None or value.type != "selector_expression":
        return None
    operand = value.child_by_field_name("operand")
    read = value.child_by_field_name("field")
    if operand is None or read is None or operand.type != "identifier" or _text(operand) != receiver_name:
        return None
    if _text(read) not in fields or " ".join(_text(result).split()) != fields[_text(read)]:
        return None
    return _text(name), _text(read)


def _constructed(packages, file, literal: Node, names: tuple[str, ...], key_field: str) -> bool:
    """Whether an ``H{…}`` literal sets the key's field only to a string literal or to
    the first parameter of a constructor :func:`go_handles.carried` proves."""
    from flag_cleanup import go_handles

    values = go_handles._values(literal, tuple(n.encode() for n in names))
    if values is None:
        return False
    value = next((v for f, v in values if f.decode() == key_field), None)
    if value is None:
        return True  # left at "" (a write after is refused separately)
    if value.type in ("interpreted_string_literal", "raw_string_literal"):
        return True
    if value.type != "identifier":
        return False
    function = literal.parent
    while function is not None and function.type not in ("function_declaration", "method_declaration", "func_literal"):
        function = function.parent
    if function is None or function.type != "function_declaration":
        return False
    parameters = go_handles._parameters(function)
    if not parameters or parameters[0][0].decode() != _text(value):
        return False
    proven, _ = go_handles.carried(function, lambda written: go_handles._struct_fields(packages, file, written))
    return proven
