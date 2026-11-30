"""Every key the checkout's C# code reads configuration by, as a closed world.

A configuration section is read only through a key: ``GetSection(k)``,
``GetRequiredSection(k)``, ``GetValue<T>(k)``, ``GetConnectionString(k)``
(``ConnectionStrings:k``), a string indexer on a configuration, ``Bind(k,
…)``, ``BindConfiguration(k)``, and the options names of ``Configure<T>(k,
…)``, ``AddOptions<T>(k)`` and ``IOptionsMonitor<T>.Get(k)``. When every
such call or indexer in the checkout spells its key as something this can
evaluate (a literal, a ``const`` or ``static readonly`` string, ``nameof``,
or a concatenation or interpolation of those), the set of those keys is
every key the code can read, and a string that merely spells a section's
name elsewhere (a constant naming a plan limit, a tag) reads nothing.

The assumption, stated once: library code reads configuration by name only
when the checkout's own code hands it the name or the section, through one
of the calls above. A library that reads a fixed key of its own (its own
section) is not seen here, and a section of the application's own options
class is not such a key.

:func:`closed_keys` answers with the keys, each with where it was read, or
with why the world is not closed: a key it cannot evaluate (a parameter, a
computed value), or an indexer with such a key on a receiver that may be a
configuration. The caller then falls back to treating every string that
spells the section as a read.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from tree_sitter import Node

from flag_cleanup import source_index
from flag_cleanup.unused import _parse

#: Calls whose first argument is a configuration key.
_KEYED = frozenset({"GetSection", "GetRequiredSection", "GetConnectionString", "BindConfiguration"})
#: Declared types that are configurations (their string indexer reads a key).
CONFIG_TYPES = frozenset(
    {
        "IConfiguration", "IConfigurationSection", "IConfigurationRoot", "IConfigurationManager",
        "ConfigurationManager", "ConfigurationSection", "ConfigurationRoot",
    }
)
#: Declared types whose ``Get(name)`` takes an options name.
_MONITORS = frozenset({"IOptionsMonitor", "IOptionsSnapshot", "IOptionsFactory"})
#: Words a file must spell to hold any read this looks for.
_WORDS = re.compile(
    rb"GetSection|GetRequiredSection|GetValue|GetConnectionString|\bBind\b|BindConfiguration|Configure\s*<"
    rb"|AddOptions\s*<|\.\s*Get\s*\(|[\w)\]!?]\s*\["
)
_STRINGS = frozenset({"string_literal", "verbatim_string_literal", "raw_string_literal"})
_KEY_NAME = re.compile(rb"ConfigurationKeyName")
_ENVIRONMENT = re.compile(rb"GetEnvironmentVariable")
_NONSTRING = frozenset(
    {
        "lambda_expression", "anonymous_method_expression", "object_creation_expression",
        "implicit_object_creation_expression", "array_creation_expression", "implicit_array_creation_expression",
        "typeof_expression", "integer_literal", "real_literal", "boolean_literal", "character_literal",
        "null_literal", "this_expression", "base_expression", "prefix_unary_expression", "range_expression",
        "default_expression", "sizeof_expression",
    }
)
_TYPES = ("class_declaration", "struct_declaration", "record_declaration", "interface_declaration")
_SCOPES = ("method_declaration", "constructor_declaration", "local_function_statement", "lambda_expression",
           "anonymous_method_expression", "accessor_declaration", "operator_declaration", "conversion_operator_declaration",
           "destructor_declaration")
_STRING_TYPES = frozenset({"string", "String", "System.String", "global::System.String"})

KEY = "key"
NONSTRING = "nonstring"
UNKNOWN = "unknown"


@dataclass(frozen=True)
class Read:
    """One configuration key the code reads, and where (a resolved path)."""

    key: str
    path: str
    line: int


def _text(node: Node) -> str:
    return node.text.decode("utf-8", "replace") if node.text is not None else ""


def _walk(node: Node):
    stack = [node]
    while stack:
        current = stack.pop()
        yield current
        stack.extend(reversed(current.children))


def _simple_type(node: Node | None) -> str | None:
    """``IConfiguration`` for ``Microsoft.Extensions.Configuration.IConfiguration?``
    and ``IOptionsMonitor`` for ``IOptionsMonitor<T>``; ``var`` for an
    implicit type; ``None`` for anything else."""
    if node is None:
        return None
    if node.type == "implicit_type":
        return "var"
    if node.type == "nullable_type":
        return _simple_type(node.named_children[0] if node.named_children else None)
    if node.type == "predefined_type":
        return _text(node)
    if node.type == "qualified_name":
        return _simple_type(node.child_by_field_name("name"))
    if node.type == "generic_name":
        return _text(node.named_children[0]) if node.named_children else None
    if node.type == "identifier":
        return _text(node).removeprefix("@")
    if node.type == "alias_qualified_name":
        return _simple_type(node.child_by_field_name("name"))
    return None


class _Checkout:
    """The checkout's types, read once: each type's ``const`` and ``static
    readonly`` string fields, by type name and field name."""

    def __init__(self, files: dict[str, Node]):
        self.files = files
        #: type simple name -> declarations.
        self.types: dict[str, list[Node]] = {}
        #: Names of the checkout's fields and properties, and of its methods,
        #: declared with a configuration type: a member chain or a call can
        #: give a configuration only through one of these, or a library
        #: ``Configuration`` member.
        self.config_members: set[str] = set()
        self.config_methods: set[str] = set()
        for root in files.values():
            for node in _walk(root):
                if node.type in _TYPES and (name := node.child_by_field_name("name")) is not None:
                    self.types.setdefault(_text(name), []).append(node)
                elif node.type == "property_declaration":
                    if _holds_config(node.child_by_field_name("type")) and (n := node.child_by_field_name("name")) is not None:
                        self.config_members.add(_text(n))
                elif node.type == "field_declaration":
                    variable = next((c for c in node.named_children if c.type == "variable_declaration"), None)
                    if variable is not None and _holds_config(variable.child_by_field_name("type")):
                        for d in variable.named_children:
                            if d.type == "variable_declarator" and (n := d.child_by_field_name("name")) is not None:
                                self.config_members.add(_text(n))
                elif node.type in ("method_declaration", "local_function_statement"):
                    returns = node.child_by_field_name("returns") or node.child_by_field_name("type")
                    if _holds_config(returns) and (n := node.child_by_field_name("name")) is not None:
                        self.config_methods.add(_text(n))
        self._resolving: set[int] = set()
        self._spells: dict[int, bool] = {}
        names = sorted(self.config_members | self.config_methods)
        #: Words a file must spell to hold a configuration value at all.
        self.taint = re.compile(
            r"\b(?:" + "|".join([*sorted(CONFIG_TYPES), "Configuration", "GetSection", "GetRequiredSection", "GetChildren",
                                   *(re.escape(n) for n in names)]) + r")\b"
        )

    def spells_taint(self, node: Node | None, depth: int = 0) -> bool:
        """Whether the expression or declaration ``node`` may give a
        configuration value: it spells a taint word, or names a local or
        parameter whose own declaration may (followed up to 16 steps)."""
        if node is None:
            return True
        cached = self._spells.get(node.id)
        if cached is not None:
            return cached
        self._spells[node.id] = True  # a cycle may give a configuration
        found = self._spells_taint(node, depth)
        self._spells[node.id] = found
        return found

    def _spells_taint(self, node: Node, depth: int) -> bool:
        if self.taint.search(_text(node)):
            return True
        if depth > 16:
            return True
        for identifier in (n for n in _walk(node) if n.type == "identifier"):
            declared = _declared(identifier, _text(identifier).removeprefix("@"))
            if declared is None or declared[3] == node or declared[3].start_byte <= node.start_byte < declared[3].end_byte:
                continue
            type_node, value, _constant, origin = declared
            simple = _simple_type(type_node)
            if simple is not None and simple not in ("var", "dynamic"):
                if _holds_config(type_node):
                    return True
                continue
            if self.spells_taint(value if value is not None else origin, depth + 1):
                return True
        return False

    def tainted(self, root: Node) -> bool:
        """Whether the file ``root`` may hold a configuration value: it
        spells a configuration type, a library ``Configuration`` member, a
        call that gives a section, or a checkout member or method whose
        declared type mentions a configuration type. Every way to reach a
        configuration value goes through one of those words."""
        return self.taint.search((root.text or b"").decode("utf-8", "replace")) is not None  # root-text-ok: a word search

    def member(self, owner: Node, name: str) -> tuple[str, Node | None]:
        """How ``owner`` declares ``name``: ``("const", initializer)`` for a
        string constant this can trust (``const``, or ``static readonly``
        with an initializer in a type without a static constructor);
        ``("other", None)`` for any other member of the name; ``("none",
        None)`` when it declares none."""
        body = owner.child_by_field_name("body")
        found = ("none", None)
        static_ctor = any(
            m.type == "constructor_declaration" and any(_text(c) == "static" for c in m.children if c.type == "modifier")
            for m in (body.named_children if body is not None else [])
        )
        for member in body.named_children if body is not None else []:
            if member.type == "field_declaration":
                words = {_text(c) for c in member.children if c.type == "modifier"}
                variable = next((c for c in member.named_children if c.type == "variable_declaration"), None)
                if variable is None:
                    continue
                for declarator in (d for d in variable.named_children if d.type == "variable_declarator"):
                    declared = declarator.child_by_field_name("name")
                    if declared is None or _text(declared) != name:
                        continue
                    value = _initializer(declarator)
                    string = _text(variable.child_by_field_name("type") or variable) in _STRING_TYPES
                    trusted = "const" in words or ({"static", "readonly"} <= words and not static_ctor)
                    if string and trusted and value is not None and found[0] == "none":
                        found = ("const", value)
                    else:
                        return ("other", None)
            elif member.type in (*_TYPES, "property_declaration", "method_declaration", "event_field_declaration",
                                 "enum_declaration", "delegate_declaration", "event_declaration"):
                declared = member.child_by_field_name("name")
                if declared is not None and _text(declared) == name:
                    return ("other", None)
        return found

    def resolve(self, node: Node | None) -> tuple[str, str | None]:
        """``(KEY, value)``, ``(NONSTRING, None)`` or ``(UNKNOWN, None)``."""
        if node is None:
            return (UNKNOWN, None)
        if node.id in self._resolving:
            return (UNKNOWN, None)
        self._resolving.add(node.id)
        try:
            return self._resolve(node)
        finally:
            self._resolving.discard(node.id)

    def _resolve(self, node: Node) -> tuple[str, str | None]:
        kind = node.type
        if kind == "parenthesized_expression" and len(node.named_children) == 1:
            return self.resolve(node.named_children[0])
        if kind == "argument":
            return self.resolve(_value(node))
        if kind in _STRINGS:
            value = _literal(node)
            return (KEY, value) if value is not None else (UNKNOWN, None)
        if kind == "interpolated_string_expression":
            parts: list[str] = []
            for child in node.named_children:
                if child.type in ("interpolation_start", "interpolation_quote"):
                    continue
                if child.type == "string_content":
                    if "\\" in _text(child) and not _text(node).startswith(("@$", "$@")):
                        return (UNKNOWN, None)
                    parts.append(_text(child))
                elif child.type == "interpolation":
                    inner = [c for c in child.named_children if c.type != "interpolation_brace"]
                    if len(inner) != 1:
                        return (UNKNOWN, None)  # an alignment or a format
                    held = self.resolve(inner[0])
                    if held[0] != KEY:
                        return (UNKNOWN, None)
                    parts.append(held[1] or "")
                else:
                    return (UNKNOWN, None)
            return (KEY, "".join(parts))
        if kind == "binary_expression":
            operator = node.child_by_field_name("operator")
            text = _text(operator) if operator is not None else ""
            if text in ("-", "*", "/", "%", "<<", ">>", "&", "|", "^", "==", "!=", "<", ">", "<=", ">=", "&&", "||"):
                return (NONSTRING, None)  # a number or a bool, never a key
            if text != "+":
                return (UNKNOWN, None)
            left = self.resolve(node.child_by_field_name("left"))
            right = self.resolve(node.child_by_field_name("right"))
            if left[0] == KEY and right[0] == KEY:
                return (KEY, (left[1] or "") + (right[1] or ""))
            if left[0] == NONSTRING and right[0] == NONSTRING:
                return (NONSTRING, None)  # two numbers; a string beside one concatenates
            return (UNKNOWN, None)
        if kind == "invocation_expression":
            function = node.child_by_field_name("function")
            if function is not None and function.type == "identifier" and _text(function) == "nameof":
                arguments = node.child_by_field_name("arguments")
                items = [a for a in (arguments.named_children if arguments is not None else []) if a.type == "argument"]
                if len(items) == 1 and items[0].named_children:
                    target = items[0].named_children[-1]
                    while target.type in ("member_access_expression", "qualified_name"):
                        target = target.child_by_field_name("name")
                    if target is not None and target.type == "generic_name":
                        target = target.named_children[0] if target.named_children else None
                    if target is not None and target.type == "identifier":
                        return (KEY, _text(target).removeprefix("@"))
                return (UNKNOWN, None)
            name = function.child_by_field_name("name") if function is not None and function.type == "member_access_expression" else function
            if name is not None and _text(name) in ("GetSection", "GetRequiredSection"):
                return (NONSTRING, None)  # a section, not a key
            return (UNKNOWN, None)
        if kind in _NONSTRING:
            return (NONSTRING, None)
        if kind == "identifier":
            return self._identifier(node)
        if kind == "member_access_expression":
            receiver = node.child_by_field_name("expression")
            name = node.child_by_field_name("name")
            if receiver is None or name is None or name.type != "identifier":
                return (UNKNOWN, None)
            if _text(name) == "Configuration":
                return (NONSTRING, None)
            if _text(receiver) in ("string", "String", "System.String") and _text(name) == "Empty":
                return (KEY, "")
            owner = _simple_type(receiver) if receiver.type in ("identifier", "qualified_name", "member_access_expression", "generic_name") else None
            if receiver.type == "member_access_expression":
                owner = _text(receiver.child_by_field_name("name") or receiver)
            if owner is None or _declared(receiver, owner) is not None:
                return (UNKNOWN, None)  # a value of that name, not the type
            declarations = self.types.get(owner, [])
            if len(declarations) != 1:
                return (UNKNOWN, None)
            how, value = self.member(declarations[0], _text(name))
            return self.resolve(value) if how == "const" else (UNKNOWN, None)
        return (UNKNOWN, None)

    def _identifier(self, node: Node) -> tuple[str, str | None]:
        name = _text(node).removeprefix("@")
        declared = _declared(node, name)
        if declared is not None:
            type_node, value, constant, _origin = declared
            simple = _simple_type(type_node)
            if constant and value is not None:
                return self.resolve(value)
            if simple == "var":
                if value is not None and self.resolve(value)[0] == NONSTRING:
                    return (NONSTRING, None)
                return (UNKNOWN, None)
            if simple is None or simple in _STRING_TYPES:
                return (UNKNOWN, None)
            return (NONSTRING, None)
        found, type_node, _value_ = _member_type(node, name)
        if found:
            simple = _simple_type(type_node)
            if simple is not None and simple != "var" and simple not in _STRING_TYPES:
                return (NONSTRING, None)
        # A member of an enclosing type, innermost first.
        owner = node.parent
        while owner is not None:
            if owner.type in _TYPES:
                how, value = self.member(owner, name)
                if how == "const":
                    return self.resolve(value)
                if how == "other":
                    return (UNKNOWN, None)
            owner = owner.parent
        return (UNKNOWN, None)

    def receiver_kind(self, receiver: Node | None) -> bool | None:
        """Whether an indexer's receiver is a configuration (``True``), is
        not one (``False``), or may be (``None``)."""
        if receiver is None:
            return None
        if receiver.type in ("parenthesized_expression", "postfix_unary_expression", "await_expression") and receiver.named_children:
            return self.receiver_kind(receiver.named_children[0])
        if receiver.type == "invocation_expression":
            function = receiver.child_by_field_name("function")
            name = function.child_by_field_name("name") if function is not None and function.type == "member_access_expression" else function
            if name is not None and name.type == "generic_name":
                name = name.named_children[0] if name.named_children else None
            if name is None:
                return None
            called = _text(name)
            if called in ("GetSection", "GetRequiredSection"):
                return True
            if called in ("Build", "GetRequiredService", "GetService") or called in self.config_methods:
                return None
            return False  # a library or checkout call that returns no configuration
        if receiver.type == "member_access_expression" and not (
            (inner := receiver.child_by_field_name("expression")) is not None and inner.type == "this_expression"
        ):
            name = receiver.child_by_field_name("name")
            if name is None:
                return None
            if _text(name) == "Configuration":
                return True
            return None if _text(name) in self.config_members else False
        if receiver.type in ("array_creation_expression", "implicit_array_creation_expression", "string_literal",
                             "interpolated_string_expression", "object_creation_expression"):
            return False
        if receiver.type == "element_access_expression":
            collection = receiver.child_by_field_name("expression")
            inner = self.receiver_kind(collection)
            if inner:
                return False  # a configuration's indexer gives a string
            # Another collection's element is a configuration only where the
            # collection's own source spells one.
            return None if self.spells_taint(collection) else False
        if receiver.type == "member_access_expression" and (inner := receiver.child_by_field_name("expression")) is not None and inner.type == "this_expression":
            receiver = receiver.child_by_field_name("name")
        if receiver is not None and receiver.type == "identifier":
            declared = _declared(receiver, _text(receiver).removeprefix("@"))
            if declared is None:
                found, type_node, value = _member_type(receiver, _text(receiver).removeprefix("@"))
                if not found:
                    # A top-level program's implicit `string[] args`.
                    top = receiver
                    while top.parent is not None and top.type != "global_statement":
                        top = top.parent
                    return False if top.type == "global_statement" and _text(receiver) == "args" else None
                declared = (type_node, value, False, receiver)
            type_node, value, _constant, origin = declared
            simple = _simple_type(type_node)
            if simple == "var":
                if value is None:
                    return None if self.spells_taint(origin) else False
                if value.type in ("object_creation_expression",):
                    return _simple_type(value.child_by_field_name("type")) in CONFIG_TYPES
                kind = self.receiver_kind(value)
                return None if kind is None and self.spells_taint(value) else kind if kind is not None else False
            if simple is None:
                # Deconstructed, a pattern's, a loop's: its value comes from what declares it.
                return None if self.spells_taint(origin) else False
            if simple == "dynamic":
                return None
            return simple in CONFIG_TYPES
        return None


def _holds_config(type_node: Node | None) -> bool:
    """Whether a declared type mentions a configuration type anywhere (a
    generic argument, a tuple element), or is ``dynamic``, whose indexer may
    be a configuration's."""
    if type_node is None:
        return False
    text = _text(type_node)
    return text == "dynamic" or any(re.search(rf"\b{t}\b", text) for t in CONFIG_TYPES)


def _member_type(node: Node, name: str) -> tuple[bool, Node | None, Node | None]:
    """``(found, type, initializer)`` of a field or property ``name`` of a
    type enclosing ``node``, innermost first."""
    owner = node.parent
    while owner is not None:
        if owner.type in _TYPES:
            body = owner.child_by_field_name("body")
            for member in body.named_children if body is not None else []:
                if member.type == "field_declaration":
                    variable = next((c for c in member.named_children if c.type == "variable_declaration"), None)
                    for declarator in (d for d in (variable.named_children if variable is not None else []) if d.type == "variable_declarator"):
                        declared = declarator.child_by_field_name("name")
                        if declared is not None and _text(declared) == name:
                            return True, variable.child_by_field_name("type"), _initializer(declarator)
                elif member.type == "property_declaration":
                    declared = member.child_by_field_name("name")
                    if declared is not None and _text(declared) == name:
                        return True, member.child_by_field_name("type"), None
                elif member.type in (*_TYPES, "method_declaration", "event_field_declaration", "event_declaration"):
                    declared = member.child_by_field_name("name")
                    if declared is not None and _text(declared) == name:
                        return True, None, None
            # A primary constructor's parameter.
            parameters = next((c for c in owner.children if c.type == "parameter_list"), None)
            for parameter in parameters.named_children if parameters is not None else []:
                if parameter.type == "parameter" and (n := parameter.child_by_field_name("name")) is not None and _text(n) == name:
                    return True, parameter.child_by_field_name("type"), None
        owner = owner.parent
    return False, None, None


def _initializer(declarator: Node) -> Node | None:
    name = declarator.child_by_field_name("name")
    for child in declarator.named_children:
        if name is not None and child.id == name.id:
            continue
        if child.type == "equals_value_clause":
            return child.named_children[0] if child.named_children else None
        if child.type not in ("identifier", "bracketed_argument_list"):
            return child
    return None


def _declared(node: Node, name: str) -> tuple[Node | None, Node | None, bool, Node] | None:
    """``(type, initializer, const)`` of the parameter or local ``name`` in
    scope at ``node``, innermost first; ``None`` when none is."""
    current = node.parent
    while current is not None:
        if current.type in _SCOPES:
            parameters = current.child_by_field_name("parameters") or next(
                (c for c in current.children if c.type == "parameter_list"), None
            )
            if parameters is not None and parameters.type == "implicit_parameter" and _text(parameters) == name:
                return (None, None, False, _lambda_source(current))
            for parameter in (parameters.named_children if parameters is not None else []):
                if parameter.type == "parameter" and (n := parameter.child_by_field_name("name")) is not None and _text(n) == name:
                    type_node = parameter.child_by_field_name("type")
                    if type_node is None and current.type == "lambda_expression":
                        return (None, None, False, _lambda_source(current))
                    return (type_node, None, False, parameter)
            if current.type == "lambda_expression":
                for child in current.children:
                    if child.type == "identifier" and _text(child) == name:
                        return (None, None, False, current)
            # `out var x` or a pattern's variable anywhere in an expression body.
            for child in _walk(current):
                if child.type in ("declaration_expression", "declaration_pattern", "var_pattern") and any(
                    c.type == "identifier" and _text(c) == name for c in child.named_children
                ):
                    holder = child
                    while holder.parent is not None and holder.parent.type in ("argument", "argument_list", "parenthesized_variable_designation"):
                        holder = holder.parent
                    return (child.child_by_field_name("type"), None, False, holder.parent or holder)
        if current.type in ("block", "switch_section", "compilation_unit", "global_statement"):
            for statement in current.named_children:
                found = _local(statement, name)
                if found is not None:
                    return found
        if current.type in ("for_statement", "foreach_statement", "using_statement", "catch_clause", "fixed_statement"):
            for child in current.children:
                found = _local(child, name)
                if found is not None:
                    return found
            if current.type == "foreach_statement":
                left = current.child_by_field_name("left")
                if left is not None and left.type == "identifier" and _text(left) == name:
                    return (current.child_by_field_name("type"), None, False, _header(current))
                if left is not None and any(c.type == "identifier" and _text(c) == name for c in _walk(left)):
                    return (None, None, False, _header(current))
            if current.type == "catch_clause":
                for c in _walk(current):
                    if c.type == "catch_declaration" and (n := c.child_by_field_name("name")) is not None and _text(n) == name:
                        return (c.child_by_field_name("type"), None, False, c)
        if current.type in _TYPES:
            return None
        current = current.parent
    return None


#: Moq calls whose lambda is an expression describing a member, never run.
_MOCK_EXPRESSIONS = frozenset({"Setup", "SetupGet", "SetupSet", "SetupSequence", "Verify", "VerifyGet", "VerifySet"})


def _in_mock_expression(node: Node) -> bool:
    """Whether ``node`` sits in a lambda handed to a Moq ``Setup…``/
    ``Verify…``: an expression tree naming a member, which reads nothing."""
    current = node.parent
    while current is not None:
        if current.type == "lambda_expression":
            call = _lambda_source(current)
            if call != current and call.type == "invocation_expression" and (
                _call_name_of(call) in _MOCK_EXPRESSIONS
                or (_call_name_of(call) == "Of" and _receiver(call) is not None and _text(_receiver(call)) in ("Mock", "Moq.Mock"))
            ):
                return True
        current = current.parent
    return False


def _lambda_source(lambda_: Node) -> Node:
    """What gives an untyped lambda parameter its value: the call the lambda
    is handed to (its receiver and arguments), or the lambda itself."""
    holder = lambda_.parent
    while holder is not None and holder.type in ("argument", "argument_list", "parenthesized_expression"):
        holder = holder.parent
    return holder if holder is not None and holder.type == "invocation_expression" else lambda_


def _header(statement: Node) -> Node:
    """A loop's or `using`'s header, without its body: what gives its variables their values."""
    return statement.child_by_field_name("right") or statement


def _local(statement: Node, name: str) -> tuple[Node | None, Node | None, bool, Node] | None:
    if statement.type == "global_statement" and statement.named_children:
        statement = statement.named_children[0]
    if statement.type == "local_function_statement":
        declared = statement.child_by_field_name("name")
        return (None, None, False, statement) if declared is not None and _text(declared) == name else None
    variable = statement if statement.type == "variable_declaration" else next(
        (c for c in statement.named_children if c.type == "variable_declaration"), None
    ) if statement.type in ("local_declaration_statement", "using_statement", "for_statement", "fixed_statement") else None
    if variable is None:
        # `out var x`, pattern variables: a value this cannot see.
        for child in _walk(statement):
            if child.type in ("declaration_expression", "declaration_pattern", "recursive_pattern", "var_pattern"):
                if any(c.type == "identifier" and _text(c) == name for c in _walk(child)):
                    return (None, None, False, statement)
        return None
    constant = any(_text(c) == "const" for c in statement.children if c.type == "modifier")
    for declarator in (d for d in variable.named_children if d.type == "variable_declarator"):
        declared = declarator.child_by_field_name("name")
        if declared is not None and _text(declared) == name:
            return (variable.child_by_field_name("type"), _initializer(declarator), constant, statement)
        pattern = next((c for c in declarator.named_children if c.type == "tuple_pattern"), None)
        if pattern is not None and any(c.type == "identifier" and _text(c) == name for c in _walk(pattern)):
            return (None, None, False, statement)  # deconstructed: typed by what it deconstructs
    for child in _walk(statement):
        if child.type in ("declaration_expression", "declaration_pattern", "var_pattern"):
            if any(c.type == "identifier" and _text(c) == name for c in _walk(child)):
                return (None, None, False, statement)
    return None


def _literal(node: Node) -> str | None:
    """The value of a string literal, or ``None`` when it holds an escape
    this does not decode."""
    text = _text(node)
    if node.type == "verbatim_string_literal":
        return text[2:-1].replace('""', '"') if text.startswith('@"') and text.endswith('"') else None
    if node.type == "raw_string_literal":
        quotes = (len(text) - len(text.lstrip('"')))
        if "\n" in text or quotes < 3:
            return None
        return text[quotes:-quotes]
    if len(text) < 2 or not text.startswith('"') or not text.endswith('"'):
        return None
    inner = text[1:-1]
    if "\\" in inner:
        if re.fullmatch(r'(?:[^\\]|\\[\\"\'])*', inner) is None:
            return None
        inner = re.sub(r"\\(.)", r"\1", inner)
    return inner


def _arguments(call: Node) -> list[Node]:
    arguments = call.child_by_field_name("arguments") or next((c for c in call.children if c.type == "argument_list"), None)
    return [a for a in (arguments.named_children if arguments is not None else []) if a.type == "argument"]


def _named(argument: Node) -> bool:
    return argument.child_by_field_name("name") is not None or any(c.type == "name_colon" for c in argument.children)


def _value(argument: Node) -> Node | None:
    named = [c for c in argument.named_children if c.type != "name_colon"]
    if argument.child_by_field_name("name") is not None:
        named = named[1:]
    return named[-1] if named else None


def _inside(spans: list[tuple[int, int]], start: int, end: int) -> bool:
    return any(a <= start and end <= b for a, b in spans)


def in_process(repo_dir: str, bindings: set[str]):
    """Which C# files can run in a process that binds the options class: a
    file of a project in the dependency closure of any project that
    references (or is) a project holding one of the ``bindings``, or any
    file when the project graph cannot be trusted. A file no project
    compiles runs nowhere."""
    from flag_cleanup import csharp_family, cross_file_csharp as xcs

    graph = csharp_family.project_graph(repo_dir)
    projects = xcs._project_dirs(repo_dir)
    homes = {p for b in bindings for p in csharp_family._enclosing(b, projects, repo_dir)}
    if graph is None or not homes or _shared_sources(repo_dir):
        return lambda _path: True

    def reaches(project) -> bool:
        pending, seen = [project], set()
        while pending:
            current = pending.pop()
            if current in homes:
                return True
            if current in seen:
                continue
            seen.add(current)
            pending.extend(graph.get(current, ()))
        return False

    closure: set = set()
    pending = [p for p in projects if reaches(p)]
    while pending:
        current = pending.pop()
        if current in closure:
            continue
        closure.add(current)
        pending.extend(graph.get(current, ()))

    def relevant(path: str) -> bool:
        # A file no project compiles (none holds it, none links it in by
        # `<Compile Include>`, which the trusted graph records) never runs,
        # unless it is an app of its own (`dotnet run app.cs`).
        enclosing = csharp_family._enclosing(path, projects, repo_dir)
        if not enclosing:
            return _file_based_app(path)
        return any(p in closure for p in enclosing)

    return relevant


_APP_DIRECTIVE = re.compile(rb"^\s*#:", re.MULTILINE)


def _file_based_app(path: str) -> bool:
    """Whether a C# file no project holds runs as an app of its own: it
    carries a ``#:package``/``#:project``/``#:sdk`` directive, or has
    top-level statements (``dotnet run file.cs``). Unreadable counts."""
    try:
        data = Path(path).read_bytes()
    except OSError:
        return True
    if _APP_DIRECTIVE.search(data):
        return True
    root = _parse(data.decode("utf-8-sig", "replace"), "csharp")
    return root.has_error or any(c.type == "global_statement" for c in root.named_children)


def _shared_sources(repo_dir: str) -> bool:
    """Whether a project may compile files the project graph does not
    place: a shared project (any ``.projitems`` or ``.shproj``), a project
    importing any file other than a ``.props`` or ``.targets``, or an SDK
    other than Microsoft's (``Sdk="…"``, ``<Import Sdk="…">``, ``<Sdk
    Name="…">``), an in-repo one included."""
    import subprocess

    root = source_index.checkout_root(repo_dir)
    try:
        listed = subprocess.run(
            ["git", "-C", root, "ls-files", "--cached", "--others", "--", "*.projitems", "*.shproj"],
            capture_output=True, check=True,
        ).stdout
    except (OSError, subprocess.CalledProcessError):
        return True
    if listed.strip():
        return True
    for project in source_index.files(repo_dir, {".csproj", ".props", ".targets"}, with_ignored=True):
        try:
            text = Path(project.resolved).read_text(encoding="utf-8", errors="replace")
        except OSError:
            return True
        for match in re.finditer(r"<Import\b[^>]*\bProject\s*=\s*[\"']([^\"']*)[\"']", text, re.IGNORECASE):
            if project.path.name.endswith(".csproj") and not match.group(1).lower().endswith((".props", ".targets")):
                return True
        # An SDK may add compile items of its own: only Microsoft's are known
        # not to (an in-repo SDK, or another vendor's, may glob anything).
        for match in re.finditer(r"\bSdk\s*=\s*[\"']([^\"']*)[\"']|<Sdk\b[^>]*\bName\s*=\s*[\"']([^\"']*)[\"']", text, re.IGNORECASE):
            for sdk in (match.group(1) or match.group(2) or "").split(";"):
                name = sdk.strip().split("/", 1)[0]
                if name and not name.startswith("Microsoft."):
                    return True
    return False


def closed_keys(
    repo_dir: str, skip: dict[str, list[tuple[int, int]]], deleted: set[str], relevant=lambda _path: True
) -> tuple[list[Read] | None, str]:
    """Every configuration key the checkout reads, with where, or ``(None,
    why)`` when some read's key cannot be evaluated. ``skip`` holds byte
    spans (of the whole file, a byte-order mark included) to leave out, by
    resolved path, ``deleted`` the resolved paths of files this run
    deletes, and ``relevant`` says which files can run where the section is
    bound (:func:`in_process`)."""
    roots: dict[str, Node] = {}
    offsets: dict[str, int] = {}
    for listed in source_index.files(repo_dir, {".cs"}, with_ignored=True):
        resolved = str(Path(listed.resolved))
        if resolved in deleted or not relevant(resolved):
            continue
        try:
            data = Path(resolved).read_bytes()
        except OSError:
            return None, f"{listed.path}: could not be read"
        offset = 3 if data.startswith(b"\xef\xbb\xbf") else 0
        try:
            text = data[offset:].decode("utf-8")
        except UnicodeDecodeError:
            return None, f"{listed.path}: is not UTF-8"
        root = _parse(text, "csharp")
        if root.has_error and _WORDS.search(data):
            return None, f"{listed.path}: does not parse whole"
        roots[resolved] = root
        offsets[resolved] = offset
    checkout = _Checkout(roots)
    own_methods = {
        _text(n) for root in roots.values() for m in _walk(root)
        if m.type in ("method_declaration", "local_function_statement") and (n := m.child_by_field_name("name")) is not None
    }
    flow = _Flow(checkout, roots, repo_dir)
    reads, why = flow.check(skip, offsets)
    if reads is None:
        return None, why
    for resolved, root in roots.items():
        data_words = root.text or b""  # root-text-ok: a word search, no offsets
        spans = skip.get(resolved, [])
        offset = offsets[resolved]
        if _KEY_NAME.search(data_words):
            for node in _walk(root):
                if node.type == "attribute" and _simple_type(node.child_by_field_name("name")) in ("ConfigurationKeyName", "ConfigurationKeyNameAttribute"):
                    return None, f"{_rel(resolved, repo_dir)}:{node.start_point[0] + 1}: [ConfigurationKeyName] renames a key the binder reads"
        if not (_WORDS.search(data_words) or _ENVIRONMENT.search(data_words)):
            continue
        tainted = checkout.tainted(root)

        def where(node: Node) -> str:
            return f"{_rel(resolved, repo_dir)}:{node.start_point[0] + 1}"

        for node in _walk(root):
            if spans and _inside(spans, node.start_byte + offset, node.end_byte + offset):
                continue
            if node.type in ("invocation_expression", "element_access_expression") and _in_mock_expression(node):
                continue
            if node.type == "invocation_expression":
                name = _call_name_of(node)
                receiver = _receiver(node)
                if name in ("GetEnvironmentVariable", "GetEnvironmentVariables") and receiver is not None and _text(receiver).rsplit(".", 1)[-1] == "Environment":
                    arguments = _arguments(node)
                    keys = flow.keys(_value(arguments[0])) if name == "GetEnvironmentVariable" and arguments else None
                    if keys is None:
                        return None, f"{where(node)}: an environment variable read this cannot evaluate"
                    reads += [Read(k.replace("__", ":"), resolved, node.start_point[0] + 1) for k in sorted(keys)]
                    continue
                if name not in (_KEYED | {"GetValue", "GetSection", "GetRequiredSection"}):
                    continue
                if receiver is None:
                    if name in own_methods:
                        continue  # the checkout's own method of the name, judged where it reads
                    return None, f"{where(node)}: a configuration read on a receiver this cannot see ({' '.join(_text(node).split())[:80]})"
                if flow.pre(receiver) is not _NOT or _text(receiver).rsplit(".", 1)[-1] in _STATIC_HOSTS:
                    continue  # a configuration value: judged by its uses
                kind = checkout.receiver_kind(receiver)
                if kind is False or (kind is None and not tainted):
                    continue
                return None, f"{where(node)}: a configuration read on a value of unknown origin ({' '.join(_text(node).split())[:80]})"
            elif node.type == "element_access_expression":
                receiver = node.child_by_field_name("expression")
                if receiver is None or flow.pre(receiver) is not _NOT:
                    continue
                subscript = node.child_by_field_name("subscript") or next(
                    (c for c in node.children if c.type == "bracketed_argument_list"), None
                )
                items = [a for a in (subscript.named_children if subscript is not None else []) if a.type == "argument"]
                if len(items) != 1 or checkout.resolve(_value(items[0]))[0] == NONSTRING:
                    continue
                kind = checkout.receiver_kind(receiver)
                if kind is False or (kind is None and not tainted):
                    continue
                return None, (
                    f"{where(node)}: an indexer on a value that may be a configuration of unknown origin "
                    f"({' '.join(_text(node).split())[:80]})"
                )
    return reads, ""


def _rel(path: str, repo_dir: str) -> str:
    try:
        return str(Path(path).relative_to(Path(repo_dir).resolve()))
    except ValueError:
        return path


def _call_name_of(call: Node) -> str:
    function = call.child_by_field_name("function")
    name = function.child_by_field_name("name") if function is not None and function.type == "member_access_expression" else function
    if name is not None and name.type == "generic_name" and name.named_children:
        name = name.named_children[0]
    return _text(name) if name is not None else ""


def _call_keys(call: Node, checkout: _Checkout) -> list[tuple[str, str | None, Node]] | None:
    """The keys a configuration-reading call takes, each as ``(status,
    value, node)``; ``None`` when the call reads none."""
    function = call.child_by_field_name("function")
    if function is None:
        return None
    receiver = None
    if function.type == "member_access_expression":
        receiver = function.child_by_field_name("expression")
        name_node = function.child_by_field_name("name")
    elif function.type == "member_binding_expression":
        name_node = function.child_by_field_name("name") or (function.named_children[-1] if function.named_children else None)
    else:
        name_node = function
    if name_node is None:
        return None
    generic = name_node.type == "generic_name"
    method = _text(name_node.named_children[0]) if generic and name_node.named_children else _text(name_node)
    arguments = _arguments(call)
    if not arguments:
        return None
    if any(_named(a) for a in arguments) and method in (_KEYED | {"GetValue", "Bind", "Configure", "AddOptions", "Get"}):
        # Named arguments: every string one may be the key.
        found = [(*checkout.resolve(_value(a)), a) for a in arguments]
        return [(s, v, n) for s, v, n in found if s != NONSTRING] or None

    def first(index: int = 0) -> list[tuple[str, str | None, Node]]:
        status, value = checkout.resolve(_value(arguments[index]))
        if method == "GetConnectionString" and status == KEY:
            value = f"ConnectionStrings:{value}"
        return [(status, value, arguments[index])]

    if method in _KEYED:
        found = first()
        return None if found[0][0] == NONSTRING else found
    if method == "GetValue":
        if generic:
            found = first()
            return None if found[0][0] == NONSTRING else found
        # A one-argument `GetValue(obj)` is reflection's (`GetValue<T>(key)`
        # cannot infer `T`); `GetValue(Type, key[, default])` takes the key
        # second; `GetValue(key, default)` infers `T` and takes it first.
        if len(arguments) < 2:
            return None
        status, _value_ = checkout.resolve(_value(arguments[0]))
        found = first(1) if status == NONSTRING else first()
        return None if found[0][0] == NONSTRING else found
    if method == "Bind":
        if len(arguments) < 2:
            return None
        status, _value_ = checkout.resolve(_value(arguments[0]))
        if status == NONSTRING:
            return first(1) if len(arguments) >= 3 else None
        return first()
    if method in ("Configure", "AddOptions") and generic:
        found = first()
        return None if found[0][0] == NONSTRING else found
    if method == "Get" and not generic and len(arguments) == 1:
        if receiver is None or receiver.type != "identifier":
            return None
        declared = _declared(receiver, _text(receiver))
        simple = _simple_type(declared[0]) if declared is not None else None
        if simple not in _MONITORS:
            return None
        found = first()
        return None if found[0][0] == NONSTRING else found
    return None


def reads_section(reads: list[Read], section: str, knob: str | None = None) -> Read | None:
    """The first read whose key may read ``section`` (``A:B``), or only its
    key ``knob`` when one is given: the key is that path, a key under it,
    or a section around it, ignoring case. Every key is a whole path from
    the root: a read on a section whose own key is not known opened the
    world before this is asked."""
    wanted = [p.lower() for p in section.split(":") if p] + ([knob.lower()] if knob else [])
    for read in reads:
        parts = [p.lower() for p in read.key.split(":")] if read.key else []
        if not parts:
            return read  # the root, which holds every section
        shared = min(len(parts), len(wanted))
        if parts[:shared] == wanted[:shared]:
            return read
    return None


# --- keys handed through a private method's parameter --------------------------


def _outermost(node: Node) -> Node | None:
    found = None
    current = node.parent
    while current is not None:
        if current.type in _TYPES:
            found = current
        current = current.parent
    return found


def _modifier_words(node: Node) -> set[str]:
    return {_text(c) for c in node.children if c.type == "modifier"}


def _private_member(node: Node) -> bool:
    return not _modifier_words(node) & {"public", "internal", "protected"}


def parameter_values(checkout: _Checkout, key: Node) -> set[str] | None:
    """The keys an identifier ``key`` may hold when it is a parameter of a
    private method of a non-``partial`` type every mention of which, in
    its outermost type's text, is a plain call whose argument there
    evaluates (:meth:`_Checkout.resolve`, or :func:`_table_values` for a
    loop variable's member); ``None`` otherwise."""
    if key.type != "identifier":
        return None
    name = _text(key)
    method = key.parent
    while method is not None and method.type not in _SCOPES:
        method = method.parent
    if method is None or method.type != "method_declaration":
        return None
    parameters = method.child_by_field_name("parameters")
    listed = [p for p in (parameters.named_children if parameters is not None else []) if p.type == "parameter"]
    position = next(
        (i for i, p in enumerate(listed) if (n := p.child_by_field_name("name")) is not None and _text(n) == name), None
    )
    if position is None:
        return None
    parameter = listed[position]
    if any(c.type == "equals_value_clause" or _text(c) in ("ref", "out", "in", "params", "this", "=") for c in parameter.children):
        return None
    if _simple_type(parameter.child_by_field_name("type")) not in _STRING_TYPES:
        return None
    words = _modifier_words(method)
    if not _private_member(method) or words & {"virtual", "override", "abstract", "extern", "partial"}:
        return None
    if method.child_by_field_name("type_parameters") is not None or any(c.type == "type_parameter_list" for c in method.children):
        return None
    # The parameter is never written in the method.
    body = method.child_by_field_name("body") or next((c for c in method.children if c.type == "arrow_expression_clause"), None)
    for node in _walk(body) if body is not None else []:
        if node.type == "assignment_expression" and _text(node.child_by_field_name("left") or node) == name:
            return None
        if node.type in ("prefix_unary_expression", "postfix_unary_expression") and name in _text(node):
            return None
        if node.type == "argument" and any(_text(c) in ("ref", "out") for c in node.children) and name in _text(node):
            return None
    owner = _outermost(method)
    if owner is None or any("partial" in _modifier_words(t) for t in _walk(owner) if t.type in _TYPES):
        return None
    method_name = _text(method.child_by_field_name("name") or method)
    if sum(
        1 for m in _walk(owner) if m.type == "method_declaration" and _text(m.child_by_field_name("name") or m) == method_name
    ) != 1:
        return None
    values: set[str] = set()
    calls = 0
    for mention in _walk(owner):
        if mention.type != "identifier" or _text(mention) != method_name:
            continue
        if mention.parent is not None and mention.parent.id == method.id:
            continue  # the declaration's own name
        call = mention.parent
        if call is not None and call.type == "member_access_expression":
            receiver = call.child_by_field_name("expression")
            if receiver is None or receiver.type != "this_expression" or call.child_by_field_name("name") != mention:
                return None
            call = call.parent
        if call is None or call.type != "invocation_expression" or call.child_by_field_name("function") not in (mention, mention.parent):
            return None  # a method group, or something else of the name
        arguments = _arguments(call)
        if len(arguments) != len(listed) or any(_named(a) for a in arguments):
            return None
        held = _argument_values(checkout, _value(arguments[position]))
        if held is None:
            return None
        values |= held
        calls += 1
    return values if calls else None


def _argument_values(checkout: _Checkout, argument: Node | None) -> set[str] | None:
    status, value = checkout.resolve(argument)
    if status == KEY:
        return {value or ""}
    if argument is None or argument.type != "member_access_expression":
        return None
    variable = argument.child_by_field_name("expression")
    member = argument.child_by_field_name("name")
    if variable is None or variable.type != "identifier" or member is None or member.type != "identifier":
        return None
    loop = variable.parent
    while loop is not None and not (
        loop.type == "foreach_statement"
        and (left := loop.child_by_field_name("left")) is not None
        and left.type == "identifier"
        and _text(left) == _text(variable)
    ):
        if loop.type in _SCOPES:
            return None
        loop = loop.parent
    if loop is None:
        return None
    return _table_values(checkout, loop, _text(member))


def _table_values(checkout: _Checkout, loop: Node, member: str) -> set[str] | None:
    """The values of ``member`` over every element ``loop`` iterates: a
    private ``static readonly`` table of the outermost type (or ``A.Concat(B)``
    of two), whose every mention is such a loop's collection, built from
    literal elements whose ``member`` evaluates."""
    collection = loop.child_by_field_name("right")
    fields = _table_fields(collection)
    if fields is None:
        return None
    owner = _outermost(loop)
    if owner is None:
        return None
    values: set[str] = set()
    for field_name in fields:
        found = _table(checkout, owner, field_name, member)
        if found is None:
            return None
        values |= found
    return values


def _table_fields(collection: Node | None) -> list[str] | None:
    if collection is None:
        return None
    if collection.type == "identifier":
        return [_text(collection)]
    if collection.type == "invocation_expression":
        function = collection.child_by_field_name("function")
        if function is None or function.type != "member_access_expression":
            return None
        name = function.child_by_field_name("name")
        receiver = function.child_by_field_name("expression")
        arguments = _arguments(collection)
        if name is None or _text(name) != "Concat" or len(arguments) != 1 or _named(arguments[0]):
            return None
        left, right = _table_fields(receiver), _table_fields(_value(arguments[0]))
        return left + right if left is not None and right is not None else None
    return None


def _table(checkout: _Checkout, owner: Node, field_name: str, member: str) -> set[str] | None:
    declarations = []
    for node in _walk(owner):
        if node.type != "field_declaration":
            continue
        variable = next((c for c in node.named_children if c.type == "variable_declaration"), None)
        for declarator in (d for d in (variable.named_children if variable is not None else []) if d.type == "variable_declarator"):
            if (n := declarator.child_by_field_name("name")) is not None and _text(n) == field_name:
                declarations.append((node, variable, declarator))
    if len(declarations) != 1:
        return None
    field, variable, declarator = declarations[0]
    words = _modifier_words(field)
    if not {"static", "readonly"} <= words or not _private_member(field):
        return None
    # Every mention is a loop's collection, alone or through `Concat`: no
    # element is written, and the table goes nowhere else.
    for mention in _walk(owner):
        if mention.type != "identifier" or _text(mention) != field_name or mention.id == (declarator.child_by_field_name("name") or declarator).id:
            continue
        holder = mention
        while holder.parent is not None and (
            holder.parent.type in ("argument", "argument_list")
            or (holder.parent.type == "member_access_expression" and holder.parent.child_by_field_name("expression") == holder)
            or (holder.parent.type == "invocation_expression" and _table_fields(holder.parent) is not None)
        ):
            holder = holder.parent
        loop = holder.parent
        if loop is None or loop.type != "foreach_statement" or loop.child_by_field_name("right") != holder or _table_fields(holder) is None:
            return None
    element_type = variable.child_by_field_name("type")
    elements = _elements(_initializer(declarator))
    if elements is None:
        return None
    values: set[str] = set()
    for element in elements:
        value = _element_member(checkout, element, element_type, member)
        if value is None:
            return None
        values.add(value)
    return values


def _elements(initializer: Node | None) -> list[Node] | None:
    """The literal elements of a table's initializer: a collection
    expression, ``new[] { … }``, ``new T[] { … }`` or ``new List<T> { … }``
    (target-typed too)."""
    if initializer is None:
        return None
    if initializer.type == "collection_expression":
        items = []
        for element in initializer.named_children:
            inner = element.named_children[0] if element.type == "collection_element" and element.named_children else element
            if inner.type != "expression_element" or not inner.named_children:
                return None  # a spread
            items.append(inner.named_children[0])
        return items
    if initializer.type in ("array_creation_expression", "implicit_array_creation_expression",
                            "object_creation_expression", "implicit_object_creation_expression"):
        arguments = initializer.child_by_field_name("arguments") or next(
            (c for c in initializer.children if c.type == "argument_list"), None
        )
        if arguments is not None and arguments.named_children:
            return None  # a capacity or a source collection
        listed = initializer.child_by_field_name("initializer") or next(
            (c for c in initializer.children if c.type == "initializer_expression"), None
        )
        if listed is None:
            return None
        return list(listed.named_children)
    return None


def _element_type_node(declared: Node | None) -> Node | None:
    while declared is not None and declared.type in ("qualified_name", "alias_qualified_name"):
        declared = declared.child_by_field_name("name")
    if declared is None:
        return None
    if declared.type == "array_type":
        return declared.child_by_field_name("type")
    if declared.type == "generic_name":
        arguments = next((c for c in declared.named_children if c.type == "type_argument_list"), None)
        listed = arguments.named_children if arguments is not None else []
        return listed[0] if len(listed) == 1 and _text(declared.named_children[0]) in ("List", "IReadOnlyList", "IReadOnlyCollection", "IEnumerable", "ImmutableArray") else None
    return None


def _element_member(checkout: _Checkout, element: Node, declared: Node | None, member: str) -> str | None:
    element_type = _element_type_node(declared)
    if element_type is None:
        return None
    if element.type == "tuple_expression":
        if element_type.type != "tuple_type":
            return None
        names = [
            _text(n) if (n := e.child_by_field_name("name")) is not None else None
            for e in element_type.named_children if e.type == "tuple_element"
        ]
        items = [a for a in element.named_children if a.type == "argument"]
        if member not in names or len(items) != len(names) or names.count(member) != 1 or any(_named(a) for a in items):
            return None
        status, value = checkout.resolve(_value(items[names.index(member)]))
        return value if status == KEY else None
    if element.type in ("object_creation_expression", "implicit_object_creation_expression"):
        created = element.child_by_field_name("type") if element.type == "object_creation_expression" else element_type
        type_name = _simple_type(created)
        if type_name is None or _simple_type(element_type) != type_name:
            return None
        declarations = checkout.types.get(type_name, [])
        if len(declarations) != 1:
            return None
        record = declarations[0]
        if "sealed" not in _modifier_words(record) or "partial" in _modifier_words(record):
            return None
        arguments = [a for a in (element.child_by_field_name("arguments") or next((c for c in element.children if c.type == "argument_list"), None) or element).named_children if a.type == "argument"] if (element.child_by_field_name("arguments") or next((c for c in element.children if c.type == "argument_list"), None)) is not None else []
        initializer = element.child_by_field_name("initializer") or next((c for c in element.children if c.type == "initializer_expression"), None)
        body = record.child_by_field_name("body")
        members = body.named_children if body is not None else []
        positional = next((c for c in record.children if c.type == "parameter_list"), None)
        if positional is not None and record.type == "record_declaration":
            # A positional record: the parameter of the name, unless its body
            # declares a member of that name itself.
            names = [_text(p.child_by_field_name("name")) for p in positional.named_children if p.type == "parameter"]
            if any(_text(m.child_by_field_name("name") or m) == member for m in members):
                return None
            if member not in names or len(arguments) != len(names) or any(_named(a) for a in arguments) or initializer is not None:
                return None
            status, value = checkout.resolve(_value(arguments[names.index(member)]))
            return value if status == KEY else None
        if positional is not None or arguments or initializer is None:
            return None
        # An object initializer of an `init` auto-property no constructor writes.
        if any(m.type == "constructor_declaration" for m in members):
            return None
        property_ = next(
            (m for m in members if m.type == "property_declaration" and _text(m.child_by_field_name("name") or m) == member), None
        )
        if property_ is None or not _init_auto(property_):
            return None
        assigned = [
            a for a in initializer.named_children
            if a.type == "assignment_expression" and _text(a.child_by_field_name("left") or a) == member
        ]
        if len(assigned) != 1:
            return None
        status, value = checkout.resolve(assigned[0].child_by_field_name("right"))
        return value if status == KEY else None
    return None


def _init_auto(property_: Node) -> bool:
    """``{ get; init; }`` (or ``required``), with no initializer and no bodies."""
    accessors = next((c for c in property_.children if c.type == "accessor_list"), None)
    if accessors is None or any(c.type in ("equals_value_clause", "arrow_expression_clause") for c in property_.children):
        return False
    kinds = []
    for accessor in (a for a in accessors.named_children if a.type == "accessor_declaration"):
        if accessor.child_by_field_name("body") is not None or any(c.type in ("block", "arrow_expression_clause") for c in accessor.children):
            return False
        kinds.append(next((_text(c) for c in accessor.children if _text(c) in ("get", "set", "init")), ""))
    return sorted(kinds) == ["get", "init"]


# --- where configuration values go: a whitelist of uses ------------------------

#: Every path a configuration value may stand for: the root is ``()``, a
#: section its key's parts (lower case). ``None``: not known.
Paths = frozenset | None
_ROOT: frozenset = frozenset({()})
_NOT = "not"  # an expression that is no configuration value
#: Library types whose static methods take a configuration first.
_STATIC_HOSTS = frozenset({"ConfigurationBinder", "ConfigurationExtensions"})
#: Registrations that hand a value to the container, whose consumers are
#: typed parameters, judged where they are used.
_REGISTRATIONS = frozenset(
    {"AddSingleton", "AddScoped", "AddTransient", "TryAddSingleton", "TryAddScoped", "TryAddTransient", "AddConfiguration"}
)
#: Calls on a configuration that read every value under it.
_WHOLE_READS = frozenset({"Get", "GetChildren", "AsEnumerable", "Exists"})
_SECTION_TYPES = frozenset({"IConfigurationSection", "ConfigurationSection"})
_TRANSPARENT = frozenset({"parenthesized_expression", "postfix_unary_expression", "cast_expression", "as_expression"})


def _type_parameter(at: Node, name: str) -> bool:
    """Whether ``name`` is a type parameter of a method or type around ``at``."""
    current = at
    while current is not None:
        listed = current.child_by_field_name("type_parameters") or next(
            (c for c in current.children if c.type == "type_parameter_list"), None
        )
        if listed is not None and any(_text(p.child_by_field_name("name") or p) == name for p in listed.named_children):
            return True
        current = current.parent
    return False


def _filled_elsewhere(member: Node) -> bool:
    """Whether code outside the checkout may give a member its value: a
    member of an interface, an abstract, virtual, override, extern or
    bodiless one, one with an attribute (a framework fills it), or a
    non-private one others may set (a settable property, a field not
    ``readonly``)."""
    words = {_text(c) for c in member.children if c.type == "modifier"}
    owner = member.parent
    while owner is not None and owner.type not in _TYPES:
        owner = owner.parent
    if owner is not None and owner.type == "interface_declaration":
        return True
    if words & {"abstract", "virtual", "override", "extern", "partial"}:
        return True
    if any(c.type == "attribute_list" for c in member.children):
        return True
    if member.type in ("method_declaration", "local_function_statement"):
        return member.child_by_field_name("body") is None and not any(
            c.type in ("block", "arrow_expression_clause") for c in member.children
        )
    if _private_member(member):
        return False
    if member.type == "property_declaration":
        accessors = next((c for c in member.children if c.type == "accessor_list"), None)
        return accessors is not None and any(
            _text(c) in ("set", "init")
            for a in accessors.named_children if a.type == "accessor_declaration"
            and not ({_text(m) for m in a.children if m.type == "modifier"} & {"private"})
            for c in a.children
        )
    if member.type == "field_declaration":
        return "readonly" not in words and "const" not in words
    return False


def _receiver(call: Node) -> Node | None:
    function = call.child_by_field_name("function")
    return function.child_by_field_name("expression") if function is not None and function.type == "member_access_expression" else None


def _owner_name(member: Node) -> str | None:
    owner = member.parent
    while owner is not None and owner.type not in _TYPES:
        owner = owner.parent
    name = owner.child_by_field_name("name") if owner is not None else None
    return _text(name) if name is not None else None


def _created_type(creation: Node) -> str | None:
    """The simple name of the type a ``new T(…)`` creates, or a target-typed
    ``new(…)`` does by its declaration (a local's or field's type, a method's
    return type)."""
    if creation.type == "object_creation_expression":
        return _simple_type(creation.child_by_field_name("type"))
    parent = creation.parent
    if parent is not None and parent.type == "equals_value_clause":
        parent = parent.parent
    if parent is not None and parent.type == "variable_declarator" and parent.parent is not None:
        return _simple_type(parent.parent.child_by_field_name("type"))
    if parent is not None and parent.type in ("arrow_expression_clause", "return_statement"):
        method = parent.parent
        while method is not None and method.type not in _SCOPES:
            method = method.parent
        if method is not None and method.type in ("method_declaration", "local_function_statement"):
            return _simple_type(method.child_by_field_name("returns") or method.child_by_field_name("type"))
    return None


def _join(prefixes: Paths, keys: set[str] | None) -> Paths:
    if prefixes is None or keys is None:
        return None
    return frozenset(p + tuple(k.lower().split(":")) if k else p for p in prefixes for k in keys)


def _union(a: Paths, b: Paths) -> Paths:
    if a is None or b is None:
        return None
    return a | b


class _Flow:
    """Configuration values through the checkout, and every use of each.

    A value is one whose declared type is a configuration type (its
    aliases and checkout subtypes too), a host's ``Configuration``, a
    section a configuration gives, a container lookup of one, a configuration
    builder's ``Build()``, or a checkout local, field, property, parameter or
    method holding or returning one. Each stands for a set of paths
    (:data:`Paths`). A use is one of a short list (:meth:`_use`); every
    other use opens the world."""

    def __init__(self, checkout: _Checkout, roots: dict[str, Node], repo_dir: str):
        self.checkout = checkout
        self.roots = roots
        self.repo_dir = repo_dir
        self.types = set(CONFIG_TYPES)
        self.section_types = set(_SECTION_TYPES)
        #: Configuration builders and managers: their aliases and checkout
        #: subtypes too (`class AppConfigBuilder : ConfigurationBuilder`).
        self.builders = set(self._CONFIG_BUILDERS)
        self._aliases_and_subtypes()
        #: Names declared with a configuration type anywhere (a fast filter).
        self.names: set[str] = set()
        self.symbols: dict[tuple, Paths] = {}
        self.members: dict[str, list[Node]] = {}
        self.methods: dict[str, list[Node]] = {}
        #: Checkout methods (by name) and constructors (by type name) with a
        #: configuration-typed parameter: where an argument may go.
        self.fed_methods: dict[str, list[Node]] = {}
        self.fed_constructors: dict[str, list[Node]] = {}
        self._collect()
        # Only a file spelling one of these words can hold a configuration
        # value: a configuration type (alias or subtype), a host's
        # `Configuration`, a call giving a section or the configuration, or a
        # checkout member or method holding or returning one.
        words = {
            *self.types, "Configuration", "GetSection", "GetRequiredSection", "Build",
            *(k[1] for keys in self.members.values() for k in keys if k[0] == "member"),
            *self.methods,
        }
        taint = re.compile(r"\b(?:" + "|".join(re.escape(w) for w in sorted(words)) + r")\b")
        self.roots = {p: r for p, r in self.roots.items() if taint.search((r.text or b"").decode("utf-8", "replace"))}
        self._pre: dict[int, object] = {}
        self._solve()

    # -- types ----------------------------------------------------------------

    def _aliases_and_subtypes(self) -> None:
        changed = True
        while changed:
            changed = False
            for root in self.roots.values():
                for node in _walk(root):
                    if node.type == "using_directive":
                        alias = node.child_by_field_name("name") or next(
                            (c for c in node.named_children if c.type == "name_equals"), None
                        )
                        target = node.named_children[-1] if node.named_children else None
                        text = _text(node)
                        name = re.match(r"\s*(?:global\s+)?using\s+(?:static\s+)?@?(\w+)\s*=", text)
                        if name and target is not None and _simple_type(target) in self.types and name.group(1) not in self.types:
                            self.types.add(name.group(1))
                            if _simple_type(target) in self.section_types:
                                self.section_types.add(name.group(1))
                            changed = True
                        if name and target is not None and _simple_type(target) in self.builders and name.group(1) not in self.builders:
                            self.builders.add(name.group(1))
                            changed = True
                    elif node.type in _TYPES and (n := node.child_by_field_name("name")) is not None and _text(n) not in self.types:
                        bases = next((c for c in node.children if c.type == "base_list"), None)
                        listed = [_simple_type(b) for b in (bases.named_children if bases is not None else [])]
                        if any(b in self.types for b in listed):
                            self.types.add(_text(n))
                            if any(b in self.section_types for b in listed):
                                self.section_types.add(_text(n))
                            changed = True
                    if node.type in _TYPES and (n := node.child_by_field_name("name")) is not None and _text(n) not in self.builders:
                        bases = next((c for c in node.children if c.type == "base_list"), None)
                        if any(_simple_type(b) in self.builders for b in (bases.named_children if bases is not None else [])):
                            self.builders.add(_text(n))
                            changed = True

    def typed(self, type_node: Node | None) -> bool:
        return _simple_type(type_node) in self.types

    # -- symbols --------------------------------------------------------------

    def _collect(self) -> None:
        for root in self.roots.values():
            for node in _walk(root):
                if node.type == "parameter" and self.typed(node.child_by_field_name("type")):
                    self.names.add(_text(node.child_by_field_name("name") or node))
                elif node.type == "variable_declaration":
                    declared = node.child_by_field_name("type")
                    owner = node.parent
                    for d in (c for c in node.named_children if c.type == "variable_declarator"):
                        name = d.child_by_field_name("name")
                        if name is None:
                            continue
                        if owner is not None and owner.type == "field_declaration":
                            if self.typed(declared):
                                self.members.setdefault(_text(name), []).append(self._member_key(owner, _text(name)))
                                self.names.add(_text(name))
                        elif self.typed(declared) or _simple_type(declared) in ("var", "dynamic"):
                            self.names.add(_text(name))
                elif node.type == "property_declaration" and self.typed(node.child_by_field_name("type")):
                    name = node.child_by_field_name("name")
                    if name is not None:
                        self.members.setdefault(_text(name), []).append(self._member_key(node, _text(name)))
                        self.names.add(_text(name))
                if node.type in ("method_declaration", "local_function_statement", "constructor_declaration"):
                    returns = node.child_by_field_name("returns") or node.child_by_field_name("type")
                    name = node.child_by_field_name("name")
                    if name is not None and node.type != "constructor_declaration" and self.typed(returns):
                        self.methods.setdefault(_text(name), []).append(node)
                    parameters = node.child_by_field_name("parameters")
                    if name is not None and any(
                        p.type == "parameter" and self.typed(p.child_by_field_name("type"))
                        for p in (parameters.named_children if parameters is not None else [])
                    ):
                        table = self.fed_constructors if node.type == "constructor_declaration" else self.fed_methods
                        table.setdefault(_text(name), []).append(node)

    @staticmethod
    def _member_key(member: Node, name: str) -> tuple:
        """A private member is its type's own; any other is known by name
        alone, since a member access cannot be typed here."""
        owner = member.parent
        while owner is not None and owner.type not in _TYPES:
            owner = owner.parent
        if _private_member(member) and owner is not None:
            return ("pmember", owner.id, name)
        return ("member", name)

    def member_keys(self, at: Node, name: str) -> list[tuple]:
        """The member symbols ``name`` may mean at ``at``: every non-private
        one of the name, and a private one of a type enclosing ``at``."""
        keys = []
        enclosing = set()
        current = at.parent
        while current is not None:
            if current.type in _TYPES:
                enclosing.add(current.id)
            current = current.parent
        for key in self.members.get(name, []):
            if key[0] == "member" or key[1] in enclosing:
                keys.append(key)
        return list(dict.fromkeys(keys))

    def symbol(self, identifier: Node) -> tuple | None:
        """The configuration symbol ``identifier`` names, if any."""
        name = _text(identifier).removeprefix("@")
        if name not in self.names and name not in self.members and not self._maybe_dependency(identifier):
            return None
        declared = _declared(identifier, name)
        if declared is not None:
            type_node, value, _constant, origin = declared
            simple = _simple_type(type_node)
            if simple in self.types:
                return ("local", origin.id, name)
            if type_node is None and self._dependency_parameter(identifier, name):
                return ("dependency", name)
            if simple == "var" and value is not None and self.pre(value) is not _NOT:
                return ("local", origin.id, name)
            if simple == "dynamic":
                return ("dynamic", origin.id, name)
            return None
        found, type_node, _value = _member_type(identifier, name)
        if found and self.typed(type_node):
            keys = self.member_keys(identifier, name)
            return ("members", tuple(keys)) if keys else None
        return None

    @staticmethod
    def _maybe_dependency(identifier: Node) -> bool:
        current = identifier.parent
        while current is not None and current.type not in _SCOPES:
            current = current.parent
        return current is not None and current.type == "lambda_expression"

    def _dependency_parameter(self, identifier: Node, name: str) -> bool:
        """An untyped lambda parameter that an options builder's
        ``Configure<TDep>((options, dep) => …)`` (or ``PostConfigure``,
        ``Validate``) fills from the container with a configuration type."""
        lambda_ = identifier.parent
        while lambda_ is not None and lambda_.type != "lambda_expression":
            if lambda_.type in _SCOPES:
                return False
            lambda_ = lambda_.parent
        if lambda_ is None:
            return False
        call = _lambda_source(lambda_)
        if call == lambda_ or _call_name_of(call) not in ("Configure", "PostConfigure", "Validate"):
            return False
        function = call.child_by_field_name("function")
        generic = function.child_by_field_name("name") if function is not None and function.type == "member_access_expression" else function
        arguments = next((c for c in (generic.named_children if generic is not None else []) if c.type == "type_argument_list"), None)
        types = arguments.named_children if arguments is not None else []
        parameters = lambda_.child_by_field_name("parameters")
        names = [_text(p.child_by_field_name("name") or p) for p in (parameters.named_children if parameters is not None else []) if p.type == "parameter"]
        if len(names) != len(types) + 1 or name not in names[1:]:
            return False
        return self.typed(types[names.index(name) - 1])

    def _symbol_paths(self, key: tuple) -> Paths:
        if key[0] == "dependency":
            return _ROOT  # the container's configuration
        if key[0] == "members":
            held: Paths = frozenset()
            for k in key[1]:
                held = _union(held, self.symbols.get(k, frozenset()))
            return held
        return self.symbols.get(key, frozenset())

    # -- what an expression stands for ---------------------------------------

    def pre(self, node: Node | None):
        """``_NOT``, or the paths of the configuration value ``node`` is."""
        if node is None:
            return _NOT
        cached = self._pre.get(node.id, 0)
        if cached != 0:
            return cached
        self._pre[node.id] = _NOT  # a cycle gives nothing new
        found = self._pre_of(node)
        self._pre[node.id] = found
        return found

    def _pre_of(self, node: Node):
        kind = node.type
        if kind in ("parenthesized_expression", "postfix_unary_expression") and node.named_children:
            return self.pre(node.named_children[0])
        if kind in ("cast_expression", "as_expression"):
            inner = node.child_by_field_name("value") or (node.named_children[-1] if kind == "cast_expression" else node.named_children[0])
            held = self.pre(inner)
            if held is not _NOT:
                return held
            target = node.child_by_field_name("type") or (node.named_children[0] if kind == "cast_expression" else node.named_children[-1])
            return None if self.typed(target) else _NOT
        if kind == "identifier":
            key = self.symbol(node)
            if key is None:
                return _NOT
            if key[0] == "dynamic":
                return None
            return self._symbol_paths(key)
        if kind == "member_access_expression":
            receiver = node.child_by_field_name("expression")
            name = node.child_by_field_name("name")
            if name is None or name.type != "identifier":
                return _NOT
            text = _text(name)
            keys = self.member_keys(node, text) if text in self.members else []
            if keys:
                return self._symbol_paths(("members", tuple(keys)))
            if text == "Configuration" and self._value_chain(receiver):
                return _ROOT
            if text == "Object" and receiver is not None and self._mock_of_config(receiver):
                return _ROOT  # a Moq fake's object
            return _NOT
        if kind == "conditional_access_expression":
            receiver = node.child_by_field_name("condition") or (node.named_children[0] if node.named_children else None)
            binding = node.named_children[-1] if node.named_children else None
            if binding is not None and binding.type == "invocation_expression":
                return self._call_pre(binding, receiver)
            return _NOT
        if kind == "invocation_expression":
            function = node.child_by_field_name("function")
            receiver = function.child_by_field_name("expression") if function is not None and function.type == "member_access_expression" else None
            return self._call_pre(node, receiver)
        if kind == "binary_expression":
            operator = node.child_by_field_name("operator")
            if operator is not None and _text(operator) == "??":
                left, right = self.pre(node.child_by_field_name("left")), self.pre(node.child_by_field_name("right"))
                if left is _NOT and right is _NOT:
                    return _NOT
                return _union(left if left is not _NOT else frozenset(), right if right is not _NOT else frozenset())
            return _NOT
        if kind == "conditional_expression":
            branches = [self.pre(node.child_by_field_name(f)) for f in ("consequence", "alternative")]
            if all(b is _NOT for b in branches):
                return _NOT
            held: Paths = frozenset()
            for b in branches:
                held = _union(held, b if b is not _NOT else frozenset())
            return held
        return _NOT

    def _mock_of_config(self, receiver: Node) -> bool:
        """``new Mock<IConfiguration>()``, or a name declared ``Mock<IConfiguration>``."""
        if receiver.type == "object_creation_expression":
            created = receiver.child_by_field_name("type")
        elif receiver.type == "identifier":
            declared = _declared(receiver, _text(receiver))
            if declared is None:
                found, created, _value = _member_type(receiver, _text(receiver))
                if not found:
                    return False
            else:
                created = declared[0]
                if _simple_type(created) == "var" and declared[1] is not None and declared[1].type == "object_creation_expression":
                    created = declared[1].child_by_field_name("type")
        else:
            return False
        while created is not None and created.type in ("qualified_name", "nullable_type"):
            created = created.child_by_field_name("name") or (created.named_children[0] if created.named_children else None)
        if created is None or created.type != "generic_name" or not created.named_children or _text(created.named_children[0]) != "Mock":
            return False
        arguments = next((c for c in created.named_children if c.type == "type_argument_list"), None)
        listed = arguments.named_children if arguments is not None else []
        return len(listed) == 1 and self.typed(listed[0])

    #: Library factories whose builders build no configuration.
    _HOST_FACTORIES = frozenset({"CreateBuilder", "CreateSlimBuilder", "CreateEmptyBuilder", "CreateApplicationBuilder",
                                 "CreateEmptyApplicationBuilder", "CreateDefaultBuilder"})
    _CONFIG_BUILDERS = frozenset({"ConfigurationBuilder", "IConfigurationBuilder", "ConfigurationManager", "IConfigurationManager"})
    #: Library builder types that build no configuration, by simple name:
    #: trusted only while no checkout type or alias has the name.
    _OTHER_BUILDERS = frozenset(
        {
            "WebApplicationBuilder", "HostApplicationBuilder", "IHostApplicationBuilder", "IHostBuilder", "HostBuilder",
            "IWebHostBuilder", "WebHostBuilder", "WebApplication", "IHost", "StringBuilder", "UriBuilder",
            "JobBuilder", "TriggerBuilder", "MeterProviderBuilder", "TracerProviderBuilder", "LoggerProviderBuilder",
            "DbContextOptionsBuilder", "ModelBuilder", "DbConnectionStringBuilder", "NpgsqlConnectionStringBuilder",
            "NpgsqlDataSourceBuilder", "ContainerBuilder", "PostgreSqlBuilder", "KeycloakBuilder", "NetworkBuilder",
            "ServiceCollection",
        }
    )
    #: Library factories, by `(type, method)`, giving a builder of another kind.
    _OTHER_FACTORIES = frozenset(
        {
            ("WebApplication", "CreateBuilder"), ("WebApplication", "CreateSlimBuilder"), ("WebApplication", "CreateEmptyBuilder"),
            ("Host", "CreateApplicationBuilder"), ("Host", "CreateEmptyApplicationBuilder"), ("Host", "CreateDefaultBuilder"),
            ("WebHost", "CreateDefaultBuilder"), ("Sdk", "CreateMeterProviderBuilder"), ("Sdk", "CreateTracerProviderBuilder"),
            ("Sdk", "CreateLoggerProviderBuilder"), ("JobBuilder", "Create"), ("TriggerBuilder", "Create"),
        }
    )

    def _library_name(self, name: str) -> bool:
        """A name the checkout neither declares as a type nor aliases."""
        from flag_cleanup import wrapper_csharp as wc

        return name not in self.checkout.types and not wc.aliased_anywhere(self.repo_dir, frozenset({name}))

    def _builder_kind(self, name: str | None, at: Node | None = None):
        """What a builder of the type ``name`` gives for ``Build()``: the
        root for a configuration builder or manager (an alias or checkout
        subtype too); nothing only when proven another kind (a listed
        library type no checkout type or alias shadows, or a checkout type
        whose bases are all the checkout's own and that declares no
        ``Build`` returning a configuration); unknown otherwise (a type
        parameter, an unlisted library type, a library base)."""
        if name is None or name in ("var", "dynamic", "object", "Object"):
            return None
        if name in self.builders:
            return _ROOT
        if at is not None and _type_parameter(at, name):
            return None
        if name in self._OTHER_BUILDERS and self._library_name(name):
            return _NOT
        declarations = self.checkout.types.get(name, [])
        if not declarations:
            return None
        seen: set[str] = set()

        def own(type_name: str) -> bool:
            if type_name in seen:
                return True
            seen.add(type_name)
            found = self.checkout.types.get(type_name, [])
            if not found:
                return False  # a library base: it may be anything
            for declaration in found:
                bases = next((c for c in declaration.children if c.type == "base_list"), None)
                for base in bases.named_children if bases is not None else []:
                    if base.type == "argument_list":
                        continue
                    if not own(_simple_type(base) or ""):
                        return False
                body = declaration.child_by_field_name("body")
                for member in body.named_children if body is not None else []:
                    if member.type == "method_declaration" and _text(member.child_by_field_name("name") or member) == "Build":
                        returns = member.child_by_field_name("returns")
                        if self.typed(returns) or _simple_type(returns) in ("var", "dynamic", "object", "Object") or _type_parameter(member, _simple_type(returns) or ""):
                            return False
            return True

        return _NOT if own(name) else None

    def _built(self, receiver: Node | None):
        """What ``receiver.Build()`` gives: the root for a configuration
        builder (or a configuration manager's source chain), nothing for a
        builder provably of another kind, unknown otherwise."""
        current = receiver
        while current is not None:
            if self.pre(current) is not _NOT:
                return _ROOT  # `configuration.AddJsonFile(…).Build()`
            if current.type == "invocation_expression":
                name = _call_name_of(current)
                inner = _receiver(current)
                type_name = (
                    _text(inner) if inner is not None and inner.type == "identifier"
                    and _declared(inner, _text(inner)) is None and not _member_type(inner, _text(inner))[0] else None
                )
                if type_name is not None and type_name in self.checkout.types:
                    # `SettingsBuilder.Create()`: the checkout's own static method,
                    # typed by its declared return type.
                    return self._returned_builder(type_name, name)
                if type_name is not None and (type_name, name) in self._OTHER_FACTORIES and self._library_name(type_name):
                    return _NOT  # `WebApplication.CreateBuilder(args)`, `Sdk.CreateMeterProviderBuilder()`
                if type_name is not None:
                    return None  # another library factory: it may give anything
                if name in ("GetRequiredService", "GetService"):
                    function = current.child_by_field_name("function")
                    generic = function.child_by_field_name("name") if function is not None and function.type == "member_access_expression" else function
                    listed = next((c for c in (generic.named_children if generic is not None else []) if c.type == "type_argument_list"), None)
                    arguments = listed.named_children if listed is not None else []
                    return self._builder_kind(_simple_type(arguments[0]), current) if len(arguments) == 1 else None
                # The receiver first: a configuration builder's chain stays one
                # whatever the checkout's own methods of the step's name are.
                held = self._built(inner) if inner is not None else None
                if held is _ROOT:
                    return _ROOT
                if name in self._checkout_method_names:
                    # A checkout method types the result only on its own
                    # receiver: a checkout type declaring it, or an
                    # extension's `this` type. Any other collision of names
                    # says nothing.
                    owner = self._static_name(inner)
                    if owner is not None and owner in self.checkout.types:
                        declared = self._returned_builder(owner, name)
                        if declared is not None:
                            return declared
                    extension = self._extension_return(owner, name)
                    if extension is not None:
                        return extension
                    # A receiver proven another kind, and every checkout method
                    # of the name returning another kind too: whichever binds
                    # (the library's step included), none builds a configuration.
                    if held is _NOT and self._returned_by_name(name) is _NOT:
                        return _NOT
                    return None
                # A library method of a builder (`AddJsonFile`, `WithIdentity`)
                # returns the builder it was called on.
                return held
            if current.type in ("object_creation_expression", "implicit_object_creation_expression"):
                return self._builder_kind(_created_type(current), current)
            if current.type in ("parenthesized_expression", "postfix_unary_expression", "await_expression") and current.named_children:
                current = current.named_children[0]
                continue
            if current.type == "identifier":
                declared = _declared(current, _text(current))
                if declared is None:
                    found, type_node, value = _member_type(current, _text(current))
                    if not found:
                        # `Type.Build(…)`: a checkout type's static method, whose
                        # return type, were it a configuration, put it in
                        # `methods`; a library type's may give anything.
                        return _NOT if current == receiver and _text(current) in self.checkout.types else None
                    origin = current
                else:
                    type_node, value, origin = declared[0], declared[1], declared[3]
                simple = _simple_type(type_node)
                if simple in self.builders:
                    return _ROOT
                if simple in (None, "var", "dynamic", "object"):
                    if value is None:
                        # A loop's, a pattern's, a deconstruction's: typed by
                        # where it comes from, which must spell a configuration.
                        return None if simple != "dynamic" and self.checkout.spells_taint(origin) or simple == "dynamic" else _NOT
                    current = value
                    continue
                return self._builder_kind(simple, current)  # declared with a builder type
            return None
        return None

    def _static_name(self, node: Node | None) -> str | None:
        """The simple name of ``node``'s declared or created type, when the
        source says it: a creation, or a name declared with a type."""
        if node is None:
            return None
        if node.type in ("parenthesized_expression", "postfix_unary_expression") and node.named_children:
            return self._static_name(node.named_children[0])
        if node.type in ("object_creation_expression", "implicit_object_creation_expression"):
            return _created_type(node)
        if node.type == "identifier":
            declared = _declared(node, _text(node))
            if declared is not None:
                simple = _simple_type(declared[0])
                return None if simple in (None, "var", "dynamic") else simple
            found, type_node, _value = _member_type(node, _text(node))
            simple = _simple_type(type_node) if found else None
            return None if simple in (None, "var", "dynamic") else simple
        return None

    def _extension_return(self, receiver_type: str | None, method: str):
        """What ``Build()`` gives on the result of a checkout extension
        ``method`` whose ``this`` parameter is declared ``receiver_type``:
        typed by its declared return when every such extension agrees;
        unknown when there is none, or the receiver's type is not known."""
        if receiver_type is None:
            return None
        returns = []
        for root in self.checkout.files.values():
            for m in _walk(root):
                if m.type != "method_declaration" or _text(m.child_by_field_name("name") or m) != method:
                    continue
                parameters = m.child_by_field_name("parameters")
                first = next((p for p in (parameters.named_children if parameters is not None else []) if p.type == "parameter"), None)
                if first is None or not any(_text(c) == "this" for c in first.children):
                    continue
                if _simple_type(first.child_by_field_name("type")) == receiver_type:
                    returns.append(m.child_by_field_name("returns"))
        if not returns:
            return None
        kinds = {self._builder_kind(_simple_type(r), r) for r in returns}
        return kinds.pop() if len(kinds) == 1 and kinds <= {_ROOT, _NOT} else None

    @property
    def _checkout_method_names(self) -> set[str]:
        if not hasattr(self, "_method_names_cache"):
            self._returned_by_name("")  # fills `_returns_cache`
            self._method_names_cache = set(self._returns_cache)
        return self._method_names_cache

    def _returned_by_name(self, method: str):
        """What ``Build()`` gives on the result of any checkout method of the
        name: the root, nothing, or unknown, as every declaration agrees."""
        if not hasattr(self, "_returns_cache"):
            self._returns_cache: dict[str, list[Node]] = {}
            for root in self.checkout.files.values():
                for m in _walk(root):
                    if m.type == "method_declaration" and (n := m.child_by_field_name("name")) is not None:
                        self._returns_cache.setdefault(_text(n), []).append(m.child_by_field_name("returns"))
        returns = self._returns_cache.get(method, [])
        kinds = {self._builder_kind(_simple_type(r), r) for r in returns}
        if kinds == {_ROOT}:
            return _ROOT
        if kinds == {_NOT}:
            return _NOT
        return None

    def _returned_builder(self, type_name: str, method: str):
        """What a checkout type's static ``method`` gives for ``Build()``:
        the root when every declaration of it returns a configuration
        builder or manager, nothing when each returns another declared
        type, unknown when one cannot be told (``var``-less ``dynamic``,
        ``object``, a type parameter, or no declaration found)."""
        returns = [
            m.child_by_field_name("returns")
            for t in self.checkout.types.get(type_name, [])
            for m in (t.child_by_field_name("body").named_children if t.child_by_field_name("body") is not None else [])
            if m.type == "method_declaration" and _text(m.child_by_field_name("name") or m) == method
        ]
        if not returns:
            return None
        kinds = {self._builder_kind(_simple_type(r), r) for r in returns}
        if kinds == {_ROOT}:
            return _ROOT
        if kinds == {_NOT}:
            return _NOT
        return None

    def _value_chain(self, receiver: Node | None) -> bool:
        """Whether ``receiver`` is a value (``builder``, ``context.Host``, a
        call), not a namespace or type name (``App.Configuration.X``)."""
        root = receiver
        while root is not None and root.type == "member_access_expression":
            root = root.child_by_field_name("expression")
        if root is None:
            return False
        if root.type != "identifier":
            return True
        name = _text(root).removeprefix("@")
        return _declared(root, name) is not None or _member_type(root, name)[0]

    def _call_pre(self, call: Node, receiver: Node | None):
        name = _call_name_of(call)
        function = call.child_by_field_name("function")
        if name in ("GetSection", "GetRequiredSection"):
            arguments = _arguments(call)
            if receiver is None or len(arguments) != 1:
                return None
            held = self.pre(receiver)
            if held is _NOT:
                return None if self.checkout.receiver_kind(receiver) is not False else _NOT
            return _join(held, self.keys(_value(arguments[0])))
        if name == "Of" and receiver is not None and _text(receiver) in ("Mock", "Moq.Mock"):
            generic = function.child_by_field_name("name") if function is not None and function.type == "member_access_expression" else None
            arguments = next((c for c in (generic.named_children if generic is not None else []) if c.type == "type_argument_list"), None)
            listed = arguments.named_children if arguments is not None else []
            return _ROOT if len(listed) == 1 and self.typed(listed[0]) else _NOT  # a fake, answering only what it was set up with
        if name in ("GetRequiredService", "GetService"):
            generic = function.child_by_field_name("name") if function is not None and function.type == "member_access_expression" else function
            arguments = next((c for c in (generic.named_children if generic is not None else []) if c.type == "type_argument_list"), None)
            listed = arguments.named_children if arguments is not None else []
            if len(listed) == 1 and self.typed(listed[0]):
                return _ROOT
            return _NOT
        if name in self.methods:
            held: Paths = frozenset()
            for method in self.methods[name]:
                held = _union(held, self._symbol_paths(("method", method.id)))
            return held
        # A library call naming a configuration type among its generic
        # arguments (`GetRequiredKeyedService<IConfiguration>(…)`,
        # `GetServices<IConfiguration>()`): the container's, the root.
        generic = function.child_by_field_name("name") if function is not None and function.type == "member_access_expression" else function
        if generic is not None and generic.type == "generic_name":
            listed = next((c for c in generic.named_children if c.type == "type_argument_list"), None)
            if listed is not None and any(self.typed(t) or any(self.typed(n) for n in _walk(t) if n.type in ("identifier", "generic_name", "qualified_name")) for t in listed.named_children):
                return _ROOT
        if name == "Build":
            if receiver is None:
                # A bare call binds to an enclosing type's method first, whose
                # return type, were it a configuration, put it in `methods`;
                # only a `using static` import could bring a library's.
                root = call
                while root.parent is not None:
                    root = root.parent
                return None if re.search(r"\busing\s+static\b", _text(root)) else _NOT
            return self._built(receiver)
        return _NOT

    def keys(self, argument: Node | None) -> set[str] | None:
        """Every key ``argument`` may evaluate to, or ``None``."""
        status, value = self.checkout.resolve(argument)
        if status == KEY:
            return {value or ""}
        if status == UNKNOWN and argument is not None:
            return parameter_values(self.checkout, argument)
        return None

    # -- solving --------------------------------------------------------------

    def _solve(self) -> None:
        for _round in range(12):
            before = dict(self.symbols)
            self._pre = {}
            updates: dict[tuple, Paths] = {}

            def add(key: tuple, paths, source: Node | None = None) -> None:
                if paths is _NOT:
                    # A configuration-typed symbol given something this does
                    # not know as a configuration: it may be anything.
                    if source is None or source.type in ("null_literal", "default_expression") or (
                        source.type == "postfix_unary_expression" and _text(source).replace(" ", "") in ("null!", "default!")
                    ):
                        updates.setdefault(key, frozenset())
                        return
                    paths = None
                updates[key] = _union(updates.get(key, frozenset()), paths)

            for root in self.roots.values():
                for node in _walk(root):
                    if node.type == "parameter" and self.typed(node.child_by_field_name("type")):
                        key = ("local", node.id, _text(node.child_by_field_name("name") or node))
                        # From the container or a library: the root; a
                        # section type only from the checkout's own calls,
                        # unless code outside them may call it.
                        method = node.parent.parent if node.parent is not None else None
                        section = _simple_type(node.child_by_field_name("type")) in self.section_types
                        private = method is not None and method.type in ("method_declaration", "constructor_declaration") and _private_member(method)
                        if not section:
                            add(key, _ROOT)
                        elif not private:
                            add(key, None)
                        else:
                            add(key, frozenset())
                    elif node.type == "variable_declarator":
                        name = node.child_by_field_name("name")
                        value = _initializer(node)
                        if name is None:
                            continue
                        if node.parent is not None and node.parent.parent is not None and node.parent.parent.type == "field_declaration":
                            if _text(name) in self.members and self.typed(node.parent.child_by_field_name("type")):
                                field = node.parent.parent
                                key = self._member_key(field, _text(name))
                                add(key, self.pre(value) if value is not None else frozenset(), value)
                                if _filled_elsewhere(field):
                                    add(key, None)
                        else:
                            key = self.symbol(name)
                            if key is not None and key[0] == "local" and value is not None:
                                add(key, self.pre(value), value)
                    elif node.type == "assignment_expression":
                        left = node.child_by_field_name("left")
                        right = node.child_by_field_name("right")
                        targets: list[tuple] = []
                        if left is not None and left.type == "identifier":
                            key = self.symbol(left)
                            if key is not None:
                                targets = list(key[1]) if key[0] == "members" else [key] if key[0] == "local" else []
                        elif left is not None and left.type == "member_access_expression" and (n := left.child_by_field_name("name")) is not None and _text(n) in self.members:
                            targets = self.member_keys(left, _text(n))
                        for target in targets:
                            add(target, self.pre(right), right)
                    elif node.type == "property_declaration" and self.typed(node.child_by_field_name("type")):
                        name = node.child_by_field_name("name")
                        value = next((c.named_children[0] for c in node.children if c.type == "equals_value_clause" and c.named_children), None)
                        arrow = next((c for c in node.children if c.type == "arrow_expression_clause"), None)
                        if name is not None:
                            key = self._member_key(node, _text(name))
                            add(key, frozenset())
                            if _filled_elsewhere(node):
                                add(key, None)  # code outside the checkout may set or answer it
                            for expression in (value, arrow.named_children[-1] if arrow is not None and arrow.named_children else None):
                                if expression is not None:
                                    add(key, self.pre(expression), expression)
                            for accessor in (n for n in _walk(node) if n.type == "return_statement" and n.named_children):
                                add(key, self.pre(accessor.named_children[-1]), accessor.named_children[-1])
                    elif node.type in ("method_declaration", "local_function_statement") and (n := node.child_by_field_name("name")) is not None and _text(n) in self.methods:
                        if self.typed(node.child_by_field_name("returns") or node.child_by_field_name("type")):
                            add(("method", node.id), frozenset())
                            if _filled_elsewhere(node):
                                add(("method", node.id), None)  # bodiless, or another override answers
                        if node.type == "method_declaration" and any(c.type == "arrow_expression_clause" for c in node.children):
                            arrow = next(c for c in node.children if c.type == "arrow_expression_clause")
                            if arrow.named_children and self.typed(node.child_by_field_name("returns")):
                                add(("method", node.id), self.pre(arrow.named_children[-1]), arrow.named_children[-1])
                    elif node.type in ("return_statement", "arrow_expression_clause"):
                        method = node.parent
                        while method is not None and method.type not in _SCOPES:
                            method = method.parent
                        if method is not None and method.type in ("method_declaration", "local_function_statement"):
                            name = method.child_by_field_name("name")
                            if name is not None and _text(name) in self.methods and node.named_children:
                                add(("method", method.id), self.pre(node.named_children[-1]), node.named_children[-1])
                    elif node.type in ("invocation_expression", "object_creation_expression", "implicit_object_creation_expression"):
                        for target, argument in self._parameters_fed(node):
                            add(target, self.pre(argument), argument)
            self.symbols = updates
            if self.symbols == before:
                return
        self.symbols = {k: None for k in self.symbols}

    def _parameters_fed(self, call: Node) -> list[tuple[tuple, Node]]:
        """``(parameter symbol, argument)`` for each configuration-typed
        parameter of a checkout method or constructor ``call`` may reach,
        by name and position (every candidate of the name)."""
        arguments = _arguments(call)
        if not arguments:
            return []
        if call.type in ("object_creation_expression", "implicit_object_creation_expression"):
            candidates = self.fed_constructors.get(_created_type(call) or "", [])
            extension = False
        else:
            candidates = self.fed_methods.get(_call_name_of(call), [])
            receiver = _receiver(call)
            extension = receiver is not None
            if receiver is not None and receiver.type == "identifier" and _declared(receiver, _text(receiver)) is None \
                    and not _member_type(receiver, _text(receiver))[0] and _text(receiver) in self.checkout.types:
                # `Type.Method(…)`: that type's own methods (or an extension
                # of the type object, which takes no configuration first).
                owner_name = _text(receiver)
                candidates = [m for m in candidates if _owner_name(m) == owner_name]
                extension = False
        fed = []
        for candidate in candidates:
            parameters = candidate.child_by_field_name("parameters")
            listed = [p for p in (parameters.named_children if parameters is not None else []) if p.type == "parameter"]
            offset = 1 if extension and listed and any(_text(c) == "this" for c in listed[0].children) else 0
            required = sum(
                1 for p in listed[offset:]
                if not any(c.type == "equals_value_clause" or _text(c) in ("params", "=") for c in p.children)
            )
            variadic = any(_text(c) == "params" for p in listed for c in p.children)
            if len(arguments) < required or (len(arguments) > len(listed) - offset and not variadic):
                continue  # another overload
            for index, argument in enumerate(arguments):
                position = index + offset
                if _named(argument):
                    label = argument.child_by_field_name("name") or next(
                        (c.named_children[0] for c in argument.children if c.type == "name_colon" and c.named_children), None
                    )
                    names = [_text(p.child_by_field_name("name") or p) for p in listed]
                    if label is None or _text(label) not in names:
                        continue
                    position = names.index(_text(label))
                if position < len(listed) and self.typed(listed[position].child_by_field_name("type")):
                    value = _value(argument)
                    # An argument that cannot be a configuration (a string, a
                    # number, a value typed otherwise) means another overload.
                    if self.pre(value) is _NOT and (
                        self.checkout.resolve(value)[0] in (KEY, NONSTRING) or self.checkout.receiver_kind(value) is False
                    ):
                        continue
                    parameter = listed[position]
                    fed.append((("local", parameter.id, _text(parameter.child_by_field_name("name") or parameter)), value))
        return fed

    # -- uses -----------------------------------------------------------------

    def check(self, skip: dict[str, list[tuple[int, int]]], offsets: dict[str, int]) -> tuple[list[Read] | None, str]:
        """Every read the configuration values' uses make, or ``(None,
        why)`` at the first use that is not on the list."""
        reads: list[Read] = []
        for path, root in self.roots.items():
            spans = skip.get(path, [])
            offset = offsets.get(path, 0)
            for node in _walk(root):
                if node.type not in ("identifier", "member_access_expression", "invocation_expression",
                                     "conditional_access_expression", "cast_expression", "as_expression"):
                    continue
                if node.type == "identifier" and node.parent is not None and (
                    (node.parent.type == "member_access_expression" and node.parent.child_by_field_name("name") == node)
                    or node.parent.type in ("member_binding_expression", "parameter", "variable_declarator", "property_declaration",
                                            "method_declaration", "using_directive", "qualified_name", "name_colon",
                                            "type_argument_list", "generic_name")
                ):
                    continue
                held = self.pre(node)
                if held is _NOT:
                    continue
                if spans and _inside(spans, node.start_byte + offset, node.end_byte + offset):
                    continue
                if _in_mock_expression(node):
                    continue
                why = self._use(node, held, path, reads)
                if why is not None:
                    return None, f"{_rel(path, self.repo_dir)}:{node.start_point[0] + 1}: {why} ({' '.join(_text(node.parent or node).split())[:80]})"
        return reads, ""

    def _whole(self, held: Paths, path: str, node: Node, reads: list[Read], what: str) -> str | None:
        """A read of everything under ``held``: each a key, the root never."""
        if held is None:
            return f"{what} of a configuration whose key is not known"
        if () in held:
            return f"{what} of the whole configuration"
        reads += [Read(":".join(p), path, node.start_point[0] + 1) for p in sorted(held)]
        return None

    def _keyed(self, held: Paths, argument: Node | None, path: str, node: Node, reads: list[Read], prefix: str = "") -> str | None:
        if held is None:
            return "a read on a configuration whose key is not known"
        keys = self.keys(argument)
        if keys is None:
            return "a configuration read whose key this cannot evaluate"
        for p in sorted(held):
            for k in sorted(keys):
                reads.append(Read(":".join([*p, *((prefix + k).split(":") if prefix + k else [])]), path, node.start_point[0] + 1))
        return None

    def _use(self, node: Node, held: Paths, path: str, reads: list[Read]) -> str | None:
        outer = node
        while outer.parent is not None and (
            outer.parent.type in ("parenthesized_expression", "postfix_unary_expression")
            or (outer.parent.type in ("cast_expression", "as_expression") and self.pre(outer.parent) is not _NOT)
        ):
            outer = outer.parent
        if outer != node:
            return None  # judged where the wrapper is used
        parent = outer.parent
        if parent is None:
            return "a use this cannot follow"
        # A member of the value.
        if parent.type == "member_access_expression" and parent.child_by_field_name("expression") == outer:
            return self._member(held, parent, parent.child_by_field_name("name"), parent.parent, path, reads)
        if parent.type == "conditional_access_expression" and (parent.child_by_field_name("condition") or parent.named_children[0]) == outer:
            binding = parent.named_children[-1]
            if binding.type == "invocation_expression":
                function = binding.child_by_field_name("function")
                name = function.named_children[-1] if function is not None and function.named_children else None
                return self._member(held, binding, name, binding, path, reads, called=binding)
            if binding.type == "member_binding_expression":
                return self._member(held, binding, binding.named_children[-1] if binding.named_children else None, parent.parent, path, reads)
            if binding.type == "element_binding_expression":
                subscript = next((c for c in binding.children if c.type == "bracketed_argument_list"), None)
                items = [a for a in (subscript.named_children if subscript is not None else []) if a.type == "argument"]
                return self._keyed(held, _value(items[0]) if len(items) == 1 else None, path, binding, reads)
            return "a use this cannot follow"
        if parent.type == "element_access_expression" and parent.child_by_field_name("expression") == outer:
            subscript = parent.child_by_field_name("subscript") or next((c for c in parent.children if c.type == "bracketed_argument_list"), None)
            items = [a for a in (subscript.named_children if subscript is not None else []) if a.type == "argument"]
            return self._keyed(held, _value(items[0]) if len(items) == 1 else None, path, parent, reads)
        if parent.type == "argument":
            call = parent.parent.parent if parent.parent is not None else None
            if call is None or call.type not in ("invocation_expression", "object_creation_expression", "implicit_object_creation_expression"):
                return "handed somewhere this cannot follow"
            return self._argument(held, parent, call, path, reads)
        if parent.type == "variable_declarator" or (parent.type == "equals_value_clause" and parent.parent is not None and parent.parent.type == "variable_declarator"):
            declarator = parent if parent.type == "variable_declarator" else parent.parent
            name = declarator.child_by_field_name("name")
            if name is not None and (_text(name) in self.members or self.symbol(name) is not None):
                return None
            return "held where this cannot follow it"
        if parent.type == "assignment_expression" and parent.child_by_field_name("left") == outer:
            return None  # written: what is written is judged as a use of its own
        if parent.type == "assignment_expression" and parent.child_by_field_name("right") == outer:
            left = parent.child_by_field_name("left")
            if left is not None and left.type == "identifier" and self.symbol(left) is not None and self.symbol(left)[0] != "dynamic":
                return None
            if left is not None and left.type == "member_access_expression" and (n := left.child_by_field_name("name")) is not None and self.member_keys(left, _text(n)):
                return None
            return "stored where this cannot follow it"
        if parent.type in ("return_statement", "arrow_expression_clause"):
            method = parent.parent
            while method is not None and method.type not in _SCOPES:
                method = method.parent
            if method is not None and method.type in ("method_declaration", "local_function_statement") and self.typed(
                method.child_by_field_name("returns") or method.child_by_field_name("type")
            ):
                return None
            if method is not None and method.type == "accessor_declaration":
                property_ = method.parent.parent if method.parent is not None else None
                if property_ is not None and property_.type == "property_declaration" and self.typed(property_.child_by_field_name("type")):
                    return None
            if parent.type == "arrow_expression_clause" and parent.parent is not None and parent.parent.type == "property_declaration" and self.typed(parent.parent.child_by_field_name("type")):
                return None
            return "returned where this cannot follow it"
        if parent.type == "binary_expression":
            operator = parent.child_by_field_name("operator")
            other = parent.child_by_field_name("right") if parent.child_by_field_name("left") == outer else parent.child_by_field_name("left")
            if operator is not None and _text(operator) in ("==", "!=") and other is not None and other.type == "null_literal":
                return None
            if operator is not None and _text(operator) == "??":
                return None  # the whole is a value of its own, judged where used
            return "compared or combined"
        if parent.type == "conditional_expression" and parent.child_by_field_name("condition") != outer:
            return None
        if parent.type in ("is_pattern_expression", "is_expression"):
            return None
        if parent.type == "argument" or parent.type == "nameof_expression":
            return None
        if parent.type == "expression_statement":
            return None  # evaluated for nothing
        return "a use this cannot follow"

    def _member(self, held: Paths, access: Node, name: Node | None, holder: Node | None, path: str, reads: list[Read], called: Node | None = None) -> str | None:
        if name is None:
            return "a use this cannot follow"
        member = _text(name.named_children[0]) if name.type == "generic_name" and name.named_children else _text(name)
        call = called if called is not None else (holder if holder is not None and holder.type == "invocation_expression" and holder.child_by_field_name("function") == access else None)
        if call is None:
            if member in ("Value",):
                return self._whole(held, path, access, reads, "a read of the value")
            if member in ("Key", "Path"):
                return None if held is not None and () not in held else f"the {member} of a configuration whose key is not known"
            return f"its {member} read"
        arguments = _arguments(call)
        if member in ("GetSection", "GetRequiredSection"):
            if len(arguments) != 1 or self.keys(_value(arguments[0])) is None:
                return "a section whose key this cannot evaluate"
            return None  # the section is a value of its own, judged where used
        if member == "GetValue":
            generic = name.type == "generic_name"
            if not arguments:
                return "a use this cannot follow"
            if not generic and len(arguments) >= 2 and self.checkout.resolve(_value(arguments[0]))[0] == NONSTRING:
                return self._keyed(held, _value(arguments[1]), path, call, reads)
            return self._keyed(held, _value(arguments[0]), path, call, reads)
        if member == "GetConnectionString" and len(arguments) == 1:
            return self._keyed(held, _value(arguments[0]), path, call, reads, "ConnectionStrings:")
        if member == "Bind":
            if len(arguments) >= 2:
                return self._keyed(held, _value(arguments[0]), path, call, reads)
            return self._whole(held, path, call, reads, "a binding")
        if member in _WHOLE_READS:
            return self._whole(held, path, call, reads, f"{member}()")
        if member in ("GetReloadToken",) or member.startswith("Add"):
            return None  # a change token, or a source added: nothing read
        return f"its {member}() called"

    def _argument(self, held: Paths, argument: Node, call: Node, path: str, reads: list[Read]) -> str | None:
        name = _call_name_of(call) if call.type == "invocation_expression" else ""
        arguments = _arguments(call)
        position = next((i for i, a in enumerate(arguments) if a.id == argument.id), -1)
        receiver = _receiver(call) if call.type == "invocation_expression" else None
        if name == "nameof":
            return None
        # `ConfigurationBinder.GetValue<T>(config, key)` and the like.
        if receiver is not None and _text(receiver).rsplit(".", 1)[-1] in _STATIC_HOSTS and position == 0:
            rest = arguments[1:]
            if name in ("GetValue",):
                return self._keyed(held, _value(rest[0]) if rest else None, path, call, reads)
            if name in ("GetSection", "GetRequiredSection"):
                return None if rest and self.keys(_value(rest[0])) is not None else "a section whose key this cannot evaluate"
            if name == "Bind":
                return self._keyed(held, _value(rest[0]), path, call, reads) if len(rest) >= 2 else self._whole(held, path, call, reads, "a binding")
            if name in _WHOLE_READS:
                return self._whole(held, path, call, reads, f"{name}()")
            return f"handed to {name}"
        if name in ("Configure", "Bind", "PostConfigure") or (name == "BindConfiguration"):
            return self._whole(held, path, call, reads, f"{name}()")
        if name in _REGISTRATIONS:
            return None
        if call.type in ("object_creation_expression", "implicit_object_creation_expression") or name in self.fed_methods:
            if any(target for target, value in self._parameters_fed(call) if value is not None and value.id == _value(argument).id):
                return None
        return f"handed to {name or 'a constructor'}"


#: Calls whose string arguments this module judges as keys.
_JUDGED_CALLS = frozenset(
    {"GetSection", "GetRequiredSection", "GetValue", "GetConnectionString", "Bind", "BindConfiguration",
     "GetEnvironmentVariable", "nameof"}
)


def string_argument(data: bytes, at: int, repo_dir: str = "", path: str = "") -> bool:
    """Whether the C# string at byte ``at`` (of the whole file, a byte-order
    mark included) is an argument of a call this module does not judge as
    a configuration read: another library may take it as a key (a logging
    sink's ``SectionName``, a provider's ``TryGet``). Two kinds never do:
    an assertion library's call (:func:`_assertion_call`), and a checkout
    helper whose parameter there only feeds comparisons and assertions
    (:func:`_comparison_helper`)."""
    bom = 3 if data.startswith(b"\xef\xbb\xbf") else 0
    try:
        root = _parse(data[bom:].decode("utf-8"), "csharp")
    except UnicodeDecodeError:
        return True
    node = root.descendant_for_byte_range(at - bom, at - bom + 1)
    while node is not None and node.type not in _STRINGS and node.type != "interpolated_string_expression":
        node = node.parent
    holder = node.parent if node is not None else None
    if holder is None or holder.type != "argument":
        return False
    call = holder.parent.parent if holder.parent is not None else None
    if call is None or call.type not in ("invocation_expression", "object_creation_expression", "implicit_object_creation_expression"):
        return False
    if call.type == "invocation_expression" and _call_name_of(call) in _JUDGED_CALLS:
        return False
    if repo_dir and call.type == "invocation_expression":
        if _assertion_call(call, root, repo_dir, path):
            return False
        if _comparison_helper(call, holder, repo_dir):
            return False
    return True


#: Assertion classes, by the namespace that declares them.
_ASSERTIONS = {
    "Xunit": frozenset({"Assert"}),
    "NUnit.Framework": frozenset({"Assert", "StringAssert", "CollectionAssert"}),
    "Microsoft.VisualStudio.TestTools.UnitTesting": frozenset({"Assert", "StringAssert", "CollectionAssert"}),
}


def _imports(root: Node, repo_dir: str, path: str, namespace: str) -> bool:
    """Whether the file imports ``namespace``: its own ``using``, a
    ``global using`` or a project ``<Using>`` item of the checkout."""
    from flag_cleanup import cross_file_csharp as xcs

    for node in _walk(root):
        if node.type == "using_directive" and "=" not in _text(node) and "static" not in _text(node).split():
            target = node.named_children[-1] if node.named_children else None
            if target is not None and _text(target).replace("global::", "").replace(" ", "") == namespace:
                return True
    project, _readable = xcs.msbuild_usings(repo_dir)
    return any(u.kind == "namespace" and u.target == namespace for u in (*xcs.csharp_index(repo_dir).global_usings, *project))


def _assertion_call(call: Node, root: Node, repo_dir: str, path: str) -> bool:
    """A static call of an assertion library's class (``Assert.Equal``,
    ``NUnit.Framework.StringAssert.Contains``), the class resolved by its
    spelling or the file's imports, while the checkout declares no type of
    that name nor aliases one; or a call in a FluentAssertions chain
    (``x.Should().Be(…)``) while the checkout declares no ``Should``."""
    from flag_cleanup import cross_file_csharp as xcs
    from flag_cleanup import wrapper_csharp as wc

    receiver = _receiver(call)
    if receiver is None:
        return False
    index = xcs.csharp_index(repo_dir)
    text = _text(receiver).replace(" ", "").removeprefix("global::")
    namespace, _, name = text.rpartition(".")
    if name and (namespace or name) and all(c.isalnum() or c in "._" for c in text):
        if namespace:
            if name in _ASSERTIONS.get(namespace, ()) and not any(
                n == namespace or n.startswith(namespace + ".") for n in index.namespaces
            ):
                return True
        elif not index.may_declare_type(name) and not wc.aliased_anywhere(repo_dir, frozenset({name})):
            return any(name in names and _imports(root, repo_dir, path, ns) for ns, names in _ASSERTIONS.items())
    # A FluentAssertions chain: `….Should()…` before the call.
    current = receiver
    while current is not None and current.type in ("invocation_expression", "member_access_expression"):
        if current.type == "invocation_expression" and _call_name_of(current) == "Should" and not _arguments(current):
            return (
                _imports(root, repo_dir, path, "FluentAssertions")
                and not _checkout_declares_method(repo_dir, "Should")
            )
        current = current.child_by_field_name("function") if current.type == "invocation_expression" else current.child_by_field_name("expression")
        if current is not None and current.type == "member_access_expression" and current.parent is not None and current.parent.type == "invocation_expression":
            current = current.child_by_field_name("expression")
    return False


def _checkout_methods(repo_dir: str, name: str) -> list[tuple[str, Node]]:
    """Every checkout method of the name, with its resolved file."""
    if True:  # read afresh: an earlier pass of the run may have changed the files
        found: list[tuple[str, Node]] = []
        word = re.compile(rb"\b" + re.escape(name.encode()) + rb"\b")
        for listed in source_index.files(repo_dir, {".cs"}, with_ignored=True):
            try:
                data = Path(listed.resolved).read_bytes()
            except OSError:
                continue
            if not word.search(data):
                continue
            root = _parse(data.decode("utf-8-sig", "replace"), "csharp")
            found += [
                (listed.resolved, m) for m in _walk(root)
                if m.type in ("method_declaration", "local_function_statement") and _text(m.child_by_field_name("name") or m) == name
            ]
    return found


def _checkout_declares_method(repo_dir: str, name: str) -> bool:
    return bool(_checkout_methods(repo_dir, name))


def _comparison_helper(call: Node, argument: Node, repo_dir: str) -> bool:
    """A call of the checkout's one method of the name, private or in a
    project that is not packed, every mention of whose name in the
    checkout is a call, whose ``string`` parameter the argument lands on is
    never written and only compared or asserted on (:func:`_compared_only`)."""
    from flag_cleanup import wrapper_csharp as wc

    name = _call_name_of(call)
    methods = _checkout_methods(repo_dir, name)
    if len(methods) != 1:
        return False
    path, method = methods[0]
    if method.type == "method_declaration" and not _private_member(method) and wc.published(path, repo_dir):
        return False
    if any(_text(c) in ("virtual", "override", "abstract", "extern", "partial") for c in method.children if c.type == "modifier"):
        return False
    parameters = method.child_by_field_name("parameters")
    listed = [p for p in (parameters.named_children if parameters is not None else []) if p.type == "parameter"]
    arguments = _arguments(call)
    position = next((i for i, a in enumerate(arguments) if a.id == argument.id), -1)
    if _named(argument):
        label = argument.child_by_field_name("name") or next(
            (c.named_children[0] for c in argument.children if c.type == "name_colon" and c.named_children), None
        )
        names = [_text(p.child_by_field_name("name") or p) for p in listed]
        position = names.index(_text(label)) if label is not None and _text(label) in names else -1
    if position < 0 or position >= len(listed):
        return False
    parameter = listed[position]
    if any(_text(c) in ("params", "ref", "out", "in", "this") for c in parameter.children):
        return False
    if _simple_type(parameter.child_by_field_name("type")) not in _STRING_TYPES:
        return False
    # No method group: every mention of the name is a call.
    word = re.compile(rb"\b" + re.escape(name.encode()) + rb"\b")
    for listed_file in source_index.files(repo_dir, {".cs"}, with_ignored=True):
        try:
            data = Path(listed_file.resolved).read_bytes()
        except OSError:
            return False
        if not word.search(data):
            continue
        root = _parse(data.decode("utf-8-sig", "replace"), "csharp")
        for mention in _walk(root):
            if mention.type != "identifier" or _text(mention) != name:
                continue
            holder = mention.parent
            if holder is not None and holder.type in ("method_declaration", "local_function_statement") and holder.child_by_field_name("name") == mention:
                continue
            if holder is not None and holder.type == "member_access_expression" and holder.child_by_field_name("name") == mention:
                holder = holder.parent
            if holder is None or holder.type != "invocation_expression":
                return False
    body = method.child_by_field_name("body") or next((c for c in method.children if c.type == "arrow_expression_clause"), None)
    method_root = method
    while method_root.parent is not None:
        method_root = method_root.parent
    return _compared_only(body, _text(parameter.child_by_field_name("name") or parameter), method_root, repo_dir, path)


_COMPARISONS = frozenset({"Equals", "StartsWith", "EndsWith", "Contains"})


def _compared_only(body: Node | None, name: str, root: Node, repo_dir: str, path: str) -> bool:
    """Whether every use of ``name`` in ``body`` is compared (``==``,
    ``!=``, ``Equals``, ``StartsWith``/``EndsWith``/``Contains`` as receiver
    or argument), an argument of an assertion call, or interpolated into a
    string whose own use is one of those."""
    if body is None:
        return False
    uses = 0
    for node in _walk(body):
        if node.type != "identifier" or _text(node) != name:
            continue
        holder = node.parent
        if holder is not None and holder.type == "member_access_expression" and holder.child_by_field_name("name") == node:
            continue  # another value's member of the name
        uses += 1
        value: Node = node
        if holder is not None and holder.type == "interpolation":
            value = holder.parent if holder.parent is not None else holder
            holder = value.parent
        if not _compared_use(value, holder, root, repo_dir, path):
            return False
    return uses > 0


def _compared_use(value: Node, holder: Node | None, root: Node, repo_dir: str, path: str) -> bool:
    if holder is None:
        return False
    if holder.type == "binary_expression":
        operator = holder.child_by_field_name("operator")
        return operator is not None and _text(operator) in ("==", "!=")
    if holder.type == "member_access_expression" and holder.child_by_field_name("expression") == value:
        call = holder.parent
        return (
            call is not None and call.type == "invocation_expression"
            and _text(holder.child_by_field_name("name") or holder) in _COMPARISONS
        )
    if holder.type == "argument":
        call = holder.parent.parent if holder.parent is not None else None
        if call is None or call.type != "invocation_expression":
            return False
        if _call_name_of(call) in _COMPARISONS:
            return True  # `string.Equals(a, b)`, `x.Contains(a)`
        return _assertion_call(call, root, repo_dir, path)
    return False


