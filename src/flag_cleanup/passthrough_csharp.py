"""Delete a C# pipeline step the removal left doing nothing but calling the next one.

A gate the run removes often guarded a request pipeline: an ASP.NET Core
filter that answered 404 while a flag was off, a middleware that
short-circuited, a mediator behaviour that refused. Once the gate is gone
the step only calls the next one, yet it is still registered, still applied
by an attribute, and still described by comments about the behaviour that
went. This pass deletes such a step with every use of it, or reports it.

What counts as a pass-through is a whitelist (:func:`_shape`):

* an ASP.NET Core filter implementing ``IAsyncResourceFilter``,
  ``IAsyncActionFilter`` or ``IAsyncResultFilter`` whose one method's body is
  ``await next();`` or ``return next();``;
* a conventional middleware whose ``Invoke``/``InvokeAsync(HttpContext c)``
  only calls the ``RequestDelegate`` its constructor stored;
* a mediator ``IPipelineBehavior<,>`` whose ``Handle`` only returns
  ``next(…)`` with its own parameters, in order.

The type is a top-level, non-partial class with no attribute and no member
but that method, at most an empty constructor (the middleware's stores its
delegate, its only field), and it is not ``public`` in a project that may be
packed. It became a pass-through in this run: the file as it was before was
not one.

What may be deleted are its only uses (:func:`_use`): a registration
statement (``AddScoped``/``AddTransient``/``AddSingleton<T>()``,
``app.UseMiddleware<T>()``, ``options.Filters.Add<T>()`` or
``Add(typeof(T))``, ``AddOpenBehavior(typeof(T<,>))``), and a
``[ServiceFilter(typeof(T))]``/``[TypeFilter(typeof(T))]`` attribute (the
whole list when it holds only that one), each with a ``//`` comment block
directly above it that names the type. A self-closing ``<see cref="T"/>``
goes with its sentence (:mod:`cs_doc_crefs`). A Markdown file naming it is
reported. Anything else naming it keeps it: a test, ``nameof``, a string,
another file type, a namesake type, an ``Order`` that is not a literal.

Placement: Action (R3, R4). The proof is repository-wide, and the edits are
the engine's statement and type deletions plus attribute and doc-comment
edits the Action already makes for the residue pass.
"""

from __future__ import annotations

import logging
import os
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from tree_sitter import Node

from flag_cleanup import cs_doc_crefs, file_deletion, git_ops, syntax
from flag_cleanup.ctor_param_model import CSHARP_FORMS, choose_sentinel, render_rules, tidy, tidy_lines

logger = logging.getLogger(__name__)

DELETED = "deleted pass-through"
KEPT = "kept pass-through"
NAMED = "pass-through named in prose"

#: Filter interface -> its one method.
_FILTERS = {
    "IAsyncResourceFilter": "OnResourceExecutionAsync",
    "IAsyncActionFilter": "OnActionExecutionAsync",
    "IAsyncResultFilter": "OnResultExecutionAsync",
}
_MIDDLEWARE_METHODS = frozenset({"Invoke", "InvokeAsync"})
_REGISTRATIONS = frozenset({"AddScoped", "AddTransient", "AddSingleton"})
_FILTER_ATTRIBUTES = frozenset({"ServiceFilter", "ServiceFilterAttribute", "TypeFilter", "TypeFilterAttribute"})
_PROSE = (".md", ".mdx")
_SNAPSHOT = re.compile(r"\.(?:verified|approved|received)\.|\.snap$")


def _text(node: Node) -> str:
    return node.text.decode("utf-8", "replace")


def _walk(node: Node):
    stack = [node]
    while stack:
        current = stack.pop()
        yield current
        stack.extend(reversed(current.children))


def _modifiers(node: Node) -> set[str]:
    return {_text(c) for c in node.children if c.type == "modifier"}


def _simple(node: Node | None) -> str | None:
    """The last identifier of a (qualified) type name, generic or not."""
    if node is None:
        return None
    if node.type == "identifier":
        return _text(node).removeprefix("@")
    if node.type == "qualified_name":
        return _simple(node.child_by_field_name("name") or node.named_children[-1])
    if node.type == "alias_qualified_name":
        return _simple(node.named_children[-1])
    if node.type == "generic_name":
        return _simple(node.named_children[0])
    return None


def _parameters(method: Node) -> list[tuple[str, str]] | None:
    """``(type, name)`` of each plain parameter, ``None`` for any other."""
    listed = method.child_by_field_name("parameters")
    if listed is None:
        return None
    found = []
    for parameter in listed.named_children:
        if parameter.type != "parameter" or any(c.type in ("modifier", "attribute_list", "equals_value_clause") for c in parameter.children):
            return None
        kind, name = parameter.child_by_field_name("type"), parameter.child_by_field_name("name")
        if kind is None or name is None:
            return None
        found.append((" ".join(_text(kind).split()), _text(name)))
    return found


def _only_call(method: Node) -> Node | None:
    """The one call ``method``'s body makes and returns or awaits: ``=> c``,
    ``{ return c; }``, ``{ await c; }`` or ``{ return await c; }``, the
    ``await`` forms only in an ``async`` method and the others only outside
    one."""
    asynchronous = "async" in _modifiers(method)
    body = method.child_by_field_name("body")
    expression: Node | None = None
    awaited = False
    if body is not None and body.type == "arrow_expression_clause":
        expression = body.named_children[0] if body.named_children else None
    elif body is not None and body.type == "block":
        statements = body.named_children
        if len(statements) != 1:
            return None  # another statement, or a comment
        statement = statements[0]
        if statement.type == "return_statement":
            expression = statement.named_children[0] if statement.named_children else None
        elif statement.type == "expression_statement" and statement.named_children:
            expression = statement.named_children[0]
            if expression.type != "await_expression":
                return None
    if expression is None:
        return None
    if expression.type == "await_expression":
        awaited = True
        expression = expression.named_children[0] if expression.named_children else None
    if expression is None or expression.type != "invocation_expression" or awaited != asynchronous:
        return None
    return expression


def _arguments(call: Node) -> list[str] | None:
    """The identifiers ``call`` passes, positionally; ``None`` for anything else."""
    listed = call.child_by_field_name("arguments")
    found = []
    for argument in listed.named_children if listed is not None else []:
        if argument.type != "argument" or len(argument.named_children) != 1 or argument.named_children[0].type != "identifier":
            return None
        if any(c.type in ("ref", "out", "in", "name_colon") or _text(c) in ("ref", "out", "in") for c in argument.children[:-1]):
            return None
        found.append(_text(argument.named_children[0]))
    return found


def _calls(call: Node, name: str) -> bool:
    function = call.child_by_field_name("function")
    if function is None:
        return False
    if function.type == "member_access_expression":
        receiver = function.child_by_field_name("expression")
        if receiver is None or receiver.type != "this_expression":
            return False
        function = function.child_by_field_name("name")
    return function is not None and function.type == "identifier" and _text(function) == name


def _empty_constructor(member: Node) -> bool:
    body = member.child_by_field_name("body")
    return (
        _parameters(member) == []
        and not _modifiers(member) & {"static", "extern"}
        and not any(c.type in ("constructor_initializer", "attribute_list", "arrow_expression_clause") for c in member.children)
        and body is not None
        and body.type == "block"
        and not body.named_children
    )


def _stores(member: Node, parameter: str, field_name: str) -> bool:
    """Whether a constructor's body is only ``field = parameter;``."""
    body = member.child_by_field_name("body")
    if body is not None and body.type == "block":
        if len(body.named_children) != 1 or body.named_children[0].type != "expression_statement":
            return False
        expression = body.named_children[0].named_children[0] if body.named_children[0].named_children else None
    elif body is not None and body.type == "arrow_expression_clause":
        expression = body.named_children[0] if body.named_children else None
    else:
        return False
    if expression is None or expression.type != "assignment_expression":
        return False
    left, right = expression.child_by_field_name("left"), expression.child_by_field_name("right")
    if left is not None and left.type == "member_access_expression":
        receiver = left.child_by_field_name("expression")
        left = left.child_by_field_name("name") if receiver is not None and receiver.type == "this_expression" else None
    operator = expression.child_by_field_name("operator")
    return (
        left is not None and left.type == "identifier" and _text(left) == field_name
        and right is not None and right.type == "identifier" and _text(right) == parameter
        and (operator is None or _text(operator) == "=")
        and not any(c.type in ("constructor_initializer", "attribute_list") for c in member.children)
        and not _modifiers(member) & {"static", "extern"}
    )


def _shape(declaration: Node) -> str | None:
    """``"filter"``, ``"middleware"`` or ``"behavior"`` when the class is a
    pass-through as the module docstring says, ``None`` otherwise."""
    if declaration.type != "class_declaration":
        return None
    if _modifiers(declaration) & {"partial", "static", "abstract"}:
        return None
    if any(c.type in ("attribute_list", "parameter_list", "type_parameter_constraints_clause") for c in declaration.children):
        return None
    body = declaration.child_by_field_name("body")
    members = [m for m in (body.named_children if body is not None else []) if m.type != "comment"]
    if body is None or any(m.type == "comment" for m in body.named_children):
        return None
    base = next((c for c in declaration.children if c.type == "base_list"), None)
    bases = [c for c in base.named_children] if base is not None else []
    generic = any(c.type == "type_parameter_list" for c in declaration.children)
    methods = [m for m in members if m.type == "method_declaration"]
    constructors = [m for m in members if m.type == "constructor_declaration"]
    fields = [m for m in members if m.type == "field_declaration"]
    if len(methods) != 1 or len(methods) + len(constructors) + len(fields) != len(members) or len(constructors) > 1:
        return None
    method = methods[0]
    if _modifiers(method) - {"public", "async"} or "public" not in _modifiers(method):
        return None
    if any(c.type in ("attribute_list", "type_parameter_list", "explicit_interface_specifier") for c in method.children):
        return None
    parameters = _parameters(method)
    call = _only_call(method)
    name = _text(method.child_by_field_name("name"))
    if parameters is None or call is None:
        return None
    if len(bases) == 1 and not generic and _simple(bases[0]) in _FILTERS and bases[0].type != "generic_name":
        if fields or (constructors and not _empty_constructor(constructors[0])):
            return None
        if name != _FILTERS[_simple(bases[0])] or len(parameters) != 2:
            return None
        return "filter" if _calls(call, parameters[1][1]) and _arguments(call) == [] else None
    if len(bases) == 1 and bases[0].type in ("generic_name", "qualified_name") and _simple(bases[0]) == "IPipelineBehavior":
        if fields or (constructors and not _empty_constructor(constructors[0])):
            return None
        if name != "Handle" or len(parameters) < 2:
            return None
        delegate = parameters[1][1]
        others = [n for i, (_, n) in enumerate(parameters) if i != 1]
        passed = _arguments(call)
        if not _calls(call, delegate) or passed is None or len(set(passed)) != len(passed):
            return None
        # The same values, in order: the delegate's own parameters.
        if any(p not in others for p in passed) or passed != sorted(passed, key=others.index):
            return None
        return "behavior"
    if not bases and not generic and name in _MIDDLEWARE_METHODS:
        if len(fields) != 1 or len(constructors) != 1 or len(parameters) != 1 or parameters[0][0] != "HttpContext":
            return None
        declared = fields[0]
        if _modifiers(declared) - {"private", "readonly"} or any(c.type == "attribute_list" for c in declared.children):
            return None
        variable = next((c for c in declared.children if c.type == "variable_declaration"), None)
        declarators = [c for c in variable.named_children if c.type == "variable_declarator"] if variable is not None else []
        kind = variable.child_by_field_name("type") if variable is not None else None
        if len(declarators) != 1 or kind is None or _simple(kind) != "RequestDelegate" or len(declarators[0].named_children) != 1:
            return None
        field_name = _text(declarators[0].named_children[0])
        stored = _parameters(constructors[0])
        if stored is None or len(stored) != 1 or _simple_text(stored[0][0]) != "RequestDelegate":
            return None
        if not _stores(constructors[0], stored[0][1], field_name):
            return None
        return "middleware" if _calls(call, field_name) and _arguments(call) == [parameters[0][1]] else None
    return None


def _simple_text(type_text: str) -> str:
    return type_text.rsplit(".", 1)[-1].strip()


def passthroughs(source: str) -> list[tuple[str, str]]:
    """``(class name, shape)`` of each top-level pass-through in ``source``."""
    root = syntax._parse(source.removeprefix("﻿"), "csharp")
    if root.has_error:
        return []
    found = []
    for node in _walk(root):
        if node.type == "class_declaration" and _top_level(node) and (shape := _shape(node)) is not None:
            found.append((_text(node.child_by_field_name("name")), shape))
    return found


def _top_level(node: Node) -> bool:
    parent = node.parent
    while parent is not None and parent.type in ("declaration_list", "namespace_declaration", "file_scoped_namespace_declaration"):
        parent = parent.parent
    return parent is not None and parent.type == "compilation_unit"


# --- the plan ------------------------------------------------------------------


@dataclass
class Plan:
    path: str
    name: str
    shape: str
    #: The class's span in its file, its doc comment included.
    member: tuple[int, int]
    whole_file: bool
    #: path -> ``(start, end, kind)``: ``"statement"`` marks for the engine,
    #: ``"cut"`` for bytes this deletes itself.
    edits: dict[str, list[tuple[int, int, str]]] = field(default_factory=dict)
    #: path -> doc references to delete with their sentences.
    crefs: dict[str, list[bytes]] = field(default_factory=dict)
    #: ``(path, line, text)`` of each prose mention left.
    prose: list[tuple[str, int, str]] = field(default_factory=list)
    registrations: int = 0
    #: The methods its registrations call: a checkout method of the name may do more.
    methods: set[str] = field(default_factory=set)
    attributes: int = 0


class _Kept(Exception):
    pass


def _type_node(identifier: Node) -> Node:
    """The whole type expression an identifier ends: ``A.B.T`` or ``T<,>``."""
    node = identifier
    while node.parent is not None and (
        node.parent.type in ("qualified_name", "alias_qualified_name")
        and (node.parent.child_by_field_name("name") == node or node.parent.named_children[-1] == node)
        or node.parent.type == "generic_name" and node.parent.named_children[0] == node
    ):
        node = node.parent
    return node


def _plain_receiver(node: Node | None) -> bool:
    """An identifier, or a chain of member reads off one: nothing that runs code."""
    while node is not None and node.type == "member_access_expression":
        node = node.child_by_field_name("expression")
    return node is not None and node.type == "identifier"


def _statement(invocation: Node) -> Node | None:
    """The standalone statement ``invocation`` is the whole of."""
    statement = invocation.parent
    if statement is None or statement.type != "expression_statement" or statement.named_children != [invocation]:
        return None
    holder = statement.parent
    if holder is None or holder.type not in ("block", "global_statement"):
        return None
    return statement


def _registration(type_node: Node) -> Node | None:
    """The registration statement the type ``type_node`` is the generic or
    ``typeof`` argument of, as the module docstring lists them."""
    parent = type_node.parent
    if parent is not None and parent.type == "type_argument_list" and len(parent.named_children) == 1:
        generic = parent.parent
        if generic is None or generic.type != "generic_name":
            return None
        method = _text(generic.named_children[0])
        function = generic
        receiver = None
        if generic.parent is not None and generic.parent.type == "member_access_expression" and generic.parent.child_by_field_name("name") == generic:
            function = generic.parent
            receiver = function.child_by_field_name("expression")
        invocation = function.parent
        if invocation is None or invocation.type != "invocation_expression" or invocation.child_by_field_name("function") != function:
            return None
        arguments = invocation.child_by_field_name("arguments")
        if arguments is None or arguments.named_children:
            return None
        if receiver is not None and not _plain_receiver(receiver):
            return None
        filters = receiver is not None and receiver.type == "member_access_expression" and _text(receiver.child_by_field_name("name")) == "Filters"
        if method in _REGISTRATIONS or (method == "UseMiddleware" and receiver is not None) or (method == "Add" and filters):
            return _statement(invocation)
        return None
    if parent is not None and parent.type == "typeof_expression":
        argument = parent.parent
        if argument is None or argument.type != "argument" or argument.named_children != [parent]:
            return None
        arguments = argument.parent
        invocation = arguments.parent if arguments is not None else None
        if invocation is None or invocation.type != "invocation_expression" or len(arguments.named_children) != 1:
            return None
        function = invocation.child_by_field_name("function")
        if function is None or function.type != "member_access_expression":
            return None
        receiver, name = function.child_by_field_name("expression"), function.child_by_field_name("name")
        if not _plain_receiver(receiver) or name is None:
            return None
        filters = receiver.type == "member_access_expression" and _text(receiver.child_by_field_name("name")) == "Filters"
        if (_text(name) == "Add" and filters) or _text(name) == "AddOpenBehavior":
            return _statement(invocation)
    return None


def _called(statement: Node) -> str:
    """The name of the method a registration statement calls."""
    function = statement.named_children[0].child_by_field_name("function")
    if function.type == "member_access_expression":
        function = function.child_by_field_name("name")
    if function.type == "generic_name":
        function = function.named_children[0]
    return _text(function)


#: What each shape's framework types are named, and the namespaces they come from.
_FRAMEWORK = {
    "filter": (("Microsoft.AspNetCore.Mvc.Filters",), ()),
    "behavior": (("Mediator", "MediatR"), ("IPipelineBehavior",)),
    "middleware": (("Microsoft.AspNetCore.Http",), ("RequestDelegate", "HttpContext")),
}


def _lookalike(declaration: Node, shape: str, path: str, file, repo_dir: str, index) -> str | None:
    """Why the step's framework types may not be the framework's: the
    checkout declares (or aliases) a type of their name, or its file does not
    import their namespace by a ``using``, a ``global using`` or a project
    ``<Using>`` that reaches it (a base spelled with its namespace counts)."""
    from flag_cleanup import cross_file_csharp as xcs

    namespaces, names = _FRAMEWORK[shape]
    base = next((c for c in declaration.children if c.type == "base_list"), None)
    bases = list(base.named_children) if base is not None else []
    names = tuple(names) + tuple(n for n in (_simple(b) for b in bases) if n)
    usings, readable = xcs.msbuild_usings(repo_dir)
    if not readable:
        return "a project's <Using> items cannot be read"
    projects = xcs._project_dirs(repo_dir)
    applying = [
        u for u in (*index.global_usings, *usings)
        if (a := xcs._applies(u, path, projects)) is not None
    ]
    local = [xcs._using(n) for n in _walk(file.root) if n.type == "using_directive"]
    for name in names:
        if index.may_declare_type(name):
            return f"the repository may declare a type named {name}"
        if any(u.kind == "alias" and u.alias == name for u in (*applying, *local, *xcs._project_aliases(repo_dir))):
            return f"the repository aliases {name}"
    qualified = all(
        any(" ".join(_text(b).split()).removeprefix("global::").startswith(ns + ".") for ns in namespaces) for b in bases
    ) and bool(bases)
    imported = any(
        u.kind == "namespace" and u.target in namespaces and u.certain for u in (*applying, *local)
    )
    if not imported and not qualified:
        return f"{os.path.relpath(path, repo_dir)} does not import {' or '.join(namespaces)}"
    return None


def _shadowed(methods: set[str], index, repo_dir: str) -> str | None:
    """Why a registration method may be the repository's own: a type of the
    checkout declares a member of its name (for ``Add``, one named like a
    filter collection, or an extension taking one), or a file this cannot
    read whole may."""
    from flag_cleanup.csharp_residue import _text_files

    for method in sorted(methods):
        if index.unreadable or any(words is None or method in words for words in index.unparsed_types):
            return f"a file this cannot read whole may declare {method}"
        for infos in index.by_last.values():
            for info in infos:
                if method in info.members and (method != "Add" or "Filter" in info.last):
                    return f"the repository declares its own {info.last}.{method}"
        if method == "Add":
            extension = re.compile(rb"\bAdd\s*(?:<[^>]*>)?\s*\(\s*this\s+[\w.:<>]*Filter")
            for text_file in _text_files(repo_dir):
                if text_file.suffix == ".cs":
                    try:
                        if extension.search(text_file.read_bytes()):
                            return "the repository declares its own Add extension on a filter collection"
                    except OSError:
                        return f"{os.path.relpath(text_file, repo_dir)} cannot be read"
    return None


_ORDER = re.compile(r"-?\s*\d+|int\.(?:MinValue|MaxValue)")


def _attribute(type_node: Node) -> Node | None:
    """The ``[ServiceFilter(typeof(T), Order = …)]`` attribute ``type_node``
    is the ``typeof`` of: its other arguments may only be an ``Order`` this
    reads as a literal or ``IsReusable = true|false``."""
    typeof = type_node.parent
    if typeof is None or typeof.type != "typeof_expression":
        return None
    argument = typeof.parent
    if argument is None or argument.type != "attribute_argument":
        return None
    listed = argument.parent
    attribute = listed.parent if listed is not None else None
    if attribute is None or attribute.type != "attribute" or _simple(attribute.child_by_field_name("name")) not in _FILTER_ATTRIBUTES:
        return None
    arguments = [a for a in listed.named_children if a.type == "attribute_argument"]
    if not arguments or arguments[0] != argument:
        return None
    for other in arguments[1:]:
        text = " ".join(_text(other).split())
        named = re.fullmatch(r"(Order|IsReusable)\s*=\s*(.+)", text)
        if named is None:
            return None
        key, value = named.groups()
        if (key == "Order" and not _ORDER.fullmatch(value)) or (key == "IsReusable" and value not in ("true", "false")):
            return None
    return attribute


def _line_bounds(data: bytes, start: int, end: int) -> tuple[int, int] | None:
    """The whole lines ``[start, end)`` spans, newline included, when nothing
    else is on them."""
    line_start = data.rfind(b"\n", 0, start) + 1
    line_end = data.find(b"\n", end)
    line_end = len(data) if line_end < 0 else line_end + 1
    if data[line_start:start].strip() or data[end:line_end].strip():
        return None
    return line_start, line_end


def _comments_above(node: Node, data: bytes, offset: int, about: re.Pattern[bytes]) -> int:
    """The absolute start of a ``//`` comment block on its own lines directly
    above ``node`` (no blank line between) that names the type; ``node``'s
    own line start when there is none. A ``///`` doc comment stops it."""
    start = node.start_byte + offset
    comments: list[Node] = []
    previous = node.prev_sibling
    at = start
    while previous is not None and previous.type == "comment":
        gap = data[previous.end_byte + offset : at]
        if gap.count(b"\n") != 1 or gap.strip():
            break
        text = previous.text.lstrip()
        if not text.startswith(b"//") or text.startswith(b"///"):
            break
        if _line_bounds(data, previous.start_byte + offset, previous.end_byte + offset) is None:
            break
        comments.append(previous)
        at = previous.start_byte + offset
        previous = previous.prev_sibling
    if comments and any(about.search(c.text) for c in comments):
        start = comments[-1].start_byte + offset
    return data.rfind(b"\n", 0, start) + 1


def _attribute_cut(attribute: Node, data: bytes, offset: int, about: re.Pattern[bytes]) -> tuple[int, int] | None:
    """The bytes deleting ``attribute`` takes: its whole list on its own
    line(s) with a comment block above that names the type, or the list
    and the space after it on a shared line, or the attribute and one comma
    when its list holds others."""
    listed = attribute.parent
    if listed is None or listed.type != "attribute_list":
        return None
    attributes = [c for c in listed.named_children if c.type == "attribute"]
    if any(c.type == "comment" for c in listed.children):
        return None
    if len(attributes) > 1:
        index = attributes.index(attribute)
        if index + 1 < len(attributes):
            return attribute.start_byte + offset, attributes[index + 1].start_byte + offset
        return attributes[index - 1].end_byte + offset, attribute.end_byte + offset
    if any(c.type == "attribute_target_specifier" for c in listed.children):
        return None
    start, end = listed.start_byte + offset, listed.end_byte + offset
    whole = _line_bounds(data, start, end)
    if whole is not None:
        return _comments_above(listed, data, offset, about), whole[1]
    following = re.match(rb"[ \t]*", data[end:])
    return start, end + (following.end() if following else 0)


def _statement_span(statement: Node, data: bytes, offset: int, about: re.Pattern[bytes]) -> tuple[int, int]:
    from flag_cleanup.csharp_residue import _owned_comments

    return _owned_comments(statement, data[offset:], statement.start_byte, about) + offset, statement.end_byte + offset


def plan(path: str, name: str, shape: str, repo_dir: str) -> Plan:
    """What deleting the pass-through ``name`` of ``path`` takes, or
    :class:`_Kept` saying why it stays."""
    from flag_cleanup import ctor_param_csharp, cross_file_csharp as xcs, wrapper_csharp
    from flag_cleanup.csharp_residue import _read, _text_files

    file = _read(path)
    declaration = next(
        (n for n in _walk(file.root) if n.type == "class_declaration" and _top_level(n)
         and _text(n.child_by_field_name("name")) == name),
        None,
    )
    if declaration is None or _shape(declaration) != shape:
        raise _Kept("it is no longer a pass-through")
    if "public" in _modifiers(declaration) and wrapper_csharp.published(path, repo_dir):
        raise _Kept("it is public in a project that may be packed and used outside the repository")
    index = xcs.csharp_index(repo_dir)
    # One declaration, and no file this cannot read whole that may declare another.
    if len(index.by_last.get(name, ())) != 1 or index.unreadable or any(
        words is None or name in words for words in index.unparsed_types
    ):
        raise _Kept(f"another type may be named {name}")
    member = ctor_param_csharp.declaration_span(declaration, file.data[file.offset :])
    member = (member[0] + file.offset, member[1] + file.offset)
    rest = file.data[file.offset : member[0]] + file.data[member[1] :]
    left = syntax._parse(rest.decode("utf-8", "replace"), "csharp")
    kept = {"compilation_unit", "using_directive", "file_scoped_namespace_declaration", "namespace_declaration",
            "declaration_list", "qualified_name", "identifier", "name_equals", "alias_qualified_name"}
    whole_file = not left.has_error and all(n.type in kept or not n.is_named for n in _walk(left))
    planned = Plan(path, name, shape, member, whole_file)
    word = re.compile(rb"(?<![\w@])@?" + re.escape(name.encode()) + rb"(?!\w)")
    cref = re.compile(rb"""<(?:see|seealso)\s+cref\s*=\s*(["'])(?:[\w.]+\.)?""" + re.escape(name.encode()) + rb"""(?:\{[^"'<>]*\})?\1\s*/>""")
    resolved = str(Path(path).resolve())
    for text_file in _text_files(repo_dir):
        try:
            data = text_file.read_bytes()
        except OSError:
            raise _Kept(f"{os.path.relpath(text_file, repo_dir)} cannot be read") from None
        if not word.search(data):
            continue
        where = str(text_file.resolve())
        relative = os.path.relpath(text_file, repo_dir)
        if text_file.name.lower().endswith(_PROSE) and not _SNAPSHOT.search(text_file.name):
            for match in word.finditer(data):
                line = data.count(b"\n", 0, match.start()) + 1
                planned.prose.append((where, line, _line_text(data, match.start())))
            continue
        if text_file.suffix != ".cs":
            raise _Kept(f"{relative} names it")
        current = file if where == resolved else _read(where)
        if current.root.has_error:
            raise _Kept(f"{relative} does not parse")
        _uses(current, where, relative, declaration if where == resolved else None, name, word, cref, planned, repo_dir)
    if any(where == resolved for where in planned.edits) and whole_file:
        raise _Kept("its own file also uses it")
    reason = _lookalike(declaration, shape, resolved, file, repo_dir, index) or _shadowed(planned.methods, index, repo_dir)
    if reason is not None:
        raise _Kept(reason)
    return planned


def _line_text(data: bytes, at: int) -> str:
    start = data.rfind(b"\n", 0, at) + 1
    end = data.find(b"\n", at)
    return data[start : end if end >= 0 else len(data)].decode("utf-8", "replace").strip()[:120]


def _uses(file, where: str, relative: str, declaration: Node | None, name: str, word, cref, planned: Plan, repo_dir: str) -> None:
    """Record each use of ``name`` in ``file`` the plan deletes, or raise
    :class:`_Kept` for one it may not."""
    about = re.compile(rb"(?<![\w@])" + re.escape(name.encode()) + rb"(?!\w)")
    inside = (
        (declaration.start_byte, declaration.end_byte) if declaration is not None else None
    )
    spans: list[tuple[int, int]] = []
    for node in _walk(file.root):
        if inside is not None and inside[0] <= node.start_byte and node.end_byte <= inside[1]:
            continue
        line = node.start_point[0] + 1
        if node.type == "comment":
            if not word.search(node.text):
                continue
            tags = [m.group(0) for m in cref.finditer(node.text)]
            if b"cref" in cref.sub(b"", node.text) and re.search(rb"cref\s*=\s*[\"'][^\"']*" + re.escape(name.encode()), cref.sub(b"", node.text)):
                raise _Kept(f"{relative}:{line}: a doc comment names it in a form this cannot delete")
            planned.crefs.setdefault(where, []).extend(tags)
            if word.search(cref.sub(b"", node.text)):
                planned.prose.append((where, line, _text(node).strip()[:120]))
            continue
        if node.type in ("string_literal", "verbatim_string_literal", "raw_string_literal", "interpolated_string_expression", "character_literal"):
            if word.search(node.text):
                raise _Kept(f"{relative}:{line}: a string names it")
            continue
        if node.type != "identifier" or _text(node).removeprefix("@") != name:
            continue
        if any(s <= node.start_byte < e for s, e in spans):
            continue
        type_node = _type_node(node)
        statement = _registration(type_node)
        if statement is not None:
            span = _statement_span(statement, file.data, file.offset, about)
            planned.edits.setdefault(where, []).append((*span, "statement"))
            planned.registrations += 1
            planned.methods.add(_called(statement))
            spans.append((statement.start_byte, statement.end_byte))
            continue
        attribute = _attribute(type_node)
        if attribute is not None:
            cut = _attribute_cut(attribute, file.data, file.offset, about)
            if cut is None:
                raise _Kept(f"{relative}:{line}: an attribute this cannot delete applies it")
            planned.edits.setdefault(where, []).append((*cut, "cut"))
            planned.attributes += 1
            spans.append((attribute.start_byte, attribute.end_byte))
            continue
        raise _Kept(f"{relative}:{line}: {' '.join(_line_text(file.data, node.start_byte + file.offset).split())[:80]}")
    # A comment the deletions take is not prose left behind.
    cut = [(s, e) for s, e, _ in planned.edits.get(where, [])]
    planned.prose = [
        p for p in planned.prose
        if p[0] != where or not any(s <= _offset_of_line(file.data, p[1]) < e for s, e in cut)
    ]
    for tag in dict.fromkeys(planned.crefs.get(where, [])):
        at = file.data.find(tag)
        while at >= 0:
            if not any(s <= at < e for s, e in cut):
                reason = cs_doc_crefs.refusal(file.data, at, planned.crefs[where], where, repo_dir)
                if reason is not None:
                    raise _Kept(f"{relative}:{file.data.count(b'\n', 0, at) + 1}: {reason}")
            at = file.data.find(tag, at + 1)


def _offset_of_line(data: bytes, line: int) -> int:
    at = 0
    for _ in range(line - 1):
        at = data.find(b"\n", at) + 1
    return at


# --- applying it -----------------------------------------------------------------


def apply(planned: Plan, engine: Callable[[list[str], str], object]) -> list[str]:
    """Write ``planned``; returns the paths it changed (the class's own file,
    when it goes whole, is left for :func:`file_deletion.delete`). On any
    failure every byte goes back and :class:`_Kept` says why."""
    paths = sorted({*planned.edits, *planned.crefs, *([] if planned.whole_file else [planned.path])})
    git_ops.before_writing(paths)
    before = {path: Path(path).read_bytes() for path in paths}
    sentinel = choose_sentinel(before.values())
    if sentinel is None:
        raise _Kept("no free sentinel name")
    edits = {path: list(spans) for path, spans in planned.edits.items()}
    if not planned.whole_file:
        edits.setdefault(planned.path, []).append((*planned.member, "type"))
    marked: dict[str, bytes] = {}
    try:
        for path in paths:
            out = before[path]
            for start, end, kind in sorted(edits.get(path, []), reverse=True):
                out = out[:start] + (b"" if kind == "cut" else CSHARP_FORMS[kind].format(sentinel).encode("ascii")) + out[end:]
            marked[path] = out
            Path(path).write_bytes(out)
        engined = [p for p in paths if any(kind != "cut" for _, _, kind in edits.get(p, []))]
        if engined:
            engine(engined, render_rules("csharp", [], sentinel))
        for path in paths:
            out = Path(path).read_bytes()
            if path in engined:
                out = tidy_lines(marked[path], tidy(marked[path], out))
            tags = list(dict.fromkeys(planned.crefs.get(path, [])))
            if tags:
                out = cs_doc_crefs.delete_tags(out, tags)
            Path(path).write_bytes(out)
        failure = _postcondition(planned, paths, before, sentinel)
    except cs_doc_crefs.Refused as exc:
        failure = str(exc)
    except Exception as exc:  # noqa: BLE001 - any surprise: put the bytes back
        failure = f"{type(exc).__name__}: {exc}"
    if failure is not None:
        for path, data in before.items():
            Path(path).write_bytes(data)
        raise _Kept(f"postcondition: {failure}")
    return [path for path in paths if Path(path).read_bytes() != before[path]]


def _errors(data: bytes) -> int:
    root = syntax._parse(data.decode("utf-8", "replace").removeprefix("﻿"), "csharp")
    return sum(1 for n in _walk(root) if n.type == "ERROR" or n.is_missing)


def _postcondition(planned: Plan, paths: list[str], before: dict[str, bytes], sentinel: str) -> str | None:
    word = re.compile(rb"(?<![\w@])" + re.escape(planned.name.encode()) + rb"(?!\w)")
    for path in paths:
        after = Path(path).read_bytes()
        if sentinel.encode("ascii") in after:
            return f"{path}: a mark was not consumed"
        if _errors(after) > _errors(before[path]):
            return f"{path}: parses worse"
        root = syntax._parse(after.decode("utf-8", "replace").removeprefix("﻿"), "csharp")
        if any(n.type == "identifier" and word.fullmatch(n.text) for n in _walk(root)):
            return f"{path}: {planned.name} is still named"
    return None


def _candidates(summaries) -> list[tuple[str, str, str]]:
    """``(path, class, shape)`` of each pass-through this run made: one in
    a C# file it changed, which was not one in the file as it was."""
    found = []
    for summary in summaries:
        if not str(summary.path).endswith(".cs") or summary.original_content == summary.content:
            continue
        if file_deletion.deleted(summary):
            continue
        before = set(passthroughs(summary.original_content))
        for name, shape in passthroughs(summary.content):
            if (name, shape) not in before:
                found.append((str(Path(summary.path).resolve()), name, shape))
    return found


_WHAT = {"filter": "the request", "middleware": "the request", "behavior": "the message"}


def remove(
    summaries: list,
    repo_dir: str,
    rewrite: Callable,
    engine: Callable[[list[str], str], object],
) -> tuple[list, tuple[tuple[str, str, str], ...]]:
    """Delete every pass-through this run made (see the module docstring),
    or report it. Returns the summaries and the ``bindings`` rows."""
    rows: list[tuple[str, str, str]] = []
    summaries = list(summaries)
    for path, name, shape in _candidates(summaries):
        relative = os.path.relpath(path, repo_dir)
        described = f"{name}, a {shape} left only passing {_WHAT[shape]} on"
        try:
            planned = plan(path, name, shape, repo_dir)
            originals = {p: Path(p).read_bytes() for p in {planned.path, *planned.edits, *planned.crefs}}
            changed = apply(planned, engine)
        except _Kept as kept:
            logger.info("keeping %s: %s", described, kept)
            rows.append((relative, KEPT, f"{described}: kept, because {kept}"))
            continue
        except Exception as exc:  # noqa: BLE001 - never refuses the flag
            logger.warning("keeping %s: %s: %s", described, type(exc).__name__, exc)
            rows.append((relative, KEPT, f"{described}: kept, because it could not be judged"))
            continue
        uses = []
        if planned.registrations:
            uses.append(f"{planned.registrations} registration{'' if planned.registrations == 1 else 's'}")
        if planned.attributes:
            uses.append(f"{planned.attributes} attribute{'' if planned.attributes == 1 else 's'} applying it")
        gone = " with its file" if planned.whole_file else ""
        rows.append((relative, DELETED, f"{described}: deleted{gone}" + (f", and {' and '.join(uses)}" if uses else "")))
        rows += [(os.path.relpath(p, repo_dir), NAMED, f"line {line}: {text}") for p, line, text in planned.prose]
        by_key = {str(Path(s.path).resolve()): i for i, s in enumerate(summaries)}
        for changed_path in changed:
            text = Path(changed_path).read_text(encoding="utf-8")
            at = by_key.get(changed_path)
            if at is None:
                summaries.append(rewrite(changed_path, originals[changed_path].decode("utf-8"), text))
            else:
                old = summaries[at]
                summaries[at] = rewrite(old.path, old.original_content, text)
        if planned.whole_file:
            summaries = file_deletion.delete(summaries, [planned.path], rewrite)
    return summaries, tuple(rows)
