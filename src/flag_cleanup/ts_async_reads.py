"""Which un-awaited accessor reads may become a bare literal, in TypeScript and JavaScript.

An accessor the project names (``accessors: isEnabled``) is cloned from the
SDK's synchronous seed, so an un-awaited call folded to a bare boolean. When
the accessor really returns a Promise that changes the type of the expression
it sits in: ``return client.isEnabled(...)`` became ``return true`` and every
caller that awaits it, chains ``.then`` or asserts with ``.resolves`` broke.

The name alone cannot say which kind of accessor it is, so each READ is decided
on its own, around two invariants.

**INV-1.** ``Promise.resolve(<lit>)`` is written only on LOCAL, certain
evidence: the enclosing function's explicit ``Promise``/``PromiseLike`` return
annotation, or a receiver resolved soundly to a member with an explicit
Promise return type. A scan of the name's declarations across the repository
can never produce it.

**INV-2.** A bare literal is never written when there is ANY Promise evidence:
at the use site (the result is the object of a member access, ``as``/
``satisfies Promise<..>``, an argument of ``Promise.all`` and friends, the
subject of ``expect(..).resolves``), at the receiver's declaration, or in a
declaration of the name anywhere in the repository that is, or could be, async.
Such a read is left, and the residual scan reports its file.

Order, first match wins, after parentheses, ``!`` (non-null), ``as`` and
``satisfies`` around the read are looked through:

0. Use-site evidence: leave.
1. The read is what an ``async`` function returns: the literal (the function
   wraps it).
2. The read is what a function with an explicit return type returns:
   ``Promise<..>`` gives ``Promise.resolve``, exactly ``boolean`` gives the
   literal, anything else leaves. A read that is only an arm of a ternary or an
   operand of ``&&``/``||``/``??`` in return position folds only inside an
   ``async`` function or one annotated exactly ``boolean``, and is left
   otherwise.
3. The receiver is a parameter, variable or ``this.field`` whose NEAREST
   binding carries a type annotation, resolved through the file's own
   declarations or relative imports to one declaring file, whose members of
   that name agree: ``Promise`` gives ``Promise.resolve`` where the read is
   returned (left elsewhere), ``boolean`` gives the literal, a mix leaves.
   Anything unresolvable (a package type, a destructured binding, a deeper
   ``this`` chain) falls through.
4. By name: any declaration in the repository that is async, Promise-typed,
   documented as returning a Promise, or could be (an explicit return type that
   is not a primitive or a union of primitives, no return type on a signature,
   a body that returns a call other than one of an audited package export
   (``SYNC_PACKAGE_EXPORTS``) or a built-in whose result is never a Promise
   (:func:`_builtin_result`), a const initialised from a call, a ``.then``
   chain) leaves the read; none folds it. Test files are not read, and in test
   support directories (``tests/``, ``__mocks__/``, ...) a fake whose returns
   call nothing does not count. A read that is not returned folds.
5. A read returned from a function nothing annotates folds only on evidence
   that it is synchronous: an audited SDK accessor imported from its package
   (``SYNC_AUDITS``), a call reaching a declaration annotated ``boolean``, a
   callee reached exactly whose declarations are proven to return no Promise
   (``_exact_sync``), or a wrapper that declares a primitive return type.
   Without it, only a
   module-private wrapper whose every caller, all in its own file, only tests
   the result folds (``_private_only_tested``); anything else leaves, with the
   advice that unblocks it.

An accessor with at least one read that does not fold to the literal is
"managed": its un-awaited reads are marked per site (see ``piranha_runner``)
instead of matched by the bare-call clone. Awaited reads fold as before; an
awaited read through a key constant is not folded for a managed accessor.
"""

from __future__ import annotations

import functools
import json
import os
import re
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from tree_sitter import Node

from flag_cleanup import kotlin_sentinel, mock_stubs, rule_synthesis, source_bytes, source_index, ts_new, ts_syntax

_EXTENSIONS = {".ts": "ts", ".tsx": "tsx", ".js": "js", ".jsx": "js", ".mjs": "js", ".cjs": "js", ".mts": "ts", ".cts": "ts"}

#: The argument of a ``sentinel(<tag>)`` call, which the promise rule in
#: ``rules/ts.toml`` turns into ``Promise.resolve(<literal>)``.
PROMISE_TAG = "FF_CLEANUP_PROMISE_READ"

LITERAL, PROMISE, LEAVE = "literal", "promise", "leave"

_PROMISE_TYPE = re.compile(r"\A\s*:?\s*(?:Promise|PromiseLike)\s*<")
_PROMISEISH = re.compile(
    r"Promise|Awaitable|Thenable|\.then\s*\(|\.catch\s*\(|\.finally\s*\(|\bfetch\s*\(|Resolved|Rejected|\basync\b"
)
_JSDOC_PROMISE = re.compile(r"@returns?\s*\{[^}]*Promise", re.DOTALL)

_FUNCTION_NODES = frozenset(
    {"function_declaration", "function_expression", "function", "arrow_function", "method_definition", "generator_function", "generator_function_declaration"}
)
_SIGNATURE_KINDS = frozenset({"method_signature", "function_signature", "abstract_method_signature"})
_CALLABLE_KINDS = _SIGNATURE_KINDS | {"method_definition", "function_declaration"}
_VALUE_KINDS = frozenset({"property_signature", "public_field_definition", "variable_declarator", "pair"})
#: The declarations that bind a name a bare ``name(...)`` call can reach. A
#: member (a property, field, method or signature) is reached only through
#: its object.
_BINDING_KINDS = frozenset({"variable_declarator", "function_declaration", "function_signature"})
_FUNCTION_VALUES = frozenset({"arrow_function", "function_expression", "function"})


def _text(node: Node) -> str:
    return node.text.decode("utf-8", errors="replace")


def _has_async_token(node: Node) -> bool:
    return any(child.type == "async" for child in node.children)


def return_kind(type_node: Node | None) -> str:
    """``promise`` / ``sync`` / ``other`` for an explicit return type annotation."""
    if type_node is None:
        return "none"
    text = _text(type_node).strip().lstrip(":").strip()
    if _PROMISE_TYPE.match(": " + text) and _whole_generic(text):
        return "promise"
    if text == "boolean" or _nullable_boolean(text):
        return "sync"
    return "other"


def _nullable_boolean(text: str) -> bool:
    """``boolean | undefined`` and ``boolean | null`` in any order: a hook that
    has no value while its client loads. No Promise can be one of its
    members, so it is the same evidence as ``boolean``."""
    parts = {part.strip() for part in text.lstrip("|").split("|")}
    return "boolean" in parts and parts <= {"boolean", "undefined", "null"}


def _whole_generic(text: str) -> bool:
    """True when ``text`` is ONE ``Name<…>`` type and nothing more.

    The `<` that opens the type arguments must close at the very last
    character: `Promise<boolean> | boolean`, `Promise<boolean>[]` and
    `Promise<boolean> & X` are unions, arrays and intersections, not a
    Promise, so they are not written as ``Promise.resolve``.
    """
    start = text.find("<")
    if start < 0 or not text.endswith(">"):
        return False
    depth = 0
    for index in range(start, len(text)):
        char = text[index]
        if char == "<":
            depth += 1
        elif char == ">" and text[index - 1] != "=":
            depth -= 1
            if depth == 0:
                return index == len(text) - 1
    return False


def _function_type(node: Node | None) -> Node | None:
    """The first ``function_type`` anywhere in ``node``: evidence that an
    annotation mentions a function, never proof of what it returns (see
    :func:`_whole_function_type` and :func:`_sync_function_annotation`)."""
    if node is None:
        return None
    for child in ts_syntax._walk(node):
        if child.type == "function_type":
            return child
    return None


def _bare_type(node: Node | None) -> Node | None:
    """``node`` through ``type_annotation`` and ``parenthesized_type``."""
    while node is not None and node.type in ("type_annotation", "parenthesized_type"):
        node = next((c for c in node.named_children if c.type != "comment"), None)
    return node


def _whole_function_type(annotation: Node | None) -> Node | None:
    """The annotation itself when it IS a function type (through
    ``type_annotation`` and parentheses): ``(k: string) => R``. A function
    type inside a union, an object type, a generic argument or an alias is
    not one."""
    bare = _bare_type(annotation)
    return bare if bare is not None and bare.type == "function_type" else None


def _union_members(node: Node) -> list[Node]:
    members: list[Node] = []
    for child in node.named_children:
        if child.type == "comment":
            continue
        child = _bare_type(child)
        if child is None:
            continue
        members.extend(_union_members(child) if child.type == "union_type" else [child])
    return members


def _sync_function_annotation(annotation: Node | None) -> bool:
    """Whether an annotation PROVES its value is a function returning a
    primitive, or nothing callable: the annotation itself (through
    ``type_annotation``, parentheses and the file's own type aliases,
    :func:`_annotation_members`) is a function type whose return type is
    proven primitive (:func:`_proven_primitive`), or a union whose every
    member is such a function type or ``null``/``undefined``. Nothing else
    proves it: not an alias of another file, a generic (``Wrap<(k) =>
    boolean>`` may be ``(k) => Promise<boolean>``), an object type with a
    call signature, or a union with any other member, whatever order its
    members come in."""
    members = _annotation_members(annotation)
    functions = 0
    for member in members:
        if member.type == "function_type":
            if not _proven_primitive(member.child_by_field_name("return_type")):
                return False
            functions += 1
        elif _text(member).strip() not in ("null", "undefined"):
            return False
    return functions > 0


#: How many type aliases, and type parameter constraints, a proof follows.
_LOCAL_TYPE_DEPTH = 4
#: Declarations that give a type its name in a file.
_TYPE_NAMERS = frozenset(
    {"type_alias_declaration", "interface_declaration", "class_declaration", "abstract_class_declaration",
     "enum_declaration", "internal_module", "module"}
)


def _annotation_members(annotation: Node | None, depth: int = 0) -> list[Node]:
    """The members of an annotation's union (one member when it is no union),
    each through parentheses and, when it is a plain reference to a type
    alias of its own file (:func:`_local_alias`), through that alias. Empty
    when there is no annotation."""
    bare = _bare_type(annotation)
    if bare is None:
        return []
    members: list[Node] = []
    for member in _union_members(bare) if bare.type == "union_type" else [bare]:
        alias = _local_alias(member) if member.type == "type_identifier" and depth < _LOCAL_TYPE_DEPTH else None
        if alias is not None:
            expanded = _annotation_members(alias.child_by_field_name("value"), depth + 1)
            members.extend(expanded or [member])
        else:
            members.append(member)
    return members


def _proven_primitive(type_node: Node | None, depth: int = 0) -> bool:
    """A return type that no Promise can be: :func:`_primitive_return`, or a
    union whose every member is a primitive keyword or literal type, a type
    parameter whose CONSTRAINT is proven primitive (``T extends boolean |
    string``; an unconstrained one may be instantiated as a Promise), or a
    plain reference to a type alias of the same file whose value is proven
    primitive. ``any``, ``unknown``, an object, a generic, an import and
    anything else prove nothing."""
    if _primitive_return(type_node):
        return True
    bare = _bare_type(type_node)
    if bare is None or depth >= _LOCAL_TYPE_DEPTH:
        return False
    if bare.type == "union_type":
        return all(_proven_primitive(member, depth + 1) for member in _union_members(bare))
    if bare.type != "type_identifier":
        return False
    parameter = _type_parameter_of(bare)
    if parameter is not None:
        # A bare reference to a generic alias or interface instantiates the
        # parameter with its DEFAULT, which the constraint does not bound
        # (`<T extends boolean = any>`): both must be proven.
        constraint = parameter.child_by_field_name("constraint")
        default = parameter.child_by_field_name("value")
        return (
            constraint is not None
            and _proven_primitive(_bare_constraint(constraint), depth + 1)
            and (default is None or _proven_primitive(_bare_constraint(default), depth + 1))
        )
    alias = _local_alias(bare)
    return alias is not None and _proven_primitive(alias.child_by_field_name("value"), depth + 1)


def _bare_constraint(constraint: Node) -> Node | None:
    """The type of a ``constraint`` (``extends T``) or ``default_type`` (``= T``) node."""
    return next((c for c in constraint.named_children if c.type != "comment"), None)


def _type_parameter_of(reference: Node) -> Node | None:
    """The ``type_parameter`` a type name means, read lexically: the nearest
    enclosing declaration (a function type, a function, an alias, a class, an
    interface, a method) whose type parameters declare the name."""
    name = _text(reference)
    current = reference.parent
    while current is not None:
        parameters = current.child_by_field_name("type_parameters")
        if parameters is not None:
            for parameter in parameters.named_children:
                declared = parameter.child_by_field_name("name") if parameter.type == "type_parameter" else None
                if declared is not None and _text(declared) == name:
                    return parameter
        current = current.parent
    return None


def _local_alias(reference: Node) -> Node | None:
    """The ``type_alias_declaration`` a plain type name means when it can be
    told from its own file alone: no type parameter in scope is so named, and
    the file declares the name exactly once, at its top, as a type alias, with
    no import, interface, class, enum or namespace of the same name anywhere
    in it (any of which could merge with or shadow it)."""
    if _type_parameter_of(reference) is not None:
        return None
    name = _text(reference)
    root = reference
    while root.parent is not None:
        root = root.parent
    found: list[Node] = []
    for node in ts_syntax._walk(root):
        if node.type in _TYPE_NAMERS:
            declared = node.child_by_field_name("name")
            if declared is not None and _text(declared) == name:
                found.append(node)
        elif node.type in ("import_statement", "import_alias") and any(
            leaf.type in ("identifier", "type_identifier") and _text(leaf) == name for leaf in ts_syntax._walk(node)
        ):
            return None
    if len(found) != 1 or found[0].type != "type_alias_declaration":
        return None
    holder = found[0].parent
    if holder is not None and holder.type == "export_statement":
        holder = holder.parent
    return found[0] if holder is not None and holder.type == "program" else None


def _nested_type_declaration(tree: Node, name: str) -> bool:
    """Whether the file declares a type ``name`` anywhere but at its top
    level (in a block, a namespace or ``declare global``), which a reference
    inside that scope would mean instead of the top-level one."""
    for node in ts_syntax._walk(tree):
        if node.type in _TYPE_NAMERS:
            declared = node.child_by_field_name("name")
            if declared is not None and _text(declared) == name:
                holder = node.parent
                if holder is not None and holder.type == "export_statement":
                    holder = holder.parent
                if holder is None or holder.type != "program":
                    return True
    return False


#: Comments that switch the compiler's checking off for a file or a line.
_NO_CHECK = re.compile(rb"@ts-nocheck")
_SUPPRESSED = re.compile(rb"@ts-(?:ignore|expect-error)")


def _unchecked(node: Node, value: Node | None = None) -> bool:
    """Whether the compiler may not have checked ``value`` against the type
    ``node`` declares: the file says ``@ts-nocheck``, or ``value`` holds a
    ``@ts-ignore`` / ``@ts-expect-error`` comment. Either lets an ``async``
    function through a type that says it returns a primitive."""
    if _NO_CHECK.search(source_bytes.of(node)):
        return True
    return value is not None and _SUPPRESSED.search(value.text or b"") is not None


def _asserts_type(value: Node | None) -> bool:
    """Whether ``value`` holds a type assertion anywhere (``x as T``,
    ``<T>x``), outermost or not (``c ? a : (b as any)``, ``(k) => load(k) as
    any``): the compiler takes its type on the author's word, so what the
    value is checked against may be ``any``. ``as const`` is no assertion of
    another type; ``satisfies`` and ``!`` are checked or drop only
    ``null``."""
    if value is None:
        return False
    for node in ts_syntax._walk(value):
        if node.type == "type_assertion":
            return True
        if node.type == "as_expression":
            last = node.children[-1] if node.children else None
            if last is None or last.is_named or last.type != "const":  # `x as const`: an anonymous `const` token
                return True
    return False


#: A type that names ``any`` or ``unknown`` anywhere, generics included.
_NAMES_ANY = re.compile(r"\b(?:any|unknown)\b")

#: How many hooks deep a typed hook's return is followed through calls.
_TYPED_ROOT_DEPTH = 4


#: The nodes that mention a value's name (a binder of the same name is one too).
_MENTION_NODES = frozenset(
    {"identifier", "shorthand_property_identifier", "shorthand_property_identifier_pattern"}
)


def _mentions_this(node: Node) -> bool:
    return any(n.type == "this" for n in ts_syntax._walk(node))


def _member_only_read(access: Node) -> bool:
    """Whether the member read ``access`` (``x.k``, ``x['k']``) is only read:
    not written by an assignment, an update, ``delete``, a destructuring
    pattern, an assignment pattern's left side or a ``for … in/of`` head, and
    not called (a call hands the object on as ``this``)."""
    holder = access.parent
    if holder is None or _written_target(access):
        return False
    if holder.type in ("array_pattern", "object_pattern", "pair_pattern", "rest_pattern", "object_assignment_pattern"):
        return False
    if holder.type == "assignment_pattern" and holder.child_by_field_name("left") == access:
        return False
    if holder.type in ("for_in_statement", "for_of_statement") and holder.child_by_field_name("left") == access:
        return False
    if holder.type == "unary_expression" and any(c.type == "delete" for c in holder.children):
        return False
    return not (holder.type == "call_expression" and holder.child_by_field_name("function") == access)


def _returns_primitives(function: Node) -> bool:
    """Whether a function a name holds returns no Promise by itself: not
    ``async`` or a generator, and either declared to return a primitive or
    returning only what is certainly one."""
    if _has_async_token(function) or any(c.type == "*" for c in function.children):
        return False
    declared = function.child_by_field_name("return_type")
    if declared is not None:
        return _proven_primitive(declared)
    returns = _returned_expressions(function)
    return bool(returns) and all(r is not None and _certainly_boolean(r) for r in returns)


def _visible_declarator(use: Node) -> Node | None:
    """The declarator of the name ``use`` in the nearest block around it that
    declares it directly; ``None`` when a function on the way takes the name as
    a parameter, or none declares it."""
    name = _text(use)
    scope = use.parent
    while scope is not None:
        if scope.type in ("statement_block", "program"):
            for statement in scope.named_children:
                if statement.type == "export_statement":
                    statement = statement.child_by_field_name("declaration") or statement
                if statement.type not in ("lexical_declaration", "variable_declaration"):
                    continue
                for declarator in statement.named_children:
                    bound = declarator.child_by_field_name("name")
                    if bound is not None and bound.type == "identifier" and _text(bound) == name:
                        return declarator
        elif scope.type in _FUNCTION_NODES:
            parameters = scope.child_by_field_name("parameters") or scope.child_by_field_name("parameter")
            if _binds(parameters, name):
                return None
        scope = scope.parent
    return None


def _only_member_reads(declarator: Node, accessor: str) -> bool:
    """Whether every mention of the name ``declarator`` binds, in the block
    (for a ``var``, the function) it is declared in, only reads a member of it
    (:func:`_member_only_read`), calls ``accessor`` on it, or names it in a
    type. An exported declaration refuses."""
    name_node = declarator.child_by_field_name("name")
    declaration = declarator.parent
    if name_node is None or name_node.type != "identifier" or declaration is None:
        return False
    if declaration.parent is None or declaration.parent.type == "export_statement":
        return False
    scope = declaration.parent
    while scope.parent is not None and (
        scope.type not in ("statement_block", "program")
        if declaration.type == "lexical_declaration"
        else scope.type not in _FUNCTION_NODES
    ):
        scope = scope.parent
    name = _text(name_node)
    for node in ts_syntax._walk(scope):
        if node.type not in _MENTION_NODES or _text(node) != name or node == name_node:
            continue
        holder = node.parent
        if holder is not None and holder.type in ("member_expression", "subscript_expression") and (
            holder.child_by_field_name("object") == node
        ):
            if _member_only_read(holder):
                continue
            prop = holder.child_by_field_name("property")
            call = holder.parent
            if (
                prop is not None and _text(prop) == accessor and call is not None
                and call.type == "call_expression" and call.child_by_field_name("function") == holder
            ):
                continue
            return False
        if node.type == "identifier" and _in_type(node):
            continue
        return False
    return True


def _returned_by(node: Node, function: Node) -> bool:
    """Whether ``node`` is a value ``function`` itself returns: through
    parentheses, ``!``, a ternary's arms and either side of ``&&``, ``||``
    and ``??``, the argument of one of its own ``return`` statements or its
    arrow body."""
    current = node
    while True:
        up = current.parent
        if up is None:
            return False
        if up.type in ("parenthesized_expression", "non_null_expression"):
            current = up
            continue
        if up.type == "ternary_expression" and up.child_by_field_name("condition") != current:
            current = up
            continue
        if up.type == "binary_expression":
            operator = up.child_by_field_name("operator")
            if operator is not None and _text(operator) in _LOGICAL:
                current = up
                continue
            return False
        break
    if up.type == "return_statement":
        owner = _enclosing_function(up)
    elif up.type == "arrow_function" and up.child_by_field_name("body") == current:
        owner = up
    else:
        return False
    return owner is not None and (owner.start_byte, owner.end_byte) == (function.start_byte, function.end_byte)


def _plain_entry_key(entry: Node) -> str | None:
    """The name an object literal's entry declares, when it is written
    plainly: a property name, a string without escapes or a number. None for
    a computed key, an escaped one, or an entry of another kind."""
    if entry.type == "shorthand_property_identifier":
        return _text(entry)
    if entry.type not in ("pair", "method_definition"):
        return None
    key = entry.child_by_field_name("key" if entry.type == "pair" else "name")
    if key is None:
        return None
    if key.type in ("property_identifier", "number"):
        return _text(key)
    if key.type == "string" and "\\" not in _text(key):
        return _text(key)[1:-1]
    return None


def _binds_name(scope: Node, name: str) -> bool:
    """Whether anything in ``scope`` (a function, its parameters and its
    body, nested functions included) declares ``name``: a parameter or
    pattern binder, a declarator, a function or class declaration."""
    for node in ts_syntax._walk(scope):
        if node.type not in ("identifier", "shorthand_property_identifier_pattern") or _text(node) != name:
            continue
        parent = node.parent
        if _binder_site(node) is not None:
            return True
        if parent is not None and parent.type in ("variable_declarator", "function_declaration", "class_declaration") and (
            parent.child_by_field_name("name") == node
        ):
            return True
        if parent is not None and parent.type in ("required_parameter", "optional_parameter"):
            return True
    return False


def _body_const(function: Node, name: str) -> Node | None:
    """The value of the one ``const`` declarator of ``name`` directly in the
    statements of ``function``'s body, when nothing else in the body binds
    or assigns the name."""
    body = function.child_by_field_name("body")
    if body is None or body.type != "statement_block":
        return None
    found: list[Node] = []
    for node in ts_syntax._walk(body):
        if node.type in ("identifier", "shorthand_property_identifier_pattern") and _text(node) == name:
            parent = node.parent
            if parent is not None and parent.type == "variable_declarator" and parent.child_by_field_name("name") == node:
                found.append(parent)
            elif _binder_site(node) is not None or (
                parent is not None and parent.type in ("assignment_expression", "augmented_assignment_expression")
                and parent.child_by_field_name("left") == node
            ):
                return None
    if len(found) != 1 or not _const_declarator(found[0]) or found[0].parent is None or found[0].parent.parent != body:
        return None
    return found[0].child_by_field_name("value")


def _typed_source(path: str) -> bool:
    """A TypeScript source the compiler checks: ``.ts``, ``.tsx``, ``.mts`` or
    ``.cts``, and not a declaration file, which only describes code."""
    name = Path(path).name
    return name.endswith((".ts", ".tsx", ".mts", ".cts")) and re.search(r"\.d\.[mc]?ts\Z", name) is None


def _member_proven_sync(member: Node) -> bool:
    """Whether one member of an interface or object type declares a function
    that returns no Promise: a required property whose type is a function
    type (through the file's own aliases) with a proven primitive return
    (:func:`_sync_function_annotation`), or a required method signature with
    one (:func:`_proven_primitive`). An optional member, a union with
    ``undefined``, a call or index signature, or no type proves nothing."""
    if any(child.type == "?" for child in member.children) or _has_async_token(member):
        return False
    if member.type == "property_signature":
        annotation = member.child_by_field_name("type")
        members = _annotation_members(annotation)
        return bool(members) and all(m.type == "function_type" for m in members) and _sync_function_annotation(annotation)
    if member.type == "method_signature":
        return _proven_primitive(member.child_by_field_name("return_type"))
    return False


def _name_of(node: Node) -> str | None:
    name = node.child_by_field_name("key" if node.type == "pair" else "name")
    return _text(name).strip("'\"") if name is not None else None


def _jsdoc_promise(node: Node) -> bool:
    current: Node | None = node
    for _ in range(4):
        if current is None:
            return False
        previous = current.prev_sibling
        if previous is not None and previous.type == "comment":
            return _JSDOC_PROMISE.search(_text(previous)) is not None
        current = current.parent
    return False


#: The nodes a function's JSDoc comment can sit in front of instead of the
#: function itself: the declaration, member or export that holds it.
_DOC_HOLDERS = frozenset(
    {
        "variable_declarator", "lexical_declaration", "variable_declaration", "export_statement",
        "pair", "public_field_definition", "assignment_expression", "expression_statement",
        "parenthesized_expression",
    }
)
_JSDOC_RETURN = re.compile(r"@returns?\s*\{([^}]*)\}")


def _jsdoc_return(function: Node) -> str:
    """``promise`` / ``sync`` / ``other`` for the ``@return {T}`` of the doc
    comment in front of ``function`` (or of the declaration or export holding
    it), ``none`` when it has no such tag. Only the function's own comment:
    the climb stops at the first node that is not its holder, so an enclosing
    function's tag is never read for a nested one."""
    node: Node | None = function
    while node is not None:
        previous = node.prev_sibling
        if previous is not None and previous.type == "comment":
            tag = _JSDOC_RETURN.search(_text(previous))
            if tag is None:
                return "none"
            kind = tag.group(1).strip().lstrip("?!").strip()
            if kind.endswith("="):
                return "other"
            if re.match(r"Promise\s*<", kind) and _whole_generic(kind):
                return "promise"
            return "sync" if kind == "boolean" or _nullable_boolean(kind.replace(" ", "")) else "other"
        node = node.parent
        if node is None or node.type not in _DOC_HOLDERS:
            return "none"
    return "none"


def declared_return_kind(function: Node) -> str:
    """:func:`return_kind` of the function's annotation, or of its JSDoc
    ``@return`` where it has none (a JavaScript file's only annotation)."""
    kind = return_kind(function.child_by_field_name("return_type"))
    return _jsdoc_return(function) if kind == "none" else kind


def _member_kind(node: Node) -> str | None:
    """``promise`` / ``sync`` / ``other`` for one declared member, None when it says nothing."""
    if node.type in _CALLABLE_KINDS:
        if _has_async_token(node):
            return "promise"
        kind = return_kind(node.child_by_field_name("return_type"))
        return "other" if kind == "none" else kind
    if node.type in _VALUE_KINDS:
        value = node.child_by_field_name("value")
        if value is not None and value.type in _FUNCTION_VALUES:
            if _has_async_token(value):
                return "promise"
            kind = return_kind(value.child_by_field_name("return_type"))
            return "other" if kind == "none" else kind
        annotation = node.child_by_field_name("type")
        if _sync_function_annotation(annotation):
            # Every member returns a primitive; `sync` only when each says
            # `boolean` (or a nullable one), as a lone function type must.
            members = _annotation_members(annotation)
            kinds = {return_kind(m.child_by_field_name("return_type")) for m in members if m.type == "function_type"}
            return "sync" if kinds == {"sync"} else "other"
        ftype = _whole_function_type(annotation)
        if ftype is not None:
            kind = return_kind(ftype.child_by_field_name("return_type"))
            return "other" if kind == "none" else kind
        return "other"
    return None


def _may_return_promise(node: Node) -> bool:
    """Whether one declared member's annotation allows a Promise: ``async``, or a
    return type that is not a primitive keyword/literal type or a union of them
    (``boolean | Promise<boolean>``, ``MaybePromise<boolean>``, an alias that
    cannot be expanded here). No annotation says nothing."""
    if node.type in _CALLABLE_KINDS:
        if _has_async_token(node):
            return True
        annotation = node.child_by_field_name("return_type")
    elif node.type in _VALUE_KINDS:
        value = node.child_by_field_name("value")
        if value is not None and value.type in _FUNCTION_VALUES:
            if _has_async_token(value):
                return True
            annotation = value.child_by_field_name("return_type")
        else:
            typed = node.child_by_field_name("type")
            if _sync_function_annotation(typed):
                return False
            ftype = _whole_function_type(typed)
            if ftype is None:
                # A function type inside a union, an object, a generic or
                # an alias proves nothing about what it returns.
                return _function_type(typed) is not None
            annotation = ftype.child_by_field_name("return_type")
    else:
        return False
    return annotation is not None and not _primitive_return(annotation)


_LOGICAL = frozenset({"&&", "||", "??"})
#: Expressions whose value is always a primitive, never an object, so never a Promise.
#: Not ``undefined``: it is a name, and a parameter can shadow it.
_PRIMITIVE_NODES = frozenset({"true", "false", "number", "string", "template_string", "null"})


def _certainly_boolean(expr: Node | None) -> bool:
    """A returned expression that cannot be a Promise: a literal (boolean,
    number, string, template, ``null``), any unary or binary
    operation except the logical ones (comparisons, type tests, ``!``,
    ``typeof``, arithmetic all yield primitives), or a ternary or
    ``&&``/``||``/``??`` whose every possible result is one of those."""
    while expr is not None and expr.type == "parenthesized_expression" and expr.named_children:
        expr = expr.named_children[0]
    if expr is None:
        return False
    if expr.type in _PRIMITIVE_NODES:
        return True
    if expr.type == "binary_expression":
        operator = expr.child_by_field_name("operator")
        if operator is None:
            return False
        if _text(operator) in _LOGICAL:
            return _certainly_boolean(expr.child_by_field_name("left")) and _certainly_boolean(
                expr.child_by_field_name("right")
            )
        return True
    if expr.type == "ternary_expression":
        return _certainly_boolean(expr.child_by_field_name("consequence")) and _certainly_boolean(
            expr.child_by_field_name("alternative")
        )
    if expr.type == "unary_expression":
        operator = expr.child_by_field_name("operator")
        return operator is not None and _text(operator) != "delete"
    return False


#: Types a Promise can never be assigned to. Not ``void``: a function typed
#: ``() => void`` may be an async function.
_PRIMITIVE_TYPES = re.compile(
    r"""\A(?:boolean|true|false|undefined|null|string|number|bigint|-?\d[\w.]*|'[^'|]*'|"[^"|]*")\Z"""
)


def _primitive_return(type_node: Node | None) -> bool:
    """An explicit return type that is a primitive keyword or literal type, or a
    union of them (``boolean | undefined``)."""
    if type_node is None:
        return False
    text = _text(type_node).strip().lstrip(":").strip().lstrip("|").strip()
    parts = [part.strip() for part in text.split("|")]
    return bool(text) and all(_PRIMITIVE_TYPES.match(part) for part in parts)


def _returned_expressions(subject: Node) -> list[Node | None]:
    """What a function returns: its expression body, or each ``return``'s
    expression (None for a bare ``return``), nested functions excluded."""
    body = subject.child_by_field_name("body")
    if body is None:
        return []
    if body.type != "statement_block":
        return [body]
    returns: list[Node | None] = []
    stack = list(body.children)
    while stack:
        node = stack.pop()
        if node.type in _FUNCTION_NODES:
            continue
        if node.type == "return_statement":
            returns.append(node.named_children[0] if node.named_children else None)
        stack.extend(node.children)
    return returns


#: A doc tag that declares what a function gives back, or the type it is held as.
_JSDOC_DECLARES = re.compile(r"@(?:returns?|type|satisfies|overload|async|implements)\b|@(?:extends|augments)\b[^\n]*<")


def _does_nothing(function: Node) -> bool:
    """A function whose call runs no code: an empty body (comments, or a lone
    bare ``return``), as a mock's no-op ``isOn: function (k) {}`` has. Any
    statement counts as an answer: a callback called, a Promise settled later,
    a guard that throws. So does a parameter's default or pattern, which runs
    too. ``async``, a generator, a getter or setter, and text the parser could
    not read are something else, and a declared type or a decorator
    (:func:`_declared_or_decorated`) decides by itself."""
    body = function.child_by_field_name("body")
    if body is None or body.type != "statement_block" or function.has_error:
        return False
    held = [c for c in body.named_children if c.type != "comment"]
    if len(held) > 1 or any(
        c.type != "return_statement" or any(v.type != "comment" for v in c.named_children) for c in held
    ):
        return False
    if function.type.startswith("generator") or any(c.type in ("async", "*", "get", "set") for c in function.children):
        return False
    parameters = function.child_by_field_name("parameters")
    for parameter in parameters.named_children if parameters is not None else ():
        pattern = parameter.child_by_field_name("pattern") or parameter
        if parameter.child_by_field_name("value") is not None or pattern.type in (
            "assignment_pattern", "object_pattern", "array_pattern"
        ):
            return False
    return not _declared_or_decorated(function)


def _declared_or_decorated(function: Node) -> bool:
    """Whether ``function``, or anything it is written in up to its statement
    (the member, object, class, call or declaration holding it, and a function
    that returns it), carries a declared type, a cast, a decorator, a class
    header naming one (``implements Client``, ``extends Base<Client>``) or a
    doc tag declaring one: what is declared may name a Promise the body does not
    show."""
    from flag_cleanup import cross_file_keys

    node: Node | None = function
    while node is not None:
        if node.type in ("as_expression", "satisfies_expression", "type_assertion"):
            return True
        if any(node.child_by_field_name(f) is not None for f in ("type", "return_type", "type_arguments")):
            return True
        if any(c.type == "decorator" for c in node.children):
            return True
        if any(
            clause.type == "implements_clause" or clause.child_by_field_name("type_arguments") is not None
            for c in node.children if c.type == "class_heritage" for clause in c.named_children
        ):
            return True
        target = node.child_by_field_name("left") if node.type == "assignment_expression" else None
        if target is not None and any(
            n.type in ("as_expression", "satisfies_expression", "type_assertion") for n in cross_file_keys.walk(target)
        ):
            return True
        before = node.prev_sibling
        while before is not None and before.type in ("comment", "decorator"):
            if before.type == "decorator" or _JSDOC_DECLARES.search(_text(before)):
                return True
            before = before.prev_sibling
        if node.type == "return_statement":
            while node is not None and node.type not in _FUNCTION_NODES:
                node = node.parent
            continue
        parent = node.parent
        if node.type.endswith(("_statement", "_declaration")) and (parent is None or parent.type != "export_statement"):
            return False
        node = parent
    return False


def _returns_only_booleans(
    subject: Node,
    sync_call: Callable[[Node], bool] | None = None,
    boolean_leaf: Callable[[Node], str | None] | None = None,
) -> bool:
    """Every returned expression is certainly a primitive, or, given
    ``sync_call``, a call it proves returns no Promise, or, given
    ``boolean_leaf``, certainly a boolean (:func:`_boolean_result`)."""
    returns = _returned_expressions(subject)
    return bool(returns) and all(
        _certainly_boolean(r)
        or (sync_call is not None and r is not None and sync_call(r))
        or (boolean_leaf is not None and _boolean_result(r, boolean_leaf))
        for r in returns
    )


#: Operators whose result is always a boolean.
_BOOLEAN_OPERATORS = frozenset({"===", "!==", "==", "!=", "<", ">", "<=", ">=", "in", "instanceof"})


def _relay_call(expr: Node | None, name: str) -> Node | None:
    """The call when ``expr`` is an un-awaited member read of ``name``
    (``labs.isSet(flag)``, ``a?.isSet(f)``), through parentheses and casts."""
    while expr is not None and expr.type in _SEE_THROUGH:
        expr = _unwrap_once(expr)
    if expr is None or expr.type != "call_expression":
        return None
    callee = expr.child_by_field_name("function")
    prop = callee.child_by_field_name("property") if callee is not None and callee.type == "member_expression" else None
    return expr if prop is not None and prop.type == "property_identifier" and _text(prop) == name else None


def _relay_calls(node: Node, name: str, tree: Node) -> list[Node] | None:
    """The inner reads of a RELAY, or None when ``node`` is none.

    A relay is a pair, a field or a method named ``name`` whose function is
    not ``async``, carries no annotation or JSDoc return, and whose every
    returned expression is a boolean (:func:`_boolean_result`) built from
    literals, comparisons and un-awaited member reads of ``name`` itself
    (``(flag) => labs.isSet(flag)``, or a body ``const`` holding one, as in
    ``const r = t.isOn(f); return r === undefined ? true : r``), with at
    least one such read. Such a function returns a Promise only when one of
    those reads does: whatever it reaches is another declaration of the same
    name, so a Promise needs a declaration that is not a relay, and that
    one counts on its own (the least fixed point). What the reads reach
    beyond the repository's declarations (a package's type, a receiver's
    declared type) is judged per read (:func:`_relay_unproven`)."""
    if node.type in _VALUE_KINDS:
        if node.child_by_field_name("type") is not None:
            return None
        subject = node.child_by_field_name("value")
        if subject is not None:
            subject = _unwrapped(subject)  # a cast is erased: the function it wraps is the relay
        if subject is None or subject.type not in _FUNCTION_VALUES:
            return None
    elif node.type == "method_definition":
        subject = node
    else:
        return None
    if _has_async_token(subject) or _jsdoc_promise(node) or subject.child_by_field_name("return_type") is not None:
        return None
    if any(c.type in ("get", "set", "*") for c in subject.children):
        return None
    inner: list[Node] = []

    def leaf(expr: Node) -> str | None:
        call = _relay_call(expr, name)
        if call is None and expr.type == "identifier":
            call = _relay_call(_body_const(subject, _text(expr)), name)
        if call is None:
            return None
        inner.append(call)
        return "boolean"

    returns = _returned_expressions(subject)
    if not returns or not all(r is not None and (_certainly_boolean(r) or _boolean_result(r, leaf)) for r in returns):
        return None
    return inner or None


def _boolean_result(expr: Node | None, leaf: Callable[[Node], str | None], depth: int = 0) -> bool:
    """Whether ``expr`` always evaluates to ``true`` or ``false``: a boolean
    literal, a comparison or type test, ``!x``, what ``leaf`` calls
    ``"boolean"``, a ternary whose arms both are, ``a && b`` when both are
    (a falsy ``a`` is the result: ``0``, ``""``), and ``a || b`` / ``a ?? b``
    when ``b`` is and ``a`` is too or is what ``leaf`` calls ``"nullable"``
    (a boolean or nothing). ``typeof``, arithmetic and ``String(x)`` are not
    booleans and are not accepted HERE; :func:`_returns_only_booleans` still
    accepts a return that is wholly a primitive (``_certainly_boolean``), as
    it always has. Parentheses, ``as``, ``satisfies``, ``!`` and ``<T>`` are
    looked through."""
    while expr is not None and expr.type in _SEE_THROUGH:
        expr = _unwrap_once(expr)
    if expr is None or depth > 16:
        return False
    if expr.type in ("true", "false"):
        return True
    if expr.type == "unary_expression":
        operator = expr.child_by_field_name("operator")
        return operator is not None and _text(operator) == "!"
    if leaf(expr) == "boolean":
        return True
    if expr.type == "binary_expression":
        operator = expr.child_by_field_name("operator")
        op = _text(operator) if operator is not None else ""
        if op in _BOOLEAN_OPERATORS:
            return True
        left, right = expr.child_by_field_name("left"), expr.child_by_field_name("right")
        if op == "&&":
            return _boolean_result(left, leaf, depth + 1) and _boolean_result(right, leaf, depth + 1)
        if op in ("||", "??"):
            return _boolean_result(right, leaf, depth + 1) and (
                _boolean_result(left, leaf, depth + 1) or _nullable_leaf(left, leaf)
            )
        return False
    if expr.type == "ternary_expression":
        return _boolean_result(expr.child_by_field_name("consequence"), leaf, depth + 1) and _boolean_result(
            expr.child_by_field_name("alternative"), leaf, depth + 1
        )
    return False


def _nullable_leaf(expr: Node | None, leaf: Callable[[Node], str | None]) -> bool:
    while expr is not None and expr.type in _SEE_THROUGH:
        expr = _unwrap_once(expr)
    return expr is not None and leaf(expr) == "nullable"


# --- built-ins whose result is never a Promise ------------------------------------------

#: Global functions that always return a boolean. Not ``String``/``Number``:
#: a primitive is not a boolean, and the fold writes one.
_PRIMITIVE_CALLS = frozenset({"Boolean"})
#: Static methods of a global that always return a boolean.
_STATIC_PREDICATES = frozenset({("Object", "hasOwn"), ("Array", "isArray")})
#: Constructors of a built-in collection.
_COLLECTIONS = frozenset({"Set", "Map"})
#: Methods of a built-in array, Set or Map that always return a boolean.
_COLLECTION_PREDICATES = frozenset({"includes", "has", "some", "every"})
#: Members of a private collection that use it without handing it out: each
#: returns a primitive (``push`` the new length, ``delete`` a boolean,
#: ``clear`` undefined) and takes no callback that is given the collection.
_COLLECTION_USES = frozenset({"includes", "has", "indexOf", "lastIndexOf", "push", "delete", "clear", "length", "size"})
#: Members that return the collection itself, so use it safely only when the result is discarded.
_COLLECTION_CHAINS = frozenset({"add", "set"})
#: Members whose callback is called with the collection as its third argument.
_COLLECTION_CALLBACKS = frozenset({"some", "every"})
#: Members of a private table whose read yields an object someone may write to.
_TABLE_ESCAPES = frozenset({"__proto__", "constructor", "prototype"})
#: Calls a table may be an argument of without being handed out.
_TABLE_READERS = frozenset({("Object", "hasOwn"), ("Object", "keys"), ("Object", "values"), ("Object", "entries")})
#: Every global the proofs above rely on.
_RELIED_GLOBALS = _PRIMITIVE_CALLS | _COLLECTIONS | {"Object", "Array"}
#: Names whose write in any file may be a relied-on global's: the global object.
_GLOBAL_OBJECTS = frozenset({"globalThis", "window", "self", "global"})
_PROTOTYPE_REACH = re.compile(r"\b(?:prototype|__proto__|getPrototypeOf|constructor)\b")
_PROTOTYPE_WRITERS = frozenset(
    {"Object.assign", "Object.defineProperty", "Object.defineProperties", "Object.setPrototypeOf",
     "Reflect.defineProperty", "Reflect.setPrototypeOf", "Reflect.set"}
)


def _root_identifier(node: Node) -> Node | None:
    """The identifier a plain ``a.b.c`` chain starts from, or None."""
    while node.type in ("member_expression", "subscript_expression") or node.type in _SEE_THROUGH:
        inner = node.child_by_field_name("object") if node.type in ("member_expression", "subscript_expression") else _unwrap_once(node)
        if inner is None:
            return None
        node = inner
    return node if node.type == "identifier" else None


#: Property names whose presence in a written member chain means it may reach
#: a relied-on global, whatever name the chain starts from (`root.Object.x`,
#: `t.Array.isArray`, `({}).constructor.x`).
_RELIED_PROPERTIES = _RELIED_GLOBALS | {"Reflect", "constructor", "__proto__"}
#: Writers that name the key they write as their second argument.
_KEYED_WRITERS = frozenset({"Object.defineProperty", "Reflect.defineProperty", "Reflect.set"})


def _member_chain_patches(target: Node) -> bool:
    """Whether a written member chain (an assignment target, or the object a
    writer is handed) may reach a relied-on global or its prototype: a link
    of the chain is named like a relied-on global, ``Reflect``,
    ``constructor`` or ``__proto__`` (by a property or a string key), the
    chain starts at a relied-on global, it reads a computed key of the global
    object, or it reaches a built-in's prototype
    (:func:`_reaches_builtin_prototype`). Everything else is an object of the
    program's own (``Foo.prototype.x``, ``this.state.x``)."""
    if _reaches_builtin_prototype(target):
        return True
    node = target
    while True:
        while node.type in _SEE_THROUGH:
            inner = _unwrap_once(node)
            if inner is None:
                return False
            node = inner
        if node.type == "member_expression":
            prop = node.child_by_field_name("property")
            if prop is not None and _text(prop) in _RELIED_PROPERTIES:
                return True
        elif node.type == "subscript_expression":
            index = node.child_by_field_name("index")
            name = _string_value(index) if index is not None and index.type == "string" else None
            if name in _RELIED_PROPERTIES:
                return True
            owner = node.child_by_field_name("object")
            root = _root_identifier(owner) if owner is not None else None
            if name is None and root is not None and (_text(root) in _GLOBAL_OBJECTS or _global_alias(root)):
                return True  # `globalThis[name] = …`, `const g = globalThis; g[k] = …`: any global
        elif node.type == "identifier":
            return _text(node) in _RELIED_GLOBALS
        else:
            return False  # `this.x`, `f().x`: an object of the program's own
        owner = node.child_by_field_name("object")
        if owner is None:
            return False
        node = owner


def _mentions_global_object(node: Node | None, this: bool = False) -> bool:
    return node is not None and any(
        (this and n.type == "this") or (n.type == "identifier" and _text(n) in _GLOBAL_OBJECTS) for n in ts_syntax._walk(node)
    )


def _global_alias(name: Node) -> bool:
    """Whether ``name`` may hold the global object: a binding of it in the
    file is a declarator or an assignment whose value mentions ``globalThis``,
    ``window``, ``self`` or ``global``, or a parameter of a function called on
    the spot with one of those or ``this`` in its place
    (``(function (root) { … })(this)``)."""
    from flag_cleanup import ts_scope

    program = name
    while program.parent is not None:
        program = program.parent
    for binder in ts_scope.bindings(program, _text(name)):
        holder = binder.parent
        if holder is None:
            continue
        if holder.type == "variable_declarator" and _mentions_global_object(holder.child_by_field_name("value")):
            return True
        if holder.type in _ASSIGNMENTS and _mentions_global_object(holder.child_by_field_name("right")):
            return True
        function = holder
        while function is not None and function.type not in _FUNCTION_NODES:
            function = function.parent if function.type in ("formal_parameters", "required_parameter", "optional_parameter", "assignment_pattern") else None
        if function is None:
            continue
        params = _params(function)
        index = next((i for i, p in enumerate(params) if p.start_byte <= binder.start_byte < p.end_byte), None)
        call = function.parent
        while call is not None and call.type == "parenthesized_expression":
            call = call.parent
        if index is None or call is None or call.type != "call_expression":
            continue
        args = call.child_by_field_name("arguments")
        items = [c for c in args.named_children if c.type != "comment"] if args is not None else []
        if index < len(items) and _mentions_global_object(items[index], this=True):
            return True
    return False


def _pattern_writes_member(pattern: Node) -> bool:
    """Whether a destructuring ASSIGNMENT pattern writes a member
    (``({ hasOwn: Object.hasOwn } = …)``, ``[Array.isArray] = […]``)."""
    return any(n.type in ("member_expression", "subscript_expression") for n in ts_syntax._walk(pattern))


def _patches_builtins(node: Node) -> bool:
    """Whether ``node`` may replace a global the built-in proofs rely on, one
    of its statics or its prototype. Written as what a write must NOT look
    like to be let through:

    - an assignment (``=``, ``||=``, …) or ``for (… in/of …)`` target that is
      a relied-on name, a member chain :func:`_member_chain_patches` cannot
      clear, or a destructuring pattern holding any member target;
    - ``Object.defineProperty``/``Reflect.defineProperty``/``Reflect.set``
      whose key is not a plain string literal, or names a relied-on global;
    - ``Object.defineProperties`` on anything;
    - any of those and ``Object.assign``/``setPrototypeOf`` handed a chain
      :func:`_member_chain_patches` cannot clear, or the global object;
    - a ``with`` statement."""
    if node.type == "with_statement":
        return True
    if node.type in _ASSIGNMENTS or node.type == "for_in_statement":
        left = node.child_by_field_name("left")
        while left is not None and left.type in _SEE_THROUGH:
            left = _unwrap_once(left)
        if left is None:
            return False
        if left.type == "identifier":
            return _text(left) in _RELIED_GLOBALS
        if left.type in ("object_pattern", "array_pattern"):
            return _pattern_writes_member(left)
        if left.type in ("member_expression", "subscript_expression"):
            return _member_chain_patches(left)
        return False
    if node.type == "call_expression" and _callee_text(node) in _PROTOTYPE_WRITERS:
        callee = _callee_text(node)
        if callee == "Object.defineProperties":
            return True
        args = node.child_by_field_name("arguments")
        items = [c for c in args.named_children if c.type != "comment"] if args is not None else []
        if not items:
            return False
        first = items[0]
        if callee in _KEYED_WRITERS:
            key = items[1] if len(items) > 1 else None
            if key is None or key.type != "string" or _string_value(key) in _RELIED_PROPERTIES:
                return True
        elif first.type == "identifier" and _text(first) in _GLOBAL_RECEIVERS:
            return True  # `Object.assign(window, …)` writes keys this does not read
        return _member_chain_patches(first)
    return False


def _reaches_builtin_prototype(owner: Node) -> bool:
    """Whether a written-to object may be a built-in's prototype: its text
    names a prototype and it is not a plain chain from a name of the
    program's own (``Foo.prototype`` is a class of the repository's)."""
    text = _text(owner)
    if not _PROTOTYPE_REACH.search(text):
        return False
    root = _root_identifier(owner)
    if root is None or _text(root) in _RELIED_GLOBALS:
        return True
    return bool(re.search(r"\b(?:__proto__|getPrototypeOf|constructor)\b", text))


def _declares_global_builtin(tree: Node) -> bool:
    """Whether a file with no ``import`` or ``export`` (so possibly a classic
    script, whose top-level declarations are globals every script shares)
    declares a relied-on global at its top level (``function Boolean() {}``)."""
    if any(child.type in ("import_statement", "export_statement") for child in tree.children):
        return False
    for child in tree.named_children:
        names: list[Node | None] = []
        if child.type in ("function_declaration", "class_declaration", "generator_function_declaration"):
            names.append(child.child_by_field_name("name"))
        elif child.type in ("variable_declaration", "lexical_declaration"):
            names += [d.child_by_field_name("name") for d in child.named_children if d.type == "variable_declarator"]
        if any(n is not None and _text(n) in _RELIED_GLOBALS for n in names):
            return True
    return False


def _tree_patches(tree: Node) -> bool:
    """Whether a parsed file or block may patch a built-in: its parse has an
    error (what it says cannot be read), it holds a NUL (a UTF-16 file the
    UTF-8 parse misread), or a node of it does (:func:`_patches_builtins`)."""
    return tree.has_error or b"\0" in tree.text or any(  # root-text-ok: a membership test
        _patches_builtins(node)
        for node in ts_syntax._walk(tree)
        if node.type in _ASSIGNMENTS or node.type in ("call_expression", "with_statement", "for_in_statement")
    )


#: Files whose ``<script>`` blocks run as code no parse of the checkout's
#: TypeScript and JavaScript sees; an HTML page's inline script is a classic one.
_EMBEDDING_SUFFIXES = (".vue", ".svelte", ".astro", ".html", ".htm")
_SCRIPT_BLOCK = re.compile(r"<script\b((?:[^>\"']|\"[^\"]*\"|'[^']*')*)>(.*?)</script\s*>", re.IGNORECASE | re.DOTALL)
_SCRIPT_LANG = re.compile(r"""\blang\s*=\s*["']?(ts|typescript|tsx)\b""", re.IGNORECASE)


def _embedded_scripts_patch(repo: _Repo) -> bool:
    """Whether a ``<script>`` block of a single-file component or HTML page
    patches a built-in (:func:`_patches_builtins`) or, in an HTML page,
    declares one at its top level. A block is parsed with the grammar its
    ``lang`` names (TypeScript, TSX, else JavaScript), and one whose parse
    has an error answers yes, as does an unreadable such file: a block this
    cannot read is not proven clean. :func:`_text_patches` reads every file
    besides."""
    root = getattr(repo, "root", None)
    if root is None or not Path(root).is_dir():
        return False
    for path in _walk_files(Path(root)):
        file = path.name
        if not file.lower().endswith(_EMBEDDING_SUFFIXES):
            continue
        text = _checked_text(path)
        if text is True:
            return True
        if not isinstance(text, str) or "<script" not in text.lower():
            continue
        page = file.lower().endswith((".html", ".htm"))
        for attributes, block in _SCRIPT_BLOCK.findall(text):
            lang = _SCRIPT_LANG.search(attributes)
            grammar = "js" if lang is None else ("tsx" if lang.group(1).lower() == "tsx" else "ts")
            tree = ts_syntax._parse(block, grammar)
            if _tree_patches(tree) or (page and _declares_global_builtin(tree)):
                return True
    return False


_RELIED = r"(?:Array|Object|Set|Map|Boolean)"
#: Relied-on globals whose statics or prototype the proofs read: an alias of
#: `Boolean` can only be called, never patch the global, so it is left out.
_RELIED_WITH_MEMBERS = r"(?:Array|Object|Set|Map)"
_CHAIN_NAMES = r"(?:Array|Object|Set|Map|Boolean|Reflect|constructor)"
_GLOBAL_OBJECT = r"(?:globalThis|window|self|global)"
_CHAIN = r"""(?:\s*\??\.\s*[\w$]+|\s*\[[^\]\n]*\])*"""
_ASSIGN = r"\s*(?:(?<![=!<>])=(?![=>])|\?\?=|\|\|=|&&=)"
_NAMED_LITERAL = r"""\s*\[\s*['"`](?!""" + _RELIED + r"""['"`])[\w$]+['"`]\s*\]"""
_PLAIN_KEY = r"""['"](?!""" + _CHAIN_NAMES + r"""['"])[\w$-]+['"]\s*[,)]"""
#: A conservative TEXT reading of a write that may replace a built-in the
#: proofs rely on, in any file: it over-refuses (a comment, a string, an
#: unrelated ``x.Map = …``), never under-refuses a spelled-out patch.
_TEXT_PATCH = re.compile(
    "|".join(
        [
            # a chain through a relied-on name, in any position, assigned:
            # `Object.hasOwn = …`, `root.Object.hasOwn = …`, `t.Array.isArray=…`, `Boolean = …`,
            # `({}).constructor.hasOwn = …`
            r"\b" + _CHAIN_NAMES + r"\b" + _CHAIN + _ASSIGN,
            r"""\[\s*['"`]""" + _CHAIN_NAMES + r"""['"`]\s*\]""" + _CHAIN + _ASSIGN,
            # `window.Array.isArray = …`, `globalThis[name] = …` (not `window["matchMedia"] = …`)
            r"\b" + _GLOBAL_OBJECT + r"(?:\s*\??\.\s*" + _RELIED + r"\b|(?=\s*(?!" + _NAMED_LITERAL + r")\[))" + _CHAIN + _ASSIGN,
            # a destructuring assignment with a member target
            r"\(\s*\{[^{}]*:\s*[\w$]+(?:\s*\??\.\s*[\w$]+|\s*\[[^\]\n]*\])+\s*(?:=[^,{}]*)?(?:,[^{}]*)?\}\s*=(?![=>])",
            r"(?:^|[;{}(,]|=>)\s*\[[^\[\]\n]*[\w$\])]\s*\??\.\s*[\w$]+[^\[\]\n]*\]\s*=(?![=>])",
            # any mention of a built-in's prototype but a borrowed method call (`Array.prototype.slice.call(…)`)
            r"\b" + _RELIED + r"\s*\.\s*prototype\b(?!\s*\.\s*[\w$]+\s*\.\s*(?:call|apply|bind)\s*\()",
            # a prototype reached without its name
            r"__proto__|\bgetPrototypeOf\b|\bsetPrototypeOf\b|\.\s*constructor\s*\.\s*prototype\b|__define(?:Getter|Setter)__",
            # `Object.defineProperties` on anything
            r"\bObject\s*\.\s*defineProperties\s*\(",
            # a writer whose first argument names a relied-on global, a prototype or the global object
            r"\b(?:Object\s*\.\s*(?:assign|defineProperty|setPrototypeOf)|Reflect\s*\.\s*(?:defineProperty|set|setPrototypeOf))\s*\(\s*"
            r"[^,)]*\b(?:" + _CHAIN_NAMES + r"|prototype|__proto__)\b",
            r"\b(?:Object\s*\.\s*(?:assign|setPrototypeOf)|Reflect\s*\.\s*setPrototypeOf)\s*\(\s*(?:" + _GLOBAL_OBJECT + r"|this)\b",
            # a keyed writer whose key is not a plain string literal of another name, on anything
            r"\b(?:Object\s*\.\s*defineProperty|Reflect\s*\.\s*(?:defineProperty|set))\s*\(\s*[^,]*,(?!\s*" + _PLAIN_KEY + r")",
            # a test double or stub of one
            r"\b(?:spyOn|stubGlobal|replaceProperty)\s*\(\s*(?:" + _RELIED + r"\b|['\"`]" + _RELIED + r"['\"`]|" + _GLOBAL_OBJECT
            + r"\s*,\s*['\"`]" + _RELIED + r"['\"`])",
            # an alias of one (`const O = Object`), or one handed to a function
            r"(?<![=!<>])=(?!=)\s*" + _RELIED_WITH_MEMBERS + r"\s*(?:[;,)\]}\r]|$)",
            r"[(,]\s*" + _RELIED_WITH_MEMBERS + r"\s*[),]",
            # `with (Object) hasOwn = …`
            r"\bwith\s*\(\s*[\w$.]*\b(?:" + _RELIED + r"|" + _GLOBAL_OBJECT + r"|this)\b",
        ]
    ),
    re.MULTILINE,
)
#: Extensions whose files are code: a NUL there is not a binary file but a
#: text the scans cannot read (UTF-16), so it counts as a patch.
_CODE_SUFFIXES = tuple(_EXTENSIONS) + _EMBEDDING_SUFFIXES


def _checked_text(path: Path) -> str | None | bool:
    """The text of ``path`` for the patch scans: ``True`` when the file cannot
    be read or is a code file holding a NUL (a patch, unproven), ``None``
    when it is to be skipped (not a regular file; a binary one, judged from
    its first 8 KiB before the rest is read), else the text. A UTF-16 file
    with no byte-order mark is decoded as such."""
    import stat

    try:
        info = os.stat(path)  # follows a symlink; a dangling one raises
    except OSError:
        return True
    if not stat.S_ISREG(info.st_mode):
        return None  # a FIFO, socket or device is never opened
    try:
        with open(path, "rb") as handle:
            head = handle.read(8192)
            if b"\0" in head:
                even, odd = head[0::2], head[1::2]
                utf16 = None
                if odd and odd.count(0) > 0.9 * len(odd) and even.count(0) < 0.1 * len(even):
                    utf16 = "utf-16-le"
                elif even and even.count(0) > 0.9 * len(even) and odd.count(0) < 0.1 * len(odd):
                    utf16 = "utf-16-be"
                if utf16 is None:
                    return True if path.name.lower().endswith(_CODE_SUFFIXES) else None
                return (head + handle.read()).decode(utf16, "replace")
            return (head + handle.read()).decode("utf-8", "replace")
    except OSError:
        return True


def _walk_files(root: Path):
    for current, directories, names in os.walk(root):
        directories[:] = [d for d in directories if d not in {"node_modules", ".git"}]
        for name in names:
            yield Path(current) / name


def _text_patches(repo: _Repo) -> bool:
    """Whether any file of the checkout, whatever its extension (templates,
    component files, docs, scripts), outside ``node_modules`` and ``.git``,
    matches :data:`_TEXT_PATCH`, or cannot be read (:func:`_checked_text`).
    The backstop under the parsed scans: a patch in a file kind they do not
    read still withholds the proofs."""
    root = getattr(repo, "root", None)
    if root is None:
        return False
    root = Path(root)
    for file in [root] if root.is_file() else _walk_files(root):
        text = _checked_text(file)
        if text is True:
            return True
        if isinstance(text, str) and (
            _TEXT_PATCH.search(text)
            or (file.name.lower().endswith(_CODE_SUFFIXES) and "\0" in text)
            or _text_alias_write(text)
        ):
            return True
    return False


_GLOBAL_WORD = re.compile(r"\b(?:globalThis|window|self|global|this)\b")
_ALIAS_BINDING = re.compile(
    r"(?<![\w$.])(?:(?:const|let|var)\s+)?([\w$]+)\s*(?<![=!<>])=(?![=>])[^;\n]*\b(?:globalThis|window|self|global)\b"
)
_CALLED_ON_GLOBAL = re.compile(r"[})]\s*\)?\s*\(\s*(?:this|globalThis|window|self|global)\s*[,)]")


def _text_alias_write(text: str) -> bool:
    """A computed write (``x[<not a quoted name>] = …``) through a name the
    file binds to something mentioning the global object, or any computed
    write in a file with a function called on the global object (an IIFE
    handed ``this``). Narrower than "any computed write in a file that names
    ``window``", which is every React component with a lookup table."""
    if not _GLOBAL_WORD.search(text):
        return False
    computed = r"\s*\[(?!\s*['\"`][\w$-]+['\"`]\s*\])[^\]\n]*\]" + _CHAIN + _ASSIGN
    if _CALLED_ON_GLOBAL.search(text) and re.search(r"[\w$)\]]" + computed, text):
        return True
    names = {m.group(1) for m in _ALIAS_BINDING.finditer(text)} - {"const", "let", "var"}
    return any(re.search(r"(?<![\w$.])" + re.escape(n) + computed, text) for n in names)


def _builtins_patched(repo: _Repo) -> bool:
    """Whether any parsed file of the checkout, test files included, patches
    a built-in the proofs rely on (:func:`_patches_builtins`), declares one at
    the top of a file that may be a classic script
    (:func:`_declares_global_builtin`), or could not be read. Computed once
    per run."""
    cached = getattr(repo, "_patched", None)
    if cached is not None:
        return cached
    patched = (
        any(tree is None or _declares_global_builtin(tree) or _tree_patches(tree) for tree in repo.trees.values())
        or _embedded_scripts_patch(repo)
        or _text_patches(repo)
    )
    repo._patched = patched  # type: ignore[attr-defined]
    return patched


def _global(repo: _Repo, tree: Node, name: str) -> bool:
    """Whether ``name`` in this file is the built-in global: nothing in the
    file binds it (an import, a declaration, a parameter, an assignment) and
    nothing in the checkout patches it."""
    return name in _RELIED_GLOBALS and not _bound_anywhere(tree, name) and not _builtins_patched(repo)


def _private_const(repo: _Repo, path: str, tree: Node, name: Node) -> Node | None:
    """The value of the module-private ``const`` that ``name`` means, or None.

    The one binding of the name in the file is a top-level ``const``
    declarator (not exported), the file is a module (not a classic script,
    whose top-level names other scripts share), nothing in it reaches a
    binding by a computed name (``eval``, ``with``, ...) and nothing in the
    checkout uses rewire."""
    from flag_cleanup import ts_scope

    if name.type != "identifier":
        return None
    binders = ts_scope.bindings(tree, _text(name))
    if len(binders) != 1:
        return None
    declarator = binders[0].parent
    if declarator is None or declarator.type != "variable_declarator" or declarator.child_by_field_name("name") != binders[0]:
        return None
    lexical = declarator.parent
    if not _const_declarator(declarator) or lexical is None or lexical.parent is None or lexical.parent.type != "program":
        return None
    if _classic_script(repo, path, lexical) is not None or _file_reflects(tree) is not None or _module_scope_reflection(repo):
        return None
    value = declarator.child_by_field_name("value")
    while value is not None and value.type in _SEE_THROUGH:
        value = _unwrap_once(value)
    return value


def _references(tree: Node, name: str, binder: Node) -> list[Node] | None:
    """Every reference to ``name`` in the file other than its binding, or None
    when one is a form no use check reads (a shorthand ``{ name }``)."""
    found = []
    for node in ts_syntax._walk(tree):
        if node.type == "shorthand_property_identifier" and _text(node) == name:
            return None
        if node.type == "identifier" and _text(node) == name and node != binder:
            found.append(node)
    return found


def _member_of(ref: Node) -> tuple[Node, str] | None:
    """``(member, key)`` when ``ref`` is the object of a ``ref.key`` or
    ``ref["key"]`` (``?.`` too); key is None for a computed index."""
    parent = ref.parent
    if parent is None or parent.child_by_field_name("object") != ref:
        return None
    if parent.type == "member_expression":
        prop = parent.child_by_field_name("property")
        return (parent, _text(prop)) if prop is not None else None
    if parent.type == "subscript_expression":
        return parent, _string_value(parent.child_by_field_name("index")) or ""
    return None


def _arrow_without_collection(callback: Node | None) -> bool:
    """A callback that cannot be handed the collection: an arrow (no
    ``arguments`` of its own) of at most two plain parameters."""
    if callback is None or callback.type != "arrow_function":
        return False
    return len(_params(callback)) <= 2 and not any(p.type == "rest_pattern" for p in _params(callback))


def _collection_use(ref: Node) -> bool:
    """A use of a private collection that cannot hand it out or replace a method."""
    member = _member_of(ref)
    if member is None or member[0].type != "member_expression":
        return False
    node, key = member
    if _member_written(node):
        return False
    if key in ("length", "size"):
        return True
    call = node.parent
    if call is None or call.type != "call_expression" or call.child_by_field_name("function") != node:
        return False
    if key in _COLLECTION_CHAINS:
        return call.parent is not None and call.parent.type == "expression_statement"
    if key in _COLLECTION_CALLBACKS:
        args = call.child_by_field_name("arguments")
        items = [c for c in args.named_children if c.type != "comment"] if args is not None else []
        return len(items) == 1 and _arrow_without_collection(items[0])
    return key in _COLLECTION_USES


def _table_use(repo: _Repo, tree: Node, ref: Node) -> bool:
    """A use of a private table that reads a value and hands out nothing:
    ``t.k``, ``t[k]`` read as a value (not written, called, or read further
    as an object), ``k in t``, or an argument of ``Object.keys`` and friends."""
    parent = ref.parent
    if parent is not None and parent.type == "binary_expression" and parent.child_by_field_name("right") == ref:
        return _text(parent.child_by_field_name("operator")) == "in"
    if parent is not None and parent.type == "arguments":
        call = parent.parent
        callee = call.child_by_field_name("function") if call is not None else None
        if callee is None or callee.type != "member_expression":
            return False
        owner, prop = callee.child_by_field_name("object"), callee.child_by_field_name("property")
        return (
            owner is not None and prop is not None and owner.type == "identifier"
            and (_text(owner), _text(prop)) in _TABLE_READERS and _global(repo, tree, _text(owner))
        )
    member = _member_of(ref)
    if member is None:
        return False
    node, key = member
    if key in _TABLE_ESCAPES or _member_written(node):
        return False
    outer = node.parent
    while outer is not None and outer.type in _SEE_THROUGH:
        node, outer = outer, outer.parent
    if outer is None:
        return True
    if outer.type == "call_expression" and outer.child_by_field_name("function") == node:
        return False
    return not (outer.type in ("member_expression", "subscript_expression") and outer.child_by_field_name("object") == node)


def _uses_only(repo: _Repo, tree: Node, name: Node, use: Callable[[Node], bool]) -> bool:
    from flag_cleanup import ts_scope

    binders = ts_scope.bindings(tree, _text(name))
    refs = _references(tree, _text(name), binders[0]) if len(binders) == 1 else None
    return refs is not None and all(use(ref) for ref in refs)


def _private_collection(repo: _Repo, path: str, tree: Node, name: Node) -> bool:
    """``name`` is a module-private ``const`` initialised by an array literal or
    a ``new Set``/``new Map`` of the globals, and every use of it in the file
    neither hands it out nor replaces a member (:func:`_collection_use`)."""
    value = _private_const(repo, path, tree, name)
    if value is None:
        return False
    if value.type == "new_expression":
        constructor = value.child_by_field_name("constructor")
        if constructor is None or constructor.type != "identifier" or _text(constructor) not in _COLLECTIONS:
            return False
        if not _global(repo, tree, _text(constructor)):
            return False
    elif value.type != "array" or _builtins_patched(repo):
        return False
    return _uses_only(repo, tree, name, _collection_use)


def _private_table(repo: _Repo, path: str, tree: Node, name: Node) -> bool:
    """``name`` is a module-private ``const`` initialised by an object literal
    of plain keys (not ``__proto__``) valued with ``true``/``false``, and every use of it only reads a value
    (:func:`_table_use`). A missing key reads ``Object.prototype``, which
    nothing in the checkout patches (:func:`_builtins_patched`)."""
    value = _private_const(repo, path, tree, name)
    if value is None or _builtins_patched(repo):
        return False
    entries = [c for c in value.named_children if c.type != "comment"]
    if value.type == "object":
        for entry in entries:
            if entry.type != "pair":
                return False
            key = entry.child_by_field_name("key")
            if key is None or key.type not in ("property_identifier", "string", "number"):
                return False
            if (_string_value(key) if key.type == "string" else _text(key)) == "__proto__":
                return False
            if entry.child_by_field_name("value") is None or entry.child_by_field_name("value").type not in ("true", "false"):
                return False
    else:
        return False  # an array's `length`, `map`, … are read by key too
    return _uses_only(repo, tree, name, lambda ref: _table_use(repo, tree, ref))


def _builtin_result(repo: _Repo, path: str, tree: Node, expr: Node) -> str | None:
    """``"boolean"`` when ``expr`` is a built-in's result that is always a
    boolean: ``Boolean(x)``, ``Object.hasOwn(..)``, ``Array.isArray(..)``,
    ``c.includes/has/some/every(..)`` on a private built-in collection
    (:func:`_private_collection`); ``"nullable"`` for ``t[k]``/``t.k`` of a
    private table of boolean literals (:func:`_private_table`), which is a
    boolean or ``undefined``; else None. Each global must be the built-in one
    (:func:`_global`).

    A key that names an inherited member (``t["constructor"]``) reads that
    member, which is neither: not modelled.

    Not modelled: a built-in replaced by a dependency or by a write this
    scan cannot name (a computed key, an alias of a prototype), which
    TypeScript's own checking does not model either."""
    if _always_boolean(repo, path, tree, expr):
        return "boolean"
    if _table_read(repo, path, tree, expr):
        return "nullable"
    return None  # a React context's type argument is no evidence: no provider's `value` is checked against it here


def _always_boolean(repo: _Repo, path: str, tree: Node, expr: Node) -> bool:
    if expr.type != "call_expression" or any(c.type == "?." for c in expr.children):
        return False
    callee = expr.child_by_field_name("function")
    if callee is None:
        return False
    if callee.type == "identifier":
        return _text(callee) in _PRIMITIVE_CALLS and _global(repo, tree, _text(callee))
    if callee.type != "member_expression":
        return False
    owner, prop = callee.child_by_field_name("object"), callee.child_by_field_name("property")
    if owner is None or prop is None or owner.type != "identifier":
        return False
    if (_text(owner), _text(prop)) in _STATIC_PREDICATES:
        return _global(repo, tree, _text(owner))
    return _text(prop) in _COLLECTION_PREDICATES and _private_collection(repo, path, tree, owner)


#: ``Object.getOwnPropertyNames(Object.prototype)``: what a table read by a
#: key of these names returns instead of an entry (a function, an object).
_OBJECT_PROTOTYPE_MEMBERS = frozenset(
    {"constructor", "__defineGetter__", "__defineSetter__", "hasOwnProperty", "__lookupGetter__",
     "__lookupSetter__", "isPrototypeOf", "propertyIsEnumerable", "toString", "valueOf", "__proto__",
     "toLocaleString"}
)


def _table_read(repo: _Repo, path: str, tree: Node, expr: Node) -> bool:
    """``t.k``/``t["k"]`` with ``k`` an own key of a private table, or
    ``t[name]`` with ``name`` a plain identifier, when the flag being removed
    is not named like an ``Object.prototype`` member (which the read would
    return instead of an entry). A computed key (``t[a + b]``) is not read."""
    if expr.type not in ("member_expression", "subscript_expression"):
        return False
    owner = expr.child_by_field_name("object")
    if owner is None or owner.type != "identifier" or not _private_table(repo, path, tree, owner):
        return False
    if expr.type == "member_expression":
        key = expr.child_by_field_name("property")
        literal = _text(key) if key is not None else None
    else:
        index = expr.child_by_field_name("index")
        literal = _string_value(index) if index is not None and index.type == "string" else None
        if literal is None:
            flag_key = getattr(repo, "flag_key", None)
            return (
                index is not None and index.type == "identifier"
                and flag_key is not None and flag_key not in _OBJECT_PROTOTYPE_MEMBERS
            )
    return literal is not None and literal in _table_keys(owner, tree)


def _table_keys(owner: Node, tree: Node) -> set[str]:
    """The own keys of the object literal ``owner``'s one binding holds."""
    from flag_cleanup import ts_scope

    binders = ts_scope.bindings(tree, _text(owner))
    declarator = binders[0].parent if len(binders) == 1 else None
    value = declarator.child_by_field_name("value") if declarator is not None else None
    while value is not None and value.type in _SEE_THROUGH:
        value = _unwrap_once(value)
    keys = set()
    for entry in value.named_children if value is not None and value.type == "object" else ():
        key = entry.child_by_field_name("key") if entry.type == "pair" else None
        if key is not None:
            keys.add(_string_value(key) if key.type == "string" else _text(key))
    return keys


#: Exports of published packages whose result IS the flag's value, never a
#: Promise, keyed by package, each with the index of the argument the export
#: may hand back (None: it hands back none of them). Read off the type
#: declarations of every release of the package published up to the audit
#: (2026-11), and the runtime source of the latest: GrowthBook's React SDK
#: declares ``useFeatureIsOn(...): boolean`` and ``useFeatureValue<T extends
#: JSONValue>(id, fallback: T): WidenPrimitives<T>``, which is the flag's JSON
#: value or ``fallback``. TypeScript can only infer a JSON type for that
#: ``fallback``, so the argument matters only in JavaScript, where nothing
#: checks it (:func:`_audited_sync_call`).
#:
#: Named one by one, never matched by a ``use`` prefix: a hook is a plain
#: function and may return anything. Not a Promise is not enough: GrowthBook's
#: ``useFeature`` returns a result object, always truthy, so a wrapper of it
#: does not return the flag's value and is left out, as are the package's
#: other exports (``useGrowthBook``, ``useGrowthBookSSR``, ...) and SDKs whose
#: value hook returns its default unchecked in TypeScript too
#: (``useFeatureFlag<T>(key, defaultValue: T): T``).
SYNC_PACKAGE_EXPORTS: dict[str, dict[str, int | None]] = {
    "@growthbook/growthbook-react": {"useFeatureIsOn": None, "useFeatureValue": 1},
    # Featureflip's React SDK, every release (1.0.0 to 2.19.2):
    # `useFeatureFlag<T>(key: string, defaultValue: T): T`, read through
    # `useSyncExternalStore`, so the flag's value or `defaultValue`.
    "@featureflip/react": {"useFeatureFlag": 1},
}
#: Entries whose handed-back argument no type bounds: `useFeatureFlag<T>(key,
#: defaultValue: T): T` takes a Promise as gladly as `false`, so the argument
#: must be shown primitive in TypeScript too (:func:`_primitive_fallback`).
#: GrowthBook's `useFeatureValue<T extends JSONValue>` is bounded there.
_UNBOUNDED_FALLBACKS = frozenset({("@featureflip/react", "useFeatureFlag")})


def _audited_sync_call(expr: Node, tree: Node, path: str, repo_dir: str) -> bool:
    """Whether ``expr`` is a call of an export of :data:`SYNC_PACKAGE_EXPORTS`.

    The callee is a plain name bound once in the file, by a value import of
    that export from its package (aliased or not), and no compiler config can
    read the package's name as a file of the checkout
    (:func:`cross_file_ts.names_package`). In a JavaScript file an argument
    the export may hand back must be a primitive literal."""
    from flag_cleanup import cross_file_ts, inert_calls, ts_scope

    while expr.type in _SEE_THROUGH:
        inner = _unwrap_once(expr)  # `useFeatureFlag(k, d) as FlagValue<K>` is the call's value
        if inner is None:
            return False
        expr = inner
    if expr.type != "call_expression" or any(c.type == "?." for c in expr.children):
        return False
    callee = expr.child_by_field_name("function")
    if callee is None or callee.type != "identifier":
        return False
    binders = ts_scope.bindings(tree, _text(callee))
    if len(binders) != 1:
        return False
    imported = inert_calls._imported(binders[0])
    if imported is None:
        return False
    specifier, name = imported
    exports = SYNC_PACKAGE_EXPORTS.get(specifier)
    if exports is None or name not in exports:
        return False
    handed_back = exports[name]
    if handed_back is not None:
        args = expr.child_by_field_name("arguments")
        items = [c for c in args.named_children if c.type != "comment"] if args is not None else []
        if len(items) <= handed_back:
            return False
        if _EXTENSIONS.get(Path(path).suffix) == "js":
            if items[handed_back].type not in _PRIMITIVE_NODES - {"template_string"}:
                return False
        elif (specifier, name) in _UNBOUNDED_FALLBACKS and not _primitive_fallback(items[handed_back], tree, path, repo_dir):
            return False
    return cross_file_ts.names_package(path, specifier, repo_dir)


def _primitive_fallback(arg: Node, tree: Node, path: str, repo_dir: str, depth: int = 0) -> bool:
    """Whether a handed-back argument is certainly a primitive: a literal, a
    name bound once in the file by a ``const`` holding one, or a read into an
    ``as const`` registry (:func:`_registry_object`) whose every value the
    read can reach is a literal (``FLAGS[key].default`` over
    ``{ look: { default: false } } as const``)."""
    from flag_cleanup import ts_scope

    while arg.type in _SEE_THROUGH:
        inner = _unwrap_once(arg)
        if inner is None:
            return False
        arg = inner
    if arg.type in _PRIMITIVE_NODES - {"template_string"}:
        return True
    if depth > 4:
        return False
    if arg.type == "identifier":
        binders = ts_scope.bindings(tree, _text(arg))
        declarator = binders[0].parent if len(binders) == 1 else None
        if declarator is None or declarator.type != "variable_declarator" or not _const_declarator(declarator):
            return False
        value = declarator.child_by_field_name("value")
        return value is not None and _primitive_fallback(value, tree, path, repo_dir, depth + 1)
    keys: list[str | None] = []
    node = arg
    while node.type in ("member_expression", "subscript_expression") or node.type in _SEE_THROUGH:
        if node.type in _SEE_THROUGH:
            inner = _unwrap_once(node)
            if inner is None:
                return False
            node = inner
            continue
        if node.type == "member_expression":
            prop = node.child_by_field_name("property")
            keys.append(_text(prop) if prop is not None else None)
        else:
            index = node.child_by_field_name("index")
            keys.append(_string_value(index) if index is not None and index.type == "string" else None)
        node = node.child_by_field_name("object")
    if not keys or node.type != "identifier":
        return False
    found = _registry_object(tree, path, node)
    if found is None or _registry_escapes(repo_dir, *found):
        return False
    values: list[Node | None] = [found[0]]
    for key in reversed(keys):
        reached = []
        for value in values:
            while value is not None and value.type in _SEE_THROUGH:
                value = _unwrap_once(value)
            if value is None or value.type != "object":
                return False
            for entry in value.named_children:
                if entry.type == "comment":
                    continue
                name = entry.child_by_field_name("key") if entry.type == "pair" else None
                if name is None or name.type not in ("property_identifier", "string", "number"):
                    return False
                spelled = _string_value(name) if name.type == "string" else _text(name)
                if key is None or spelled == key:
                    reached.append(entry.child_by_field_name("value"))
        if not reached:
            return False  # a key the registry does not hold reads `undefined`, or an inherited member
        values = reached
    return all(v is not None and v.type in _PRIMITIVE_NODES - {"template_string"} for v in values)


def _reached(registry: Node, depth: int) -> list[Node] | None:
    """The values ``depth`` keys into ``registry``, every key taken; None when
    a level is not an object literal of plain pairs."""
    values = [registry]
    for _ in range(depth):
        reached = []
        for value in values:
            while value is not None and value.type in _SEE_THROUGH:
                value = _unwrap_once(value)
            if value is None or value.type != "object":
                return None
            for entry in value.named_children:
                if entry.type == "comment":
                    continue
                if entry.type != "pair" or entry.child_by_field_name("value") is None:
                    return None
                reached.append(entry.child_by_field_name("value"))
        values = reached
    return values


_REGISTRY_ESCAPES: dict[tuple[str, str, str], bool] = {}


def _registry_escapes(repo_dir: str, registry: Node, name: str, declared_in: str) -> bool:
    """Whether the registry may be written to without a cast: in the file that
    declares it and every TypeScript or JavaScript file that names it in an
    import or export or reads it as a member (``ns.FLAGS``), an occurrence of
    the name (or its import alias) heading a member chain is
    an assignment target (``FLAGS.look.default = …``, ``++``, a destructuring
    target), or ends at an object of the registry rather than a literal
    (``Object.assign(FLAGS.look, …)``, ``const l = FLAGS.look``), other than
    in its declaration, an import or export, a type (``typeof FLAGS``), a
    property key or a spread (``...FLAGS``, which copies). Read as text with
    the comments blanked out, so a string can refuse."""
    key = (str(Path(repo_dir).resolve()), name, str(Path(declared_in).resolve()))
    if key in _REGISTRY_ESCAPES:
        return _REGISTRY_ESCAPES[key]
    root = Path(repo_dir)
    files = [root] if root.is_file() else [p for p in _walk_files(root) if p.suffix in _EXTENSIONS]
    escapes = False
    for file in files:
        text = _checked_text(file)
        if text is True:
            escapes = True
            break
        if not isinstance(text, str) or name not in text:
            continue
        text = _without_comments(text, _EXTENSIONS[file.suffix])
        names = {name} | set(re.findall(r"\b" + re.escape(name) + r"\s+as\s+([\w$]+)", text))
        declares = file.resolve() == Path(declared_in).resolve()
        imports = re.search(r"\b(?:import|export)\b[^;]*\b" + re.escape(name) + r"\b", text) or re.search(
            r"\.\s*" + re.escape(name) + r"\b", text
        )
        if not (declares or imports):
            continue  # another binding of the same name
        if any(_name_escapes(text, alias, registry) for alias in names):
            escapes = True
            break
    _REGISTRY_ESCAPES[key] = escapes
    return escapes


def _without_comments(text: str, grammar: str) -> str:
    """``text`` with every comment the parse finds blanked out (lengths kept)."""
    data = bytearray(text.encode("utf-8"))
    for node in ts_syntax._walk(ts_syntax._parse(text, grammar)):
        if node.type == "comment":
            data[node.start_byte : node.end_byte] = b" " * (node.end_byte - node.start_byte)
    return data.decode("utf-8", "replace")


_CHAIN_LINK = re.compile(r"\s*\??\.\s*[\w$]+|\s*\[[^\]\n]*\]")


def _name_escapes(text: str, name: str, registry: Node) -> bool:
    for match in re.finditer(r"(?<![\w$])" + re.escape(name) + r"\b", text):
        before = text[: match.start()]
        line = before[before.rfind("\n") + 1 :]
        end = match.end()
        depth = 0
        while (link := _CHAIN_LINK.match(text, end)) is not None:
            end, depth = link.end(), depth + 1
        after = text[end : end + 3]
        if depth == 0 and re.search(r"\b(?:const|let|var)\s+$", line):
            continue  # the declaration
        if re.match(r"\s*(?:(?<![=!<>])=(?![=>])|\?\?=|\|\|=|&&=|\+=|-=|\+\+|--)", text[end:]):
            return True
        if re.match(r"\s*[,}\]]", after) and re.search(r"[}\]]\s*=(?![=>])", text[end : text.find("\n", end) if "\n" in text[end:] else len(text)]) and re.search(r"[{\[,:]\s*(?:[\w$]+\s*\??\.\s*)*$", line):
            return True  # a destructuring target
        if re.search(r"^\s*(?:import|export)\b", line) or re.search(r"\b(?:const|let|var)\s+$", line):
            continue
        if re.search(r"\b(?:typeof|keyof)\s+(?:[\w$]+\s*\??\.\s*)*$", line) or re.search(r"\.\.\.\s*(?:[\w$]+\s*\??\.\s*)*$", line):
            continue
        if depth == 0 and re.match(r"\s*:(?!:)", text[end:]) and re.search(r"[{,]\s*$", line):
            continue  # a property key
        if re.match(r"\s*[.\[(]", text[end:]):
            continue  # read further, or called
        reached = _reached(registry, depth)
        if reached is None or not reached or any(v.type not in _PRIMITIVE_NODES - {"template_string"} for v in reached):
            return True  # an object of the registry handed on
    return False


def _registry_object(tree: Node, path: str, name: Node) -> tuple[Node, str, str] | None:
    """The object literal ``name`` means when it is an ``as const`` registry:
    a top-level ``const`` of this file bound once, or one exported as
    ``export const`` by the relative module a named import of it reads. Its
    entries are readonly to the compiler; a write through a cast is not
    modelled."""
    from flag_cleanup import inert_calls, ts_scope

    binders = ts_scope.bindings(tree, _text(name))
    if len(binders) != 1:
        return None
    declarator = binders[0].parent
    if declarator is not None and declarator.type == "variable_declarator":
        found = _as_const_object(declarator)
        return None if found is None else (found, _text(name), path)
    imported = inert_calls._imported(binders[0])
    if imported is None or not imported[0].startswith("."):
        return None
    for candidate in _module_candidates(path, imported[0]):
        if candidate.suffix in (".ts", ".tsx", ".mts", ".cts") and candidate.is_file():
            try:
                other = ts_syntax._parse(mock_stubs._read_exact(candidate), _EXTENSIONS[candidate.suffix])
            except (OSError, UnicodeDecodeError):
                return None
            found = [b for b in ts_scope.bindings(other, imported[1])]
            if len(found) != 1 or found[0].parent is None or found[0].parent.type != "variable_declarator":
                return None
            lexical = found[0].parent.parent
            if lexical is None or lexical.parent is None or lexical.parent.type != "export_statement":
                return None
            registry = _as_const_object(found[0].parent)
            return None if registry is None else (registry, imported[1], str(candidate))
    return None


def _as_const_object(declarator: Node) -> Node | None:
    """The object literal of a top-level ``const X = { … } as const``."""
    lexical = declarator.parent
    if not _const_declarator(declarator) or lexical is None:
        holder = None
    else:
        holder = lexical.parent.parent if lexical.parent is not None and lexical.parent.type == "export_statement" else lexical.parent
    if holder is None or holder.type != "program":
        return None
    value = declarator.child_by_field_name("value")
    if value is None or value.type != "as_expression" or not any(c.type == "const" for c in value.children):
        return None
    inner = value.named_children[0] if value.named_children else None
    while inner is not None and inner.type == "parenthesized_expression":
        inner = _unwrap_once(inner)
    return inner if inner is not None and inner.type == "object" else None


def _only_reads(expr: Node | None) -> bool:
    """A returned expression that calls and constructs nothing: a primitive, a
    name, a property or index read, or a ternary or ``&&``/``||``/``??`` whose
    every possible result is one of those."""
    while expr is not None and expr.type == "parenthesized_expression" and expr.named_children:
        expr = expr.named_children[0]
    if expr is None:
        return False
    if _certainly_boolean(expr):
        return True
    if expr.type in {"identifier", "member_expression", "subscript_expression"}:
        return not any(
            n.type in {"call_expression", "new_expression", "await_expression"} or n.type in _FUNCTION_NODES
            for n in ts_syntax._walk(expr)
        )
    if expr.type == "binary_expression":
        operator = expr.child_by_field_name("operator")
        return (
            operator is not None
            and _text(operator) in _LOGICAL
            and _only_reads(expr.child_by_field_name("left"))
            and _only_reads(expr.child_by_field_name("right"))
        )
    if expr.type == "ternary_expression":
        return _only_reads(expr.child_by_field_name("consequence")) and _only_reads(
            expr.child_by_field_name("alternative")
        )
    return False


_TEST_DOUBLE_METHODS = frozenset({"stub", "fn", "spyOn", "createStubInstance"})
_TEST_FILE = re.compile(r"(\.(test|spec)\.[cm]?[jt]sx?$)|(/__tests__/)")
#: A directory of test support code, matched on the path from the repository
#: root. A declaration there that only reads is a fake (see ``_a_fake``).
_TEST_DIRECTORY = re.compile(r"(?:\A|/)(?:tests?|__mocks__|fixtures|__fixtures__)/")


#: Packages whose ``fn``/``spyOn``, imported by name, make the same spy as
#: ``vi.fn``/``jest.fn``: Storybook re-exports Vitest's.
_TEST_DOUBLE_PACKAGES = frozenset({"storybook/test", "@storybook/test", "@vitest/spy", "jest-mock"})


def _is_test_double(value: Node | None, imported_double: Callable[[Node], bool] | None = None) -> bool:
    """``sinon.stub(..)``, ``jest.fn()``, ``vi.fn().mockResolvedValue(..)``,
    ``x.spyOn(..)``, and, given ``imported_double``, a call of a name it
    proves is a test library's (``fn(..).mockName(..)``, see
    :func:`_imported_test_double`)."""
    while value is not None and value.type == "call_expression":
        callee = value.child_by_field_name("function")
        if callee is not None and callee.type == "identifier" and imported_double is not None:
            return imported_double(callee)
        if callee is None or callee.type != "member_expression":
            return False
        prop = callee.child_by_field_name("property")
        if prop is not None and _text(prop) in _TEST_DOUBLE_METHODS:
            return True
        value = callee.child_by_field_name("object")
    return False


def _imported_test_double(callee: Node, tree: Node, path: str, repo_dir: str) -> bool:
    """Whether ``callee`` names ``fn`` or ``spyOn`` of :data:`_TEST_DOUBLE_PACKAGES`,
    bound once in the file by a value import of it from the package."""
    from flag_cleanup import cross_file_ts, inert_calls, ts_scope

    binders = ts_scope.bindings(tree, _text(callee))
    imported = inert_calls._imported(binders[0]) if len(binders) == 1 else None
    return (
        imported is not None
        and imported[0] in _TEST_DOUBLE_PACKAGES
        and imported[1] in ("fn", "spyOn")
        and cross_file_ts.names_package(path, imported[0], repo_dir)
    )


#: Calls of a global that always return a primitive, when the file binds
#: no other value to the name.
_PRIMITIVE_GLOBALS = frozenset({"Boolean", "String", "Number"})


def _not_callable(expr: Node | None, tree: Node, depth: int = 0) -> bool:
    """Whether ``expr`` can never evaluate to a function.

    A primitive (:func:`_certainly_boolean`), an object or array literal,
    ``Boolean(x)``/``String(x)``/``Number(x)`` when the file binds none of
    those names, ``a && b`` when ``b`` cannot (a function is truthy, so
    ``a`` is the result only when it is not one), ``a || b``, ``a ?? b`` or
    a ternary when no operand that can be the result can, and a name bound
    once in the file by a ``const`` whose value cannot, or whose declared type
    is a primitive. Nothing else: a ``let``, a parameter or a property can be
    given a function later."""
    while expr is not None and expr.type in ("parenthesized_expression", "non_null_expression") and expr.named_children:
        expr = expr.named_children[0]
    if expr is None or depth > 8:
        return False
    if _certainly_boolean(expr) or expr.type in ("object", "array"):
        return True
    if expr.type == "binary_expression":
        operator = _text(expr.child_by_field_name("operator"))
        right = _not_callable(expr.child_by_field_name("right"), tree, depth + 1)
        if operator == "&&":
            return right
        return operator in ("||", "??") and right and _not_callable(expr.child_by_field_name("left"), tree, depth + 1)
    if expr.type == "ternary_expression":
        return _not_callable(expr.child_by_field_name("consequence"), tree, depth + 1) and _not_callable(
            expr.child_by_field_name("alternative"), tree, depth + 1
        )
    if expr.type == "call_expression":
        callee = expr.child_by_field_name("function")
        return (
            callee is not None
            and callee.type == "identifier"
            and _text(callee) in _PRIMITIVE_GLOBALS
            and not _bound_anywhere(tree, _text(callee))
        )
    if expr.type == "identifier":
        from flag_cleanup import ts_scope

        binders = ts_scope.bindings(tree, _text(expr))
        if len(binders) != 1:
            return False
        holder = binders[0].parent
        if holder is None:
            return False
        annotation = holder.child_by_field_name("type")
        if holder.type != "variable_declarator" or holder.child_by_field_name("name") != binders[0]:
            return False
        if not _const_declarator(holder):
            return False
        if annotation is not None:
            return _primitive_return(annotation)
        return _not_callable(holder.child_by_field_name("value"), tree, depth + 1)
    return False


def _const_declarator(node: Node) -> bool:
    """Whether ``node`` is a declarator of a ``const``: the one declaration
    whose value nothing can replace. A ``let``, a parameter, a property, a
    field (``readonly`` or not) and an interface member can all be given a
    function by a write this scan may not see."""
    lexical = node.parent if node.type == "variable_declarator" else None
    return lexical is not None and lexical.type == "lexical_declaration" and any(
        c.type == "const" for c in lexical.children
    )


#: Calls that define a property from a descriptor: ``(target, key, desc)``.
_DEFINE_PROPERTY = frozenset({"Object.defineProperty", "Reflect.defineProperty"})
_ASSIGNMENTS = frozenset({"assignment_expression", "augmented_assignment_expression"})


def _callee_text(call: Node) -> str:
    callee = call.child_by_field_name("function")
    return _text(callee).replace(" ", "") if callee is not None else ""


def _descriptor_possibly_async(descriptor: Node | None, not_callable: Callable[[Node], bool] | None) -> bool | None:
    """A property descriptor may define a function unless it is an object
    literal of plain ``value``/``writable``/``enumerable``/``configurable``
    keys whose ``value``, if any, cannot be a function. A getter can return
    anything."""
    if descriptor is None or descriptor.type != "object":
        return True
    for prop in descriptor.named_children:
        if prop.type == "comment":
            continue
        key = prop.child_by_field_name("key") if prop.type == "pair" else None
        if key is None or _text(key).strip("'\"") not in ("value", "writable", "enumerable", "configurable"):
            return True
        if _text(key).strip("'\"") == "value" and not (not_callable is not None and not_callable(prop.child_by_field_name("value"))):
            return True
    return None


def _written_value_possibly_async(
    value: Node | None,
    sync_call: Callable[[Node], bool] | None,
    imported_double: Callable[[Node], bool] | None,
    not_callable: Callable[[Node], bool] | None,
    boolean_leaf: Callable[[Node], str | None] | None = None,
) -> bool | None:
    """What a write gives the name (``o.enabled = <value>``), judged as a
    declarator's value is: a function by its ``async`` token, return type or
    returns, a test double or a value that cannot be a function by nothing,
    anything else as possibly async."""
    if value is None:
        return True
    if value.type in _FUNCTION_VALUES:
        if _has_async_token(value):
            return True
        if _does_nothing(value):
            return None
        rtype = value.child_by_field_name("return_type")
        if rtype is not None:
            return not _primitive_return(rtype)
        return not _returns_only_booleans(value, sync_call, boolean_leaf)
    if _is_test_double(value, imported_double):
        return None
    if not_callable is not None and not_callable(value):
        return None
    return True


#: Calls that copy the own (or, for lodash's, inherited) properties of
#: their later arguments onto the first: ``Object.assign(t, s)``,
#: ``_.merge(t, s)``, ``$.extend(t, s)``, a bare ``merge(t, s)``. By the last
#: name, on any receiver: an alias or a wrapper of one is looked for below.
_COPIERS = frozenset(
    {"assign", "assignIn", "assignWith", "assignInWith", "merge", "mergeWith", "extend", "extendWith", "defaults",
     "defaultsDeep", "mixin"}
)
#: Calls that define properties from a descriptor map, or one by a key.
_DEFINERS = frozenset({"Object.defineProperties", "Object.defineProperty", "Reflect.defineProperty", "Reflect.set"})


#: The nodes :func:`_bulk_copy` judges.
_COPY_NODES = frozenset({"call_expression", "member_expression", "identifier", "subscript_expression"})
#: Copiers that write only their first argument (lodash's, ``Object.assign``'s
#: shape); a customizer (``…With``) is a source that holds no key, as a
#: function written in place does.
_FIRST_TARGET_COPIERS = frozenset(
    {"assign", "assignIn", "assignWith", "assignInWith", "merge", "mergeWith", "extendWith", "defaults", "defaultsDeep"}
)
#: Receivers whose setters write their first argument (lodash and friends).
_UTILITY_RECEIVERS = frozenset({"_", "lodash", "R", "Ember", "angular", "$", "jQuery"})
#: Calls that write a value under a path they are given: ``_.set(o, "a.isOn", v)``.
_PATH_SETTERS = frozenset({"set", "setWith", "update", "updateWith"})
#: Legacy accessors that define a property by a key they are given, on their receiver.
_LEGACY_DEFINERS = frozenset({"__defineGetter__", "__defineSetter__"})


#: Compound assignments that may store their right side as it is (``o[k] ??= f``).
_LOGICAL_ASSIGNMENTS = frozenset({"??=", "||=", "&&="})
#: Global functions that run a string they are given as code.
_STRING_TIMERS = frozenset({"setTimeout", "setInterval"})


def _free_at(mention: Node, name: str, bound: list[Node] | None = None) -> bool:
    """Whether ``name`` at ``mention`` is a global: no binding of it has a
    scope enclosing the mention (:func:`_binding_scope`). A binding whose
    scope this cannot tell, and an assignment, binds nothing here.
    ``bound``: the file's bindings of ``name``, when already known."""
    from flag_cleanup import ts_scope

    root = mention
    while root.parent is not None:
        root = root.parent
    for binder in ts_scope.bindings(root, name) if bound is None else bound:
        scope = _binding_scope(binder, root)
        if scope is not None and scope.start_byte <= mention.start_byte and mention.end_byte <= scope.end_byte:
            return False
    return True


#: Nodes between a bound name and the construct binding it.
_PATTERN_HOPS = frozenset({
    "object_pattern", "array_pattern", "pair_pattern", "shorthand_property_identifier_pattern", "assignment_pattern",
    "object_assignment_pattern", "rest_pattern", "required_parameter", "optional_parameter",
})
#: Constructs whose body holds a ``var``.
_VAR_SCOPES = frozenset({
    "function_declaration", "generator_function_declaration", "function_expression", "function", "generator_function",
    "arrow_function", "method_definition", "class_static_block", "program",
})


def _binding_scope(binder: Node, root: Node) -> Node | None:
    """The node a binding is visible in, the narrowest where JavaScript
    leaves it open (a function declared in a block: the block): a
    ``var``'s function, a ``let``/``const``/class's block or loop, a
    parameter's function, a catch clause, a named function or class
    expression itself, an import's file. None for an assignment, a
    TypeScript ambient declaration (``declare var x``) or a form not
    listed."""
    parent = binder.parent
    if parent is None:
        return None
    above = parent
    while above is not None:
        if above.type == "ambient_declaration":
            return None  # `declare var Api: any` binds nothing at run time
        above = above.parent
    if parent.type in ("function_declaration", "generator_function_declaration", "class_declaration") and (
        parent.child_by_field_name("name") == binder
    ):
        holder = parent.parent
        return holder.parent if holder is not None and holder.type == "export_statement" else holder
    if parent.type in ("function_expression", "function", "generator_function", "class") and parent.child_by_field_name("name") == binder:
        return parent
    if parent.type in ("import_specifier", "import_clause", "namespace_import", "import_require_clause"):
        return root
    current = binder
    while current.parent is not None and current.parent.type in _PATTERN_HOPS:
        current = current.parent
    holder = current.parent
    if holder is None:
        return None
    if holder.type == "variable_declarator":
        declaration = holder.parent
        if declaration is None:
            return None
        if declaration.type == "variable_declaration":
            scope = declaration.parent
            while scope is not None and scope.type not in _VAR_SCOPES:
                scope = scope.parent
            return scope
        return declaration.parent if declaration.type == "lexical_declaration" else None
    if holder.type == "formal_parameters":
        return holder.parent
    if holder.type == "arrow_function" and holder.child_by_field_name("parameter") == current:
        return holder
    if holder.type == "catch_clause":
        return holder
    if holder.type == "for_in_statement" and holder.child_by_field_name("left") == current:
        kind = holder.child_by_field_name("kind")
        if kind is not None and _text(kind) == "var":
            scope = holder.parent
            while scope is not None and scope.type not in _VAR_SCOPES:
                scope = scope.parent
            return scope
        return holder
    return None


def _free(node: Node, name: str) -> bool:
    """Whether ``name`` is bound nowhere in ``node``'s file: a global."""
    from flag_cleanup import ts_scope

    root = node
    while root.parent is not None:
        root = root.parent
    return not ts_scope.bindings(root, name)


def _evaluates_code(node: Node) -> bool:
    """Whether ``node`` may run a string as code, which can write anything to
    any module (``require('./flags').isOn = …`` in the string): the global
    ``eval`` mentioned anywhere but under ``typeof`` (a direct or an indirect
    call, an alias, ``window.eval``), the global ``Function`` called,
    constructed or handed on (``instanceof Function``, ``Function.prototype``
    held and a member of it other than its ``constructor`` run nothing), a
    ``.constructor`` put to use (:func:`constructor_runs`:
    ``(() => {}).constructor(src)`` is ``Function``), ``globalThis['eval']``,
    and ``setTimeout``/``setInterval`` handed a string."""
    parent = node.parent
    if node.type == "identifier":
        name = _text(node)
        if name not in ("eval", "Function") or _in_type(node) or not _free_at(node, name):
            return False
        if parent is not None and parent.type == "unary_expression" and _text(parent.children[0]) == "typeof":
            return False
        if name == "Function":
            if parent is not None and parent.type == "binary_expression" and _text(parent.child_by_field_name("operator")) == "instanceof":
                return parent.child_by_field_name("right") != node
            return not function_prototype_inert(node)
        return True
    if node.type in ("member_expression", "subscript_expression"):
        key = _fixed_key(node)
        obj = node.child_by_field_name("object")
        if key in ("eval", "Function"):
            # `window.eval`, `globalThis['eval']`, `globalThis.Function(src)`, `new window.Function(src)`
            return obj is not None and _text(obj) in _GLOBAL_RECEIVERS - {"this"}
        return names_constructor(node) and constructor_runs(node)
    if node.type != "call_expression":
        return False
    callee = node.child_by_field_name("function")
    args = node.child_by_field_name("arguments")
    if callee is None or args is None:
        return False
    if callee.type == "member_expression":
        prop = callee.child_by_field_name("property")
        if prop is not None and _text(prop) == "constructor":
            return True
    name = _callee_name(callee)
    if name.rsplit(".", 1)[-1] in _STRING_TIMERS and (name in _STRING_TIMERS or name.split(".", 1)[0] in _GLOBAL_RECEIVERS):
        first = next((c for c in args.named_children if c.type != "comment"), None)
        return first is not None and first.type in ("string", "template_string", "binary_expression")
    return False


def function_prototype_inert(node: Node) -> bool:
    """Whether the identifier ``Function`` (the global) is only the object of
    ``Function.prototype`` held as a value, or of a fixed-name member of it
    other than ``constructor`` (``Function.prototype.toString.call(f)``).

    Shared by every walk that judges code run from a string (this module's
    :func:`_evaluates_code`, ``ts_driven_clients._evaluates_code``). It is
    sound only beside :func:`constructor_runs`: ``Function.prototype`` is the
    prototype of every function value, so the one way from it to
    ``Function`` (``.constructor``) is open from any function or object
    (``(() => {}).constructor``, ``({}).constructor.constructor``), and is
    judged wherever a ``.constructor`` is put to use. ``Function.prototype``
    itself, called, runs nothing. Everything else about ``Function`` (called,
    constructed, held, handed on, ``Function.call``, ``Function.prototype``
    read by a computed key or for its ``constructor``) is code from a string."""
    parent = node.parent
    if parent is None or parent.type != "member_expression" or parent.child_by_field_name("object") != node:
        return False
    prop = parent.child_by_field_name("property")
    if prop is None or prop.type != "property_identifier" or _text(prop) != "prototype":
        return False
    above = parent.parent
    if above is not None and above.type == "subscript_expression" and above.child_by_field_name("object") == parent:
        return False  # `Function.prototype[k]`: maybe its `constructor`
    if above is not None and above.type == "member_expression" and above.child_by_field_name("object") == parent:
        after = above.child_by_field_name("property")
        return after is not None and after.type == "property_identifier" and _text(after) != "constructor"
    return True  # held: a function's prototype like any other


def names_constructor(member: Node, fold=None) -> bool:
    """Whether a member access may read ``constructor``: ``x.constructor``,
    ``x["constructor"]``, ``x[`constructor`]``, a literal key spelled with
    an escape (``x["\\x63onstructor"]``, not decoded here, so it may be), or
    a key ``fold`` (a caller's literal folder, ``"constr" + "uctor"``)
    builds. A key computed at run time is the residue
    :func:`constructor_runs` names."""
    from flag_cleanup import ts_mock_config

    if member.type == "member_expression":
        prop = member.child_by_field_name("property")
        return prop is not None and prop.type == "property_identifier" and _text(prop) == "constructor"
    if member.type != "subscript_expression":
        return False
    index = member.child_by_field_name("index")
    while index is not None and index.type in _SEE_THROUGH:
        index = next((c for c in index.named_children if c.type != "comment"), None)
    if index is None:
        return False
    if index.type in ("string", "template_string") and any(c.type == "escape_sequence" for c in index.named_children):
        return True
    literal = ts_mock_config.plain_string(index)
    if literal is not None:
        return literal == "constructor"
    return fold is not None and fold(index) == "constructor"


def constructor_runs(member: Node) -> bool:
    """Whether a ``.constructor`` member may be ``Function`` put to use:
    anything but a member read off it (``x.constructor.name``), an operand
    of a comparison, ``instanceof`` or ``typeof``, a ``switch``'s value
    (compared with each case by ``===``), and ``new this.constructor(…)``
    in a class (its own class). Called, constructed, held by a name or
    handed on, it can run a string: ``(() => {}).constructor(src)``.

    Shared with ``ts_driven_clients`` (whose loader walk asks it of every
    member read by ``constructor``). What neither walk sees, and accepts:
    ``constructor`` reached by a key computed at run time (``f[k]``), by
    ``Reflect.get(f, "constructor")`` or by
    ``Object.getOwnPropertyDescriptor(…).value``; closing those would make
    every ``x[k](…)`` code from a string."""
    current = member
    while current.parent is not None and current.parent.type in _SEE_THROUGH:
        current = current.parent
    parent = current.parent
    if parent is None:
        return True
    if parent.type in ("member_expression", "subscript_expression") and parent.child_by_field_name("object") == current:
        return False
    if parent.type == "binary_expression" and _text(parent.child_by_field_name("operator")) in (*_COMPARISON, "instanceof"):
        return False
    if parent.type == "switch_statement" and parent.child_by_field_name("value") == current:
        return False  # `switch (e.constructor) { case Refused: … }`
    if parent.type == "unary_expression" and _text(parent.children[0]) == "typeof":
        return False
    if parent.type == "new_expression" and parent.child_by_field_name("constructor") == current:
        obj = member.child_by_field_name("object")
        holder = member.parent
        while holder is not None and holder.type != "class_body":
            holder = holder.parent
        return not (obj is not None and obj.type == "this" and holder is not None)
    if parent.type == "variable_declarator" and parent.child_by_field_name("value") == current and _const_declarator(parent):
        # `const ctor = job.constructor; ctor.name`: held by a `const` whose
        # every use only reads a member of it as a value. Calling it, handing it
        # on, `call`/`apply`/`bind` or its own `constructor` can run a string.
        name = parent.child_by_field_name("name")
        if name is None or name.type != "identifier":
            return True
        tree = parent
        while tree.parent is not None:
            tree = tree.parent
        uses = _references(tree, _text(name), name)
        return uses is None or not all(_reads_a_member_value(use) or _inert_constructor_use(use, tree) for use in uses)
    return True


#: The methods a constructor's ``.prototype`` may be the receiver of without
#: handing it on: each only tests a property and returns a boolean.
_PROTOTYPE_TESTS = frozenset({"hasOwnProperty", "isPrototypeOf"})


def _climbed(node: Node) -> Node:
    while node.parent is not None and node.parent.type in _SEE_THROUGH:
        node = node.parent
    return node


def _strictly_compared(node: Node) -> bool:
    parent = node.parent
    return (
        parent is not None and parent.type == "binary_expression"
        and _text(parent.child_by_field_name("operator")) in ("===", "!==")
    )


def _optional(node: Node) -> bool:
    """Whether a member or call is optional (``a?.b``, ``f?.()``)."""
    return any(c.type in ("optional_chain", "?.") for c in node.children)


def _inert_constructor_use(use: Node, tree: Node) -> bool:
    """Whether a use of a ``const`` holding ``x.constructor`` (user ruling
    2026-12-18) is an operand of ``===``/``!==``, or a fixed ``.prototype``
    read whose value is only looked through (:func:`_inert_prototype`)."""
    current = _climbed(use)
    if _strictly_compared(current):
        return True
    parent = current.parent
    if parent is None or parent.type != "member_expression" or parent.child_by_field_name("object") != current or _optional(parent):
        return False
    prop = parent.child_by_field_name("property")
    return prop is not None and prop.type == "property_identifier" and _text(prop) == "prototype" and _inert_prototype(parent, tree)


def _inert_prototype(node: Node, tree: Node, depth: int = 0) -> bool:
    """Whether a constructor's prototype (``ctor.prototype``, or a ``const``
    holding it) is only compared (``===``/``!==``), the receiver of a direct
    ``hasOwnProperty(…)``/``isPrototypeOf(…)`` call (no computed member, no
    optional call), held by a ``const`` every use of which is the same, or
    handed to a function of the file that only takes its
    ``Object.prototype.toString.call(…)`` (:func:`_to_string_helper`)."""
    if depth > 4:
        return False
    current = _climbed(node)
    if _strictly_compared(current):
        return True
    parent = current.parent
    if parent is None:
        return False
    if parent.type == "member_expression" and parent.child_by_field_name("object") == current:
        prop = parent.child_by_field_name("property")
        call = parent.parent
        return (
            prop is not None and prop.type == "property_identifier" and _text(prop) in _PROTOTYPE_TESTS
            and not _optional(parent) and call is not None and call.type == "call_expression"
            and call.child_by_field_name("function") == parent and not _optional(call)
        )
    if parent.type == "variable_declarator" and parent.child_by_field_name("value") == current and _const_declarator(parent):
        name = parent.child_by_field_name("name")
        if name is None or name.type != "identifier":
            return False
        uses = _references(tree, _text(name), name)
        return bool(uses) and all(_inert_prototype(use, tree, depth + 1) for use in uses)
    if parent.type == "arguments":
        call = parent.parent
        if call is None or call.type != "call_expression" or _optional(call):
            return False
        index = [c for c in parent.named_children if c.type != "comment"].index(current)
        return _to_string_helper(call, index, tree)
    return False


def _to_string_helper(call: Node, index: int, tree: Node) -> bool:
    """Whether ``call`` calls, by its name, the one function declaration of
    the file so named (never written, every mention of it a direct call),
    whose ``index``-th parameter is a plain name every mention of which in
    the function is the only argument of ``Object.prototype.toString.call(…)``
    (that spelling, ``Object`` the global), whose result the function only
    returns or compares; and the function never mentions ``arguments``."""
    callee = call.child_by_field_name("function")
    if callee is None or callee.type != "identifier":
        return False
    name = _text(callee)
    declarations = [
        n for n in ts_syntax._walk(tree)
        if n.type == "function_declaration" and (lambda f: f is not None and _text(f) == name)(n.child_by_field_name("name"))
    ]
    if len(declarations) != 1:
        return False
    function = declarations[0]
    binder = function.child_by_field_name("name")
    mentions = _references(tree, name, binder)
    if mentions is None or any(
        m.parent is None or m.parent.type != "call_expression" or m.parent.child_by_field_name("function") != m for m in mentions
    ):
        return False
    params = function.child_by_field_name("parameters")
    body = function.child_by_field_name("body")
    if params is None or body is None:
        return False
    listed = [c for c in params.named_children if c.type != "comment"]
    if index >= len(listed):
        return False
    param = listed[index]
    if param.type in ("required_parameter", "optional_parameter"):
        if param.type == "optional_parameter" or param.child_by_field_name("value") is not None:
            return False
        param = param.child_by_field_name("pattern")
    if param is None or param.type != "identifier":
        return False
    pname = _text(param)
    if any(n.type == "identifier" and _text(n) == "arguments" for n in ts_syntax._walk(body)):
        return False
    uses = [n for n in ts_syntax._walk(body) if n.type in ("identifier", "shorthand_property_identifier") and _text(n) == pname]
    if not uses:
        return False
    for use in uses:
        args = use.parent
        target = args.parent if args is not None and args.type == "arguments" else None
        if (
            target is None or target.type != "call_expression" or _optional(target)
            or [c for c in args.named_children if c.type != "comment"] != [use]
        ):
            return False
        function_text = target.child_by_field_name("function")
        if function_text is None or "".join(_text(function_text).split()) != "Object.prototype.toString.call":
            return False
        root_object = function_text
        while root_object.type == "member_expression":
            root_object = root_object.child_by_field_name("object")
        if root_object is None or not _free_at(root_object, "Object"):
            return False
        result = _climbed(target)
        if not (_strictly_compared(result) or (result.parent is not None and result.parent.type == "return_statement")):
            return False
    return True


def _reads_a_member_value(use: Node) -> bool:
    """Whether ``use`` is only the object of a fixed-name member read that is
    itself a plain value (``ctor.name``): not called, not chained further,
    not written, and not ``call``/``apply``/``bind``/``constructor``/``prototype``/``__proto__``."""
    parent = use.parent
    if parent is None or parent.type != "member_expression" or parent.child_by_field_name("object") != use:
        return False
    prop = parent.child_by_field_name("property")
    if prop is None or _text(prop) in ("call", "apply", "bind", "constructor", "prototype", "__proto__"):
        return False
    above = parent.parent
    while above is not None and above.type in _SEE_THROUGH:
        above = above.parent
    if above is None:
        return True
    if above.type in ("member_expression", "subscript_expression", "call_expression", "new_expression"):
        return False
    return not _written_target(parent)


def _callee_name(callee: Node) -> str:
    """The callee's text, a string-keyed member spelled as a dotted one
    (``Object['assign']`` reads ``Object.assign``)."""
    text = _text(callee).replace(" ", "").replace("?.", ".")
    return re.sub(r"\[(['\"`])([\w$]+)\1\]", r".\2", text)


def _bulk_copy(node: Node, any_value: bool = False) -> tuple[list[Node] | None, list[Node] | None] | None:
    """``(targets, sources)`` when ``node`` may put properties onto an object
    without naming each one: a call of a copier by its last name
    (:data:`_COPIERS`: the first argument the target for the ones whose
    shape is known, past ``extend``'s deep flag, every argument for the
    others), of a path setter (:data:`_PATH_SETTERS`,
    its path the source), of ``Object.defineProperties``, of
    ``Object.defineProperty``/``Reflect.defineProperty``/``Reflect.set``
    with a key that is not a literal (a literal key is a write
    :func:`_write_of` judges), of ``x.__defineGetter__(key, …)`` (its key
    the source), or a write to a computed member (``o[k] = v``, of ``o``).
    ``Object.assign`` or ``Object.defineProperties`` mentioned as anything
    but the callee (an alias, an argument) copies onto what this cannot see:
    ``(None, None)``. A string source is the key or path it spells
    (:func:`_carries`); ``sources`` is None when they cannot be listed, and
    ``targets`` when the target cannot be. With ``any_value``, a write whose
    value is never a function (``o[k] += 1``, ``o.set(k, {…})``) is a copy
    too: it still replaces whatever object the member held."""
    if _evaluates_code(node):
        return None, None  # `eval(src)`, `new Function(src)`: code this cannot read may write anything
    if node.type in ("member_expression", "subscript_expression") and _callee_name(node) in ("Object.assign", "Object.defineProperties"):
        holder = node.parent
        if holder is not None and holder.type == "call_expression" and holder.child_by_field_name("function") == node:
            pass  # the callee: judged as the call
        else:
            return None, None  # `Object['assign']` as a value copies onto what this cannot see
    if node.type == "subscript_expression":
        # `o[k] = v`: a property whose name is computed, which may be any.
        index = node.child_by_field_name("index")
        if _literal_key(index) or not _written_target(node):
            return None
        holder = node.parent
        while holder is not None and holder.type in _SEE_THROUGH:
            holder = holder.parent
        operator = holder.child_by_field_name("operator") if holder is not None else None
        logical = operator is not None and _text(operator) in _LOGICAL_ASSIGNMENTS
        if holder is not None and holder.type == "augmented_assignment_expression" and not logical and not any_value:
            return None  # `o[k] += v`: a number or a string, never a function
        if holder is not None and holder.type in _ASSIGNMENTS and not any_value and _never_function(holder.child_by_field_name("right")):
            return None  # `o[k] = a + b`, `o[k] ??= 0`: whatever it replaces, it returns no Promise
        return [node.child_by_field_name("object")], None
    if node.type in ("member_expression", "identifier"):
        text = _callee_name(node)
        if text not in ("Object.assign", "Object.defineProperties"):
            return None
        holder = node.parent
        if holder is not None and holder.type == "call_expression" and holder.child_by_field_name("function") == node:
            return None  # the callee: judged as the call
        if node.type == "identifier":
            return None  # `assign` alone: a call of it is judged by name
        return None, None
    callee = node.child_by_field_name("function")
    args = node.child_by_field_name("arguments")
    if callee is None or args is None or callee.type not in ("identifier", "member_expression", "subscript_expression"):
        return None
    text = _callee_name(callee)
    last = text.rsplit(".", 1)[-1]
    items = [c for c in args.named_children if c.type != "comment"]
    if not items:
        return None
    spread = any(c.type == "spread_element" for c in items)
    if text in _DEFINERS:
        if text != "Object.defineProperties" and len(items) >= 2 and _literal_key(items[1]):
            return None
        target = [items[0]] if items[0].type != "spread_element" else None
        if text != "Object.defineProperties" or spread:
            return target, None  # a computed key: the value may go under any name
        return target, items[1:2]
    if last in _LEGACY_DEFINERS and callee.type == "member_expression":
        receiver = callee.child_by_field_name("object")
        return [receiver] if receiver is not None else None, None if spread else items[:1]
    if last in _PATH_SETTERS:
        if spread:
            return None, None
        receiver = callee.child_by_field_name("object") if callee.type == "member_expression" else None
        if callee.type == "identifier" or (receiver is not None and _text(receiver) in _UTILITY_RECEIVERS):
            # `_.set(o, path, v)`, `set(o, path, v)`: the first argument, under its path
            if len(items) >= 3 and not any_value and _never_function(items[2]):
                return None
            return [items[0]], items[1:2] if len(items) >= 2 else None
        # `o.set(k, v)`: the receiver, under the key
        if len(items) >= 2 and not any_value and _never_function(items[1]):
            return None
        return ([receiver] if receiver is not None else None), items[:1]
    if last in _COPIERS:
        if spread:
            return None, None
        if last == "extend" and items[0].type in ("true", "false"):
            items = items[1:]  # `extend(true, target, …)`: a deep copy
            if not items:
                return None
        if text == "Object.assign" or last in _FIRST_TARGET_COPIERS or last == "extend":
            return [items[0]], items[1:]
        return list(items), list(items)  # a copier this does not know: any argument may be written
    return None


#: Built-in calls whose result is always a primitive.
_PRIMITIVE_BUILTINS = frozenset(
    {"Date.now", "String", "Number", "Boolean", "parseInt", "parseFloat", "JSON.stringify", "Number.parseInt",
     "Number.parseFloat", "Object.keys", "Array.isArray"}
)
#: Binary operators whose result is a number, a string or a boolean.
_PRIMITIVE_OPERATORS = frozenset(
    {"+", "-", "*", "/", "%", "**", "<<", ">>", ">>>", "&", "|", "^", "===", "!==", "==", "!=", "<", ">", "<=", ">=", "in", "instanceof"}
)


def _never_function(value: Node | None) -> bool:
    """Whether ``value`` is never a function by its syntax alone: a primitive
    literal or template, an arithmetic, comparison or string operation, a
    ``!``/``typeof``/``-`` unary, an update, an object or array literal, or a
    built-in call whose result is a primitive (``Date.now()``, ``String(x)``)."""
    while value is not None and value.type in ("parenthesized_expression",) and value.named_children:
        value = value.named_children[0]
    if value is None:
        return False
    if value.type in _PRIMITIVE_NODES or value.type in ("object", "array", "unary_expression", "update_expression"):
        return True
    if value.type == "call_expression":
        # `Date.now()`, `String(x)`, `Math.max(a, b)`: a built-in's primitive,
        # when the file binds the name to nothing of its own.
        from flag_cleanup import ts_scope

        callee = value.child_by_field_name("function")
        text = _text(callee).replace(" ", "") if callee is not None else ""
        root = text.split(".", 1)[0]
        tree = value
        while tree.parent is not None:
            tree = tree.parent
        return (text in _PRIMITIVE_BUILTINS or (root == "Math" and "." in text)) and not ts_scope.bindings(tree, root)
    if value.type == "binary_expression":
        operator = value.child_by_field_name("operator")
        return operator is not None and _text(operator) in _PRIMITIVE_OPERATORS
    return False


#: Copiers that merge an object source into the target's objects, level by level.
_DEEP_COPIERS = frozenset({"merge", "mergeWith", "defaultsDeep"})


def _deep_source(source: Node) -> bool:
    """Whether ``source`` is an argument of a DEEP copy (``_.merge``,
    ``mergeWith``, ``defaultsDeep``, ``angular.merge``, ``$.extend(true, …)``,
    ``extend(true, …)``): a key nested in it is written onto the target's
    member of the same path (``_.merge(this, { flags: { isOn } })`` replaces
    ``this.flags.isOn``)."""
    current = source
    while current.parent is not None and current.parent.type in _SEE_THROUGH:
        current = current.parent
    args = current.parent
    call = args.parent if args is not None and args.type == "arguments" else None
    if call is None or call.type != "call_expression":
        return False
    callee = call.child_by_field_name("function")
    if callee is None:
        return False
    last = _callee_name(callee).rsplit(".", 1)[-1]
    if last in _DEEP_COPIERS:
        return True
    items = [c for c in args.named_children if c.type != "comment"]
    return last == "extend" and bool(items) and items[0].type == "true"


def _object_keys(source: Node, deep: bool):
    """``(entry, key)`` for each entry of an object literal ``source``, and,
    when ``deep``, of every object literal nested as a value in it; ``key``
    is None for a spread."""
    for entry in source.named_children:
        if entry.type == "comment":
            continue
        if entry.type == "spread_element":
            yield entry, None
            continue
        key = entry.child_by_field_name("name") if entry.type == "method_definition" else (
            entry.child_by_field_name("key") if entry.type == "pair" else entry
        )
        yield entry, key
        if deep and entry.type == "pair":
            value = entry.child_by_field_name("value")
            if value is not None:
                value = _unwrapped(value)
                if value.type == "object":
                    yield from _object_keys(value, deep)


def _carries(source: Node, name: str) -> bool:
    """Whether a copy's source may hold a property ``name``: anything but an
    object literal of plain keys none of which is ``name`` (no spread, no
    computed key), nested object literals included for a deep copy
    (:func:`_deep_source`)."""
    deep = _deep_source(source)
    while source.type in _SEE_THROUGH:
        inner = _unwrap_once(source)
        if inner is None:
            break
        source = inner
    if source.type == "string":
        # a key or a path (`"isOn"`, `"a.isOn"`, `"a[isOn]"`): its segments
        return name in re.split(r"[.\[\]'\"]+", _text(source).strip("'\"`"))
    if source.type != "object":
        return source.type not in _PRIMITIVE_NODES - {"template_string"} or source.type == "template_string"
    for entry, key in _object_keys(source, deep):
        if key is None or key.type == "computed_property_name":
            return True
        if _text(key).strip("'\"`") == name:
            return True
    return False


#: Values that are a new object each time they are evaluated.
_FRESH_VALUES = frozenset(
    {"object", "array", "new_expression", "arrow_function", "function_expression", "function", "class",
     "string", "template_string", "number", "true", "false", "null", "regex"}
)


def _may_be_module(repo: "_Repo", path: str, tree: Node, node: Node | None, modules: frozenset[str]) -> bool:
    """Whether ``node``, a bulk copy's target in ``path``, may be the exports
    object of one of ``modules`` (:func:`_target_kind` is not ``fresh``)."""
    return _target_kind(repo, path, tree, node, modules) != "fresh"


def _target_kind(repo: "_Repo", path: str, tree: Node, node: Node | None, modules: frozenset[str], depth: int = 0) -> str:
    """What a bulk copy's target in ``path`` is, for the exports object of
    one of ``modules``: ``"module"`` when it resolves to one (``require``/
    ``import()`` of a specifier that resolves to one of them, or to a module
    that replaces its own exports by a value that may be,
    :func:`_exports_may_be`, or that no resolver reads and that is no package
    outside the checkout; a namespace import or ``require`` binding of one,
    a ``const`` holding one; ``module.exports``/``exports`` in one of them, or
    in a module that replaces its exports); ``"fresh"`` when it provably is
    not (an object or array literal, ``new …``, a function or class, the
    ``this`` of a base-class constructor, another module's own exports
    object, a package's export); ``"unknown"`` for anything this cannot
    resolve (a parameter, a ``let``, a member, a call, a value another module
    exports, ``this`` elsewhere)."""
    from flag_cleanup import cross_file_ts, ts_scope

    while node is not None and node.type in _SEE_THROUGH:
        node = _unwrap_once(node)
    if node is None or depth > 6:
        return "unknown"
    kind = node.type
    if kind == "new_expression":
        # `new Proxy(F, …)` is F seen through traps: a write to it writes F.
        proxied = _proxied(node)
        if proxied is not False:
            return _target_kind(repo, path, tree, proxied, modules, depth + 1) if proxied is not None else "unknown"
        return "fresh"
    if kind in _FRESH_VALUES:
        return "fresh"
    if kind == "this":
        return "fresh" if _fresh_this(node) else "unknown"
    if kind == "await_expression":
        return _target_kind(repo, path, tree, next((c for c in node.named_children), None), modules, depth + 1)
    if kind == "call_expression":
        spec = _loaded_specifier(tree, node)
        if spec is None:
            returned = _returned_argument(node)
            if returned is not None:
                # `Object.assign(F, …)`, `Object.freeze(F)`: F itself.
                return _target_kind(repo, path, tree, returned, modules, depth + 1)
            return "unknown"
        return "module" if _specifier_may_be(repo, path, spec, modules) else "fresh"
    spelling = _own_exports(node)
    if spelling is not None:
        here = str(Path(path).resolve())
        return "module" if here in modules or _exports_may_be(repo, here, modules) else "fresh"
    if kind != "identifier":
        return "unknown"
    name = _text(node)
    binders = ts_scope.bindings(tree, name)
    if len(binders) != 1:
        return "unknown"
    binder = binders[0]
    if ts_scope._in_import(binder):
        file = repo.scope_files().file(path)
        imported = file.import_of(name) if file is not None else None
        if imported is None or imported.specifier is None:
            return "unknown"
        if imported.imported in (None, "=", "default"):
            # A default import of a CommonJS module is its exports object
            # (`esModuleInterop`, every bundler): counted as the namespace is.
            if _specifier_may_be(repo, path, imported.specifier, modules):
                return "module"
            if imported.imported != "default":
                return "fresh"
        # A named or default import is a value another module exports.
        if imported.module is None and cross_file_ts.package_outside(path, imported.specifier, repo.scope_files().repo_dir):
            return "fresh"
        return "unknown"
    holder = binder.parent
    if holder is not None and holder.type == "variable_declarator" and holder.child_by_field_name("name") == binder and _const_declarator(holder):
        return _target_kind(repo, path, tree, holder.child_by_field_name("value"), modules, depth + 1)
    return "unknown"


def _method_target_kind(repo: "_Repo", path: str, tree: Node, node: Node | None, modules: frozenset[str]) -> str:
    """:func:`_target_kind`, except that the receiver of a method-call write
    (``intro.set(v)``) is ``"fresh"`` when it is a value a package made
    (:func:`_package_made`)."""
    parent = node.parent if node is not None else None
    if (
        node is not None
        and node.type == "identifier"
        and parent is not None
        and parent.type == "member_expression"
        and parent.child_by_field_name("object") == node
        and parent.parent is not None
        and parent.parent.type == "call_expression"
        and parent.parent.child_by_field_name("function") == parent
        and _package_made(repo, path, node)
    ):
        return "fresh"
    return _target_kind(repo, path, tree, node, modules)


def _package_import(repo: "_Repo", file, name: Node) -> bool:
    """Whether the identifier ``name`` is bound by a value import (named or
    default) from a package outside the checkout
    (:func:`cross_file_ts.package_outside`)."""
    from flag_cleanup import cross_file_ts, ts_scope

    bound = file.binding_of(name)
    if bound is None or not ts_scope._in_import(bound):
        return False
    imported = file.import_of(_text(name))
    return (
        imported is not None
        and not imported.type_only
        and imported.module is None
        and imported.specifier is not None
        and not imported.specifier.startswith((".", "/", "#"))
        and cross_file_ts.package_outside(file.path, imported.specifier, repo.scope_files().repo_dir)
    )


#: Literals an initializer's argument may be (:func:`_package_made`). No
#: string: a loader package reads one as a path (``importFresh("./flags")``).
_PLAIN_LITERALS = frozenset({"number", "true", "false", "null"})


def _package_made(repo: "_Repo", path: str, receiver: Node) -> bool:
    """Whether ``receiver`` is a value a package made, which no write can be
    the exports object of a module of the checkout (user ruling 2026-12-17):

    - its binding is a ``const`` (the declarator's name, or a binder of its
      object or array pattern, with no default) whose value is a plain call
      (no ``?.``, no type arguments) of a name a value import from a package
      outside the checkout binds (``const intro = useSharedValue(0)``);
    - every argument of that call is a literal that names no module (a
      number, possibly negated, ``true``, ``false``, ``null``; never a
      string, which a loader package reads as a path) or an arrow or function
      expression whose every free name is such a package import, with no
      ``this``, ``arguments``, ``import``/``import.meta``, ``new.target`` or
      string in it;
    - every other use of the binding is the object of a member read
      (``intro.get()``, ``intro.set(…)``), or an argument, or an element of
      an array literal that is an argument, of a call of such a package
      import (``useEffect(fn, [intro])``): never returned, assigned, handed
      to a function of the checkout, or spelled anywhere else."""
    files = repo.scope_files()
    file = files.file(path)
    if file is None or repo.has_with(path):
        return False
    bound = file.binding_of(receiver)
    if bound is None:
        return False
    holder = bound.parent
    while holder is not None and holder.type in (
        "shorthand_property_identifier_pattern", "pair_pattern", "object_pattern", "array_pattern"
    ):
        holder = holder.parent
    if bound.type == "shorthand_property_identifier_pattern" or bound.parent is not None and bound.parent.type in (
        "object_pattern", "array_pattern", "pair_pattern"
    ):
        pass  # a binder of the declarator's own pattern
    elif bound.parent is None or bound.parent.type != "variable_declarator" or bound.parent.child_by_field_name("name") != bound:
        return False
    if holder is None or holder.type != "variable_declarator" or not _const_declarator(holder):
        return False
    pattern = holder.child_by_field_name("name")
    if pattern is None or not (pattern.start_byte <= bound.start_byte and bound.end_byte <= pattern.end_byte):
        return False
    if any(n.type in ("assignment_pattern", "object_assignment_pattern", "rest_pattern") for n in ts_syntax._walk(pattern)):
        return False
    value = holder.child_by_field_name("value")
    while value is not None and value.type == "parenthesized_expression" and value.named_children:
        value = value.named_children[0]
    if (
        value is None
        or value.type != "call_expression"
        or value.child_by_field_name("type_arguments") is not None
        or any(c.type == "?." for c in value.children)
    ):
        return False
    callee = value.child_by_field_name("function")
    if callee is None or callee.type != "identifier" or not _package_import(repo, file, callee):
        return False
    arguments = value.child_by_field_name("arguments")
    for argument in [c for c in arguments.named_children if c.type != "comment"] if arguments is not None else []:
        if not _inert_argument(repo, file, argument):
            return False
    name = _text(bound)
    for use in ts_syntax._walk(file.root):
        if use.type not in ("identifier", "shorthand_property_identifier") or _text(use) != name or use == bound:
            continue
        meant = file.binding_of(use)
        if use.type == "shorthand_property_identifier":
            if meant in (bound, None):
                return False  # `{ intro }`: the value handed on in an object
            continue
        if meant is None:
            return False  # a use this cannot tell from one of the binding
        if meant != bound:
            continue
        parent = use.parent
        if parent is not None and parent.type == "member_expression" and parent.child_by_field_name("object") == use:
            continue
        site = parent
        if site is not None and site.type == "array" and site.parent is not None and site.parent.type == "arguments":
            site = site.parent
        call = site.parent if site is not None and site.type == "arguments" else None
        called = call.child_by_field_name("function") if call is not None and call.type == "call_expression" else None
        if called is not None and called.type == "identifier" and _package_import(repo, file, called):
            continue
        return False
    return True


def _inert_argument(repo: "_Repo", file, argument: Node) -> bool:
    """A literal, or a function whose every free name is a package import
    (:func:`_package_made`)."""
    if argument.type in _PLAIN_LITERALS:
        return True
    if argument.type == "unary_expression":
        operand = argument.child_by_field_name("argument")
        operator = argument.child_by_field_name("operator")
        return operand is not None and operand.type == "number" and operator is not None and _text(operator) in ("-", "+")
    if argument.type not in ("arrow_function", "function_expression", "function"):
        return False
    for node in ts_syntax._walk(argument):
        if node.type in ("this", "import", "meta_property", "string", "template_string", "regex"):
            return False
        if node.type == "identifier" and _text(node) == "arguments":
            return False
        if node.type not in ("identifier", "shorthand_property_identifier"):
            continue
        bound = file.binding_of(node)
        if bound is not None and argument.start_byte <= bound.start_byte and bound.end_byte <= argument.end_byte:
            continue  # its own parameter or local
        if not _package_import(repo, file, node):
            return False
    return True


def _loaded_specifier(tree: Node, call: Node) -> str | None:
    """The literal specifier of ``require(spec)`` (the global ``require``)
    or ``import(spec)``, else None."""
    from flag_cleanup import cross_file_ts, ts_scope

    callee = call.child_by_field_name("function")
    arguments = call.child_by_field_name("arguments")
    args = [c for c in arguments.named_children if c.type != "comment"] if arguments is not None else []
    loads = callee is not None and (
        callee.type == "import" or (callee.type == "identifier" and _text(callee) == "require" and not ts_scope.bindings(tree, "require"))
    )
    return cross_file_ts._string_value(args[0]) if loads and len(args) == 1 else None


def _specifier_may_be(repo: "_Repo", path: str, spec: str, modules: frozenset[str]) -> bool:
    from flag_cleanup import cross_file_ts, ts_scope

    repo_dir = repo.scope_files().repo_dir
    target = ts_scope.resolve(path, spec, repo_dir)
    if target is None:
        return not cross_file_ts.package_outside(path, spec, repo_dir)
    resolved = str(Path(target).resolve())
    return resolved in modules or _exports_may_be(repo, resolved, modules)


def _exports_may_be(repo: "_Repo", module: str, modules: frozenset[str]) -> bool:
    """Whether another module's own exports object may be one of
    ``modules``': it assigns ``module.exports`` (or ``exports``) a whole
    value that is not fresh, anywhere in the file, or cannot be read."""
    tree = repo.tree(module)
    if tree is None:
        return True
    for node in ts_syntax._walk(tree):
        if node.type != "assignment_expression":
            continue
        left = node.child_by_field_name("left")
        if left is None or _text(left).replace(" ", "") not in ("module.exports", "exports"):
            continue
        value = node.child_by_field_name("right")
        while value is not None and value.type in _SEE_THROUGH:
            value = _unwrap_once(value)
        if value is None or value.type not in _FRESH_VALUES:
            return True
    return False


def _copied_onto(repo: "_Repo", modules: frozenset[str], accessor: str) -> tuple[str, int, str] | None:
    """Where a bulk copy, a setter or a computed write (:func:`_bulk_copy`)
    may put a property ``accessor`` onto the exports object of one of
    ``modules``, or None: anywhere in the scanned sources, and in the modules
    themselves (read here when the scan did not). It counts unless what it
    writes holds no member of that name (:func:`_carries`) or its every
    target is provably not such an object (:func:`_target_kind` is
    ``fresh``: a literal, ``new``, a base-class constructor's ``this``,
    another module's own exports). A target this cannot resolve (a
    parameter, a member, a global, a call, ``require.cache[…].exports``)
    counts: the module's exports object may have been handed to it. Kept
    per run."""
    cache = repo.__dict__.setdefault("_copied_onto", {})
    key = (modules, accessor)
    if key in cache:
        return cache[key]
    _load_module_copies(repo, modules)
    values = _module_values(repo, modules)
    found: tuple[str, int, str] | None = (*values.handed, "a call it is handed to") if values.handed is not None else None
    for path, tree, targets, sources in repo.bulk_copies if found is None else ():
        if sources is not None and not any(_carries(source, accessor) for source in sources):
            continue
        if targets is not None:
            kinds = [_method_target_kind(repo, path, tree, t, modules) for t in targets]
            if all(k == "fresh" for k in kinds):
                continue
            if values.escape is None and not any(
                k == "module" or _holds_module(values, path, t) for k, t in zip(kinds, targets) if k != "fresh"
            ):
                # Nothing hands the module on (:func:`_module_values`): a
                # target that is not one of its values is another object.
                continue
        node = targets[0] if targets else tree
        found = (_shown(repo, path), node.start_point[0] + 1, "a write that names no member")
        break
    cache[key] = found
    return found


def _proxied(new: Node) -> Node | None | bool:
    """What ``new C(…)`` sees through when ``C`` may be ``Proxy``: its first
    argument (None when it has none), or False when ``C`` is provably
    another constructor (a class or function the file declares or imports,
    or a global other than ``Proxy``). ``C`` held by a ``const`` is followed;
    a parameter, a ``let`` or a member may be ``Proxy``."""
    from flag_cleanup import ts_scope

    args = new.child_by_field_name("arguments")
    items = [c for c in args.named_children if c.type != "comment"] if args is not None else []
    first = items[0] if items else None
    if first is not None and first.type == "spread_element":
        first = None
    constructor = new.child_by_field_name("constructor")
    tree = new
    while tree.parent is not None:
        tree = tree.parent
    for _depth in range(6):
        while constructor is not None and constructor.type in _SEE_THROUGH:
            constructor = _unwrap_once(constructor)
        if constructor is None:
            return first
        if constructor.type in _FRESH_VALUES:
            return False
        if constructor.type != "identifier":
            return first  # `new globalThis.Proxy(…)`, `new (pick())(…)`
        name = _text(constructor)
        binders = ts_scope.bindings(tree, name)
        if not binders:
            return first if name == "Proxy" else False
        if len(binders) != 1:
            return first
        holder = binders[0].parent
        if ts_scope._in_import(binders[0]) or (holder is not None and holder.type in (
            "class_declaration", "function_declaration", "abstract_class_declaration", "generator_function_declaration"
        )):
            return False
        if holder is not None and holder.type == "variable_declarator" and _const_declarator(holder):
            constructor = holder.child_by_field_name("value")
            continue
        return first
    return first


#: Calls that return their first argument and write nothing that can be a function.
_RETURNS_FIRST = frozenset({"Object.freeze", "Object.seal", "Object.preventExtensions"})
#: Calls that only read what they are handed (``console.log(F)``).
_PURE_CALLEES = frozenset(
    {"console.log", "console.info", "console.warn", "console.error", "console.debug", "console.trace", "console.dir",
     "console.table", "JSON.stringify", "Object.keys", "Object.values", "Object.entries", "Object.getOwnPropertyNames",
     "Object.getOwnPropertySymbols", "Object.getOwnPropertyDescriptors", "Object.getPrototypeOf", "Object.isFrozen",
     "Object.isSealed", "Object.isExtensible", "Array.isArray", "String", "Boolean", "Number", "util.inspect"}
)


def _pure_callee(call: Node) -> str | None:
    """The name of ``call``'s callee when it is one of :data:`_PURE_CALLEES`
    or :data:`_RETURNS_FIRST` and its root is the global (``util``: the
    ``util`` module)."""
    from flag_cleanup import ts_scope

    callee = call.child_by_field_name("function") if call.type == "call_expression" else None
    if callee is None or callee.type not in ("identifier", "member_expression"):
        return None
    name = _callee_name(callee)
    if name not in _PURE_CALLEES and name not in _RETURNS_FIRST:
        return None
    root = name.split(".", 1)[0]
    if root == "util":
        tree = call
        while tree.parent is not None:
            tree = tree.parent
        for binder in ts_scope.bindings(tree, "util"):
            holder = binder
            while holder is not None and holder.type not in ("import_statement", "variable_declarator"):
                holder = holder.parent
            spec = None
            if holder is not None and holder.type == "import_statement":
                spec = _string_of(holder.child_by_field_name("source"))
            elif holder is not None:
                value = holder.child_by_field_name("value")
                spec = _loaded_specifier(tree, value) if value is not None and value.type == "call_expression" else None
            if spec not in ("util", "node:util"):
                return None
        return name
    return name if _free(call, root) else None


def _string_of(node: Node | None) -> str | None:
    """A string literal's value (an import's source), else None."""
    from flag_cleanup import cross_file_ts

    return cross_file_ts._string_value(node) if node is not None else None


def _returned_argument(call: Node) -> Node | None:
    """The argument a call returns as it is: a copier's or a definer's target
    (``Object.assign(F, s)``), or ``Object.freeze(F)``'s."""
    args = call.child_by_field_name("arguments")
    items = [c for c in args.named_children if c.type != "comment"] if args is not None else []
    if not items or items[0].type == "spread_element":
        return None
    if _pure_callee(call) in _RETURNS_FIRST:
        return items[0]
    copy = _bulk_copy(call)
    if copy is not None and copy[0] is not None and any(t.start_byte == items[0].start_byte for t in copy[0]):
        return items[0]
    return None


def _load_module_copies(repo: "_Repo", modules: frozenset[str]) -> None:
    """Add the bulk copies of ``modules`` the scan did not read (:func:`_bulk_copy`)."""
    scanned = {path for path, _tree, _targets, _sources in repo.bulk_copies}
    for module in sorted(modules):
        if module in scanned or module in repo.__dict__.setdefault("_copies_read", set()):
            continue
        repo._copies_read.add(module)
        tree = repo.tree(module)
        if tree is None:
            continue
        for node in ts_syntax._walk(tree):
            if node.type in _COPY_NODES:
                copy = _bulk_copy(node)
                if copy is not None:
                    repo.bulk_copies.append((module, tree, *copy))


@dataclass(frozen=True)
class _ModuleValues:
    """Where the module objects of a set of modules appear as values (:func:`_module_values`)."""

    #: The spans ``(path, start, end)`` of every expression that may be one.
    spans: frozenset[tuple[str, int, int]]
    #: Where one may be handed on to code this does not follow (stored,
    #: returned, exported, assigned, loaded by a computed specifier), or None.
    escape: tuple[str, int] | None
    #: Where one is handed to a call (or ``new``) that may write it, or None.
    handed: tuple[str, int] | None
    #: Where one is PROVABLY handed on (:func:`_provably_handed`): an
    #: argument itself, or in an array, a spread, a tagged template or a
    #: default parameter; ``import()`` of it; any use outside the whitelist in
    #: the module's own files (but a top-level ``module.exports = …``); a
    #: ``this`` handed on in a function the module can call it through; a
    #: component file holding it. None when there is none. The exact member
    #: read's accepted residue (:func:`_exact_member_hazard`) never covers these.
    provable: tuple[str, int] | None = None
    #: The member chains a module value is assigned to (``global.flags``,
    #: ``F.self``), spelled without spaces: a write or a handing through one
    #: reaches the module.
    stored: frozenset[str] = frozenset()
    #: The spans of values that ARE a module value: loaded by a specifier that
    #: resolves to one of the modules, or the module's own ``exports``, and
    #: what holds them (not a bare specifier that only may name one).
    certain: frozenset[tuple[str, int, int]] = frozenset()
    #: How many escapes were found, and how many of them are a computed index
    #: of a module value called at once (``m[name](…)``), which writes nothing
    #: and moves no module object (:func:`_exports_fixed`).
    escapes: int = 0
    called_indexes: int = 0


#: Globals that load modules by a name this cannot read.
_LOADER_GLOBALS = frozenset(
    {"__webpack_require__", "__non_webpack_require__", "__webpack_modules__", "define", "requirejs", "System"}
)
#: The free names :func:`_values_in` judges at every mention.
_VALUE_SPELLINGS = frozenset({"require", "module", "exports", "arguments", "process"}) | _LOADER_GLOBALS
#: Members of the free ``module`` that hand no module object on.
_MODULE_FIELDS = frozenset({"hot", "id", "filename", "loaded", "paths"})
#: Members of the global object that load a module by a name.
_GLOBAL_LOADERS = frozenset({"process", "require", "module"})
#: Packages whose API loads modules by a name (``createRequire``, ``Module._load``).
_LOADER_PACKAGES = frozenset({"module", "node:module"})


def _holds_module(values: _ModuleValues, path: str, target: Node) -> bool:
    """Whether a write target in ``path`` may be a module object although
    :func:`_target_kind` cannot say so, when nothing hands one on: its object
    chain (through ``const`` aliases) starts at a ``this`` that is not a
    fresh instance, which a call through the module (``F.m()``, a getter)
    makes the module while any value of it exists. A module value itself is
    never a write target then: writing through one is an escape
    (:func:`_module_use`)."""
    if not values.spans:
        return False
    node: Node | None = target
    for _depth in range(8):
        while node is not None and node.type in _SEE_THROUGH:
            node = _unwrap_once(node)
        if node is None:
            return True
        if node.type in ("member_expression", "subscript_expression"):
            node = node.child_by_field_name("object")
            continue
        if node.type == "this":
            return not _fresh_this(node)
        if node.type == "identifier":
            from flag_cleanup import ts_scope

            tree = node
            while tree.parent is not None:
                tree = tree.parent
            binders = ts_scope.bindings(tree, _text(node))
            holder = binders[0].parent if len(binders) == 1 else None
            if holder is not None and holder.type == "variable_declarator" and _const_declarator(holder) and holder.child_by_field_name("name") == binders[0]:
                node = holder.child_by_field_name("value")
                continue
        return False
    return True


def _exports_fixed(repo: "_Repo", path: str) -> bool:
    """Whether no code can replace what a module of the checkout exports, so
    a proof made from an exported binding's declaration holds for whoever
    reads it. Emitted as CommonJS (tsc's ``module: commonjs`` or its default
    for older targets, Babel, ts-jest), an exported binding is a property of
    the module's ``exports`` object: importers read it there each time, and
    tsc rewrites the module's own reference to it as ``exports.name``, and a
    write to a named import (``useBase = f``) as one to that object.

    It holds when the module is provably an ES module: its file or package
    says so (``ts_table_importers._esm_module``), the ``tsconfig.json``
    over it does not compile it to CommonJS, AMD, UMD or System
    (:func:`_emits_esm`), and nothing in the checkout may compile it so
    (:func:`_commonjs_anywhere`); its namespace cannot be written. Otherwise
    every use of its module object must only read it:

    - every value of it (:func:`_module_values`) is read by a fixed name or
      a computed index called at once (``m[name]()``); none escapes, is
      handed to a call or stored, and no member of one is written
      (``m.useBase = …``, ``m.useBase ??= …``, ``exports.useBase = …`` in
      the module itself);
    - no scanned file writes a binding it imports from the module (by name,
      as a namespace or a default; assigned, updated, destructured into,
      a ``for … of`` head), and a default import of it, which an ES module
      reading a CommonJS one gets as the whole object, is only called or
      read by a fixed name (:func:`_import_hazard`);
    - no scanned file may run a string as code (:func:`_code_from_strings`:
      ``eval``, ``Function``, Node's ``vm``, the global object used other
      than by a fixed member): the string may ``require`` the module and
      write it;
    - no function of the module, or of a module it re-exports from, writes
      ``this.<name>`` for a ``name`` it exports, or a computed member of
      ``this`` (``m.f()`` runs ``f`` with the module as ``this``); only a
      class constructor compiled as a class (a ``target`` of ES2015 or
      later) cannot be called that way (:func:`_this_hazard`).

    Kept per run."""
    from flag_cleanup.ts_table_importers import _esm_module

    key = str(Path(path).resolve())
    cache = repo.__dict__.setdefault("_exports_fixed", {})
    if key in cache:
        return cache[key]
    cache[key] = False  # a cycle back here is judged by the first visit
    if _esm_module(key) and _emits_esm(repo, key) and not _commonjs_anywhere(repo):
        cache[key] = True
        return True
    values = _module_values(repo, frozenset({key}))
    ok = values.handed is None and not values.stored and values.escapes == values.called_indexes
    if ok:
        for where, start, end in sorted(values.spans):
            tree = repo.tree(where)
            node = tree.descendant_for_byte_range(start, end) if tree is not None else None
            if node is None or _module_member_written(node):
                ok = False
                break
    ok = ok and not _code_from_strings(repo) and not _import_hazard(repo, key) and not _this_hazard(repo, key)
    cache[key] = ok
    return ok


#: ``target`` values that compile a class as a class (not a callable function).
_CLASS_TARGETS = re.compile(r"(?i)^(?:es6|es20\d\d|esnext)$")
#: ``module`` values that compile an ES module's exports onto an object other code holds.
_OBJECT_MODULES = frozenset({"commonjs", "amd", "umd", "system", "none"})


def _emit_settings(repo: "_Repo", path: str) -> tuple[bool, object, object] | None:
    """``(found, module, target)`` in force in the nearest ``tsconfig.json``
    over ``path``, through its ``extends`` chain: ``(False, None, None)``
    with no config, None when one cannot be read. Kept per folder."""
    from flag_cleanup import cross_file_ts

    cache = repo.__dict__.setdefault("_emit_settings", {})
    folder = Path(path).parent
    if folder in cache:
        return cache[folder]
    stop = cross_file_ts._stop_for(str(getattr(repo, "root", folder)))
    current, config = folder, None
    while True:
        if (current / "tsconfig.json").is_file():
            config = current / "tsconfig.json"
            break
        if current == stop or current.parent == current:
            break
        current = current.parent
    found: tuple[bool, object, object] | None = (False, None, None)
    if config is not None:
        try:
            chain = cross_file_ts._inheriting(config, stop, (), False)
            module, _at = cross_file_ts._in_force(chain, "module", None)
            target, _at = cross_file_ts._in_force(chain, "target", None)
            found = (True, module, target)
        except (cross_file_ts._Unknown, OSError, UnicodeDecodeError, ValueError, RuntimeError):
            found = None
    cache[folder] = found
    return found


def _native_classes(repo: "_Repo", path: str) -> bool:
    """Whether the compiler over ``path`` keeps a class a class: a
    ``tsconfig.json`` whose ``target`` is ES2015 or later. Its default (and
    no config: a build that is not ``tsc`` may target anything) is ES5, where
    a class is a plain function another module can call with any ``this``."""
    settings = _emit_settings(repo, path)
    return settings is not None and settings[0] and isinstance(settings[2], str) and _CLASS_TARGETS.match(settings[2]) is not None


def _emits_esm(repo: "_Repo", path: str) -> bool:
    """Whether the ``tsconfig.json`` over ``path`` keeps an ES module an ES
    module: its ``module`` is none of CommonJS, AMD, UMD, System or None,
    or, unset, its ``target`` is ES2015 or later (the compiler's default
    ``module`` is CommonJS under ES5). With no config, the file's own format
    (``.mts``, ``"type": "module"``) decides; one that cannot be read keeps
    nothing."""
    settings = _emit_settings(repo, path)
    if settings is None:
        return False
    found, module, target = settings
    if not found:
        return True
    if isinstance(module, str):
        return module.lower() not in _OBJECT_MODULES
    return module is None and isinstance(target, str) and _CLASS_TARGETS.match(target) is not None


#: Members of the global object that hand on a way to run a string as code
#: or to load a module by a name; read by any of these, by a computed key,
#: or held whole, the global object is a hazard (:func:`_global_object_read`).
_GLOBAL_HAZARDS = frozenset({"eval", "Function", "process", "require", "module", "constructor", "__proto__"})
#: Strings whose mere presence may lead to running a string as code:
#: ``constructor`` (``Reflect.get(fn, 'constructor')`` and every other way of
#: reading a function's own is ``Function``).
_STRING_HAZARDS = frozenset({"constructor"})
#: Node's built-in modules loadable by a bare name (newer ones load only as
#: ``node:<name>``, which every ``node:`` string is read as).
_NODE_BUILTINS = frozenset({
    "assert", "async_hooks", "buffer", "child_process", "cluster", "console", "constants", "crypto", "dgram",
    "diagnostics_channel", "dns", "domain", "events", "fs", "http", "http2", "https", "inspector", "module", "net",
    "os", "path", "perf_hooks", "process", "punycode", "querystring", "readline", "repl", "stream",
    "string_decoder", "sys", "timers", "tls", "trace_events", "tty", "url", "util", "v8", "vm", "wasi",
    "worker_threads", "zlib",
})
#: Built-in modules that neither run a string as code nor reach the module
#: system or another context's globals. A string naming any other built-in
#: (``vm``, ``inspector``, ``repl``, ``module``, ``worker_threads``,
#: ``child_process``, ``process``, ``v8``, ``wasi``, ``async_hooks``, one
#: added later) may load one that does.
_INERT_BUILTINS = frozenset({
    "assert", "assert/strict", "buffer", "console", "constants", "crypto", "dgram", "dns", "dns/promises", "domain",
    "events", "fs", "fs/promises", "http", "http2", "https", "net", "os", "path", "path/posix", "path/win32",
    "perf_hooks", "punycode", "querystring", "readline", "readline/promises", "stream", "stream/consumers",
    "stream/promises", "stream/web", "string_decoder", "sys", "timers", "timers/promises", "tls", "tty", "url",
    "util", "util/types", "zlib",
})
#: Node's ``process`` module, which ``import``/``require`` hand out as the global.
_PROCESS_MODULES = frozenset({"process", "node:process"})
#: ``process`` members that load no module and run no string
#: (``process.mainModule``, ``process.getBuiltinModule``, ``process.binding``
#: and the rest do, or may).
#: The listener methods of ``process``: each returns ``process`` and calls
#: its listener with ``process`` as ``this``, so one is used only as a
#: statement whose result is dropped, with listeners that cannot see their
#: ``this`` (:func:`_process_field_used`).
_PROCESS_LISTENERS = frozenset({
    "on", "once", "addListener", "prependListener", "prependOnceListener", "off", "removeListener",
})
_PROCESS_FIELDS = frozenset({
    "env", "argv", "platform", "cwd", "exit", "version", "versions", "nextTick", "stdin", "stdout", "stderr",
    "hrtime", "memoryUsage", "pid", "exitCode", "arch",
}) | _PROCESS_LISTENERS


def _held_member(node: Node) -> Node | None:
    """The member expression ``node`` (through parentheses and type
    assertions) is the object of, or None."""
    current = node
    while current.parent is not None and current.parent.type in _SEE_THROUGH:
        current = current.parent
    member = current.parent
    if member is None or member.type not in ("member_expression", "subscript_expression"):
        return None
    return member if member.child_by_field_name("object") == current else None


def _global_object_read(node: Node, denied: frozenset[str] = _GLOBAL_HAZARDS) -> bool:
    """Whether a mention of the free global object ``node`` (``globalThis``,
    ``window``, ``self``, ``global``) only reads a member by a fixed name
    outside ``denied``, or is under ``typeof``. Anything else (a computed
    key, an alias, an argument, ``Reflect.get(globalThis, …)``) may reach
    any of its members."""
    if _under_typeof(node):
        return True
    member = _held_member(node)
    if member is None:
        return False
    key = _fixed_key(member)
    raw = member.child_by_field_name("property") or member.child_by_field_name("index")
    return key is not None and key not in denied and (raw is None or "\\" not in _text(raw))


def _process_read(node: Node) -> bool:
    """Whether a mention of the free ``process`` only reads a member of
    :data:`_PROCESS_FIELDS` by a fixed name, or is under ``typeof``."""
    if _under_typeof(node):
        return True
    member = _held_member(node)
    if member is None:
        return False
    field = _fixed_key(member)
    return field in _PROCESS_FIELDS and _process_field_used(member, field)


def _process_field_used(expression: Node, field: str | None) -> bool:
    """Whether ``expression``, a read of ``process``'s ``field``, is used as
    that field may be: any way, but one of :data:`_PROCESS_LISTENERS` only
    called as a statement whose result (``process``) is dropped, each
    listener an arrow or a function that never names ``this`` or
    ``arguments`` (a listener is called with ``process`` as ``this``), or
    under ``typeof``."""
    if field not in _PROCESS_FIELDS:
        return False
    if field not in _PROCESS_LISTENERS or _under_typeof(expression):
        return True
    current = expression
    while current.parent is not None and current.parent.type in _SEE_THROUGH:
        current = current.parent
    call = current.parent
    if call is None or call.type != "call_expression" or call.child_by_field_name("function") != current:
        return False
    if call.parent is None or call.parent.type != "expression_statement":
        return False
    arguments = call.child_by_field_name("arguments")
    return arguments is not None and all(
        _listener_blind(argument) for argument in arguments.named_children if argument.type != "comment"
    )


#: Parents of an identifier that binds it some way other than a function
#: declaration or a ``const`` declarator.
_OTHER_BINDERS = frozenset({
    "formal_parameters", "required_parameter", "optional_parameter", "rest_pattern", "array_pattern",
    "object_pattern", "pair_pattern", "assignment_pattern", "object_assignment_pattern", "import_specifier",
    "import_clause", "namespace_import", "import_require_clause", "catch_clause", "class_declaration", "class",
})


def _listener_blind(value: Node) -> bool:
    """Whether a value handed to a listener method of ``process`` cannot see
    the ``this`` it is called with: anything not a function but a name
    (``'exit'``, ``1``), an arrow, a function that never names ``this`` or
    ``arguments``, or a name of the file bound only by a function
    declaration or a ``const`` of one of those."""
    while value.type in _SEE_THROUGH and value.named_children:
        value = value.named_children[0]
    if value.type == "arrow_function":
        return True
    if value.type in ("function_expression", "function", "generator_function"):
        return not any(
            n.type == "this" or (n.type == "identifier" and _text(n) == "arguments") for n in ts_syntax._walk(value)
        )
    if value.type in ("string", "number", "template_string"):
        return True
    if value.type != "identifier":
        return False
    root = value
    while root.parent is not None:
        root = root.parent
    name = _text(value)
    bound: list[Node] = []
    for node in ts_syntax._walk(root):
        if node.type == "identifier" and _text(node) == name and node.parent is not None:
            holder = node.parent
            if holder.type in _OTHER_BINDERS:
                return False  # a parameter, an import, a pattern: another binding of the name
            if holder.type in ("assignment_expression", "augmented_assignment_expression") and holder.child_by_field_name("left") == node:
                return False  # rebound
            if holder.type in ("update_expression",):
                return False
        if node.type in ("function_declaration", "generator_function_declaration"):
            named = node.child_by_field_name("name")
            if named is not None and _text(named) == name:
                bound.append(node)
        elif node.type == "variable_declarator":
            named = node.child_by_field_name("name")
            if named is not None and named.type == "identifier" and _text(named) == name:
                declaration = node.parent
                held = node.child_by_field_name("value")
                if declaration is None or not _text(declaration).startswith("const") or held is None:
                    return False
                bound.append(held)
    if len(bound) != 1:
        return False
    function = bound[0]
    if function.type in ("function_declaration", "generator_function_declaration"):
        return not any(
            n.type == "this" or (n.type == "identifier" and _text(n) == "arguments") for n in ts_syntax._walk(function)
        )
    return function.type != "identifier" and _listener_blind(function)


def _field_binding_read(binding: Node, field: str) -> bool:
    """Whether every mention of the name ``binding`` binds, a field of
    ``process`` imported or destructured by name, is used as
    :func:`_process_field_used` allows."""
    return _mentions_all(binding, lambda node: _process_field_used(node, field))


#: Babel config files (``package.json`` ``babel`` is read beside them): any of
#: them may compile a class field as an assignment.
_BABEL_CONFIG = re.compile(r"^(?:babel\.config\.[cm]?[jt]s|babel\.config\.json|\.babelrc(?:\.[cm]?[jt]s|\.json)?)$")
#: Jest config files (``package.json`` ``jest`` is read beside them).
_JEST_CONFIG = re.compile(r"^jest\.config(?:\.[\w-]+)*\.(?:[cm]?[jt]s|json)$")


def _commonjs_anywhere(repo: "_Repo") -> bool:
    """Whether any build or test tool of the checkout may compile an ES
    module to CommonJS, where its exports become an object other code can
    write: a ``tsconfig*.json`` anywhere (outside ``node_modules``) whose
    ``module``, through its ``extends`` chain, is CommonJS, AMD, UMD, System
    or None, or unset under a ``target`` before ES2015, or that cannot be
    read (a config compiles whatever its root files import, from any
    folder); any Babel config (``babel.config.*``, ``.babelrc*``, a
    ``package.json`` ``babel`` field: a preset may add the CommonJS
    transform for some caller); and any Jest config (``jest.config.*``, a
    ``package.json`` ``jest`` field, a script running ``jest``) that does
    not set ``extensionsToTreatAsEsm``, or names ``ts-jest`` without
    ``useESM``: Jest's transforms compile to CommonJS otherwise. Kept per
    run."""
    from flag_cleanup import cross_file_ts, ts_workspace

    found = repo.__dict__.get("_commonjs_anywhere")
    if found is not None:
        return found
    stop = Path(cross_file_ts._stop_for(str(repo.root))).resolve()
    try:
        files = ts_workspace._checkout(stop).files
    except (OSError, RuntimeError, ValueError):
        repo.__dict__["_commonjs_anywhere"] = True
        return True

    def jest_commonjs(text: str) -> bool:
        if "extensionsToTreatAsEsm" not in text:
            return True
        return "ts-jest" in text and "useESM" not in text

    def jest_config_commonjs(config: object) -> bool:
        """A Jest config read as JSON: ESM mode only by a non-empty
        top-level ``extensionsToTreatAsEsm``, and a ``ts-jest`` named
        anywhere needs a ``useESM: true`` option somewhere."""
        if not isinstance(config, dict):
            return True
        extensions = config.get("extensionsToTreatAsEsm")
        if not isinstance(extensions, list) or not extensions:
            return True
        strings: list[str] = []
        use_esm = False
        pending: list[object] = [config]
        while pending:
            item = pending.pop()
            if isinstance(item, dict):
                use_esm = use_esm or item.get("useESM") is True
                pending += list(item.values())
            elif isinstance(item, list):
                pending += item
            elif isinstance(item, str):
                strings.append(item)
        return any("ts-jest" in string for string in strings) and not use_esm

    found = False
    for file in files:
        name = file.name
        if "node_modules" in file.parts:
            continue
        if name.startswith("tsconfig") and name.endswith(".json"):
            try:
                chain = cross_file_ts._inheriting(file, stop, (), False)
                module, _at = cross_file_ts._in_force(chain, "module", None)
                target, _at = cross_file_ts._in_force(chain, "target", None)
            except (cross_file_ts._Unknown, OSError, UnicodeDecodeError, ValueError, RuntimeError):
                found = True
                break
            if isinstance(module, str):
                if module.lower() in _OBJECT_MODULES:
                    found = True
                    break
            elif not (isinstance(target, str) and _CLASS_TARGETS.match(target)):
                found = True
                break
        elif _BABEL_CONFIG.match(name):
            found = True
            break
        elif _JEST_CONFIG.match(name):
            try:
                text = file.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                text = ""
            if name.endswith(".json"):
                try:
                    commonjs = jest_config_commonjs(json.loads(text))
                except ValueError:
                    commonjs = True
            else:
                commonjs = jest_commonjs(text)
            if commonjs:
                found = True
                break
        elif name == "package.json":
            try:
                data = json.loads(file.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, ValueError):
                found = True
                break
            if not isinstance(data, dict):
                continue
            if "babel" in data:
                found = True
                break
            scripts = data.get("scripts")
            runs_jest = isinstance(scripts, dict) and any(
                isinstance(c, str) and re.search(r"(?<![\w@/-])jest\b", c) for c in scripts.values()
            )
            if "jest" in data:
                if jest_config_commonjs(data["jest"]):
                    found = True
                    break
            elif runs_jest and not any(_JEST_CONFIG.match(f.name) for f in file.parent.iterdir()):
                found = True  # Jest's defaults: babel-jest, CommonJS
                break
    repo.__dict__["_commonjs_anywhere"] = found
    return found


def _process_binding_read(binding: Node) -> bool:
    """Whether every mention of the name ``binding`` binds (an import or a
    ``const`` of Node's ``process`` module) only reads a member of
    :data:`_PROCESS_FIELDS` (:func:`_process_read`). Any mention of the
    name in the file counts, whatever it binds there, and one in an object
    shorthand (``{ process }``) hands it on."""
    return _mentions_all(binding, _process_read)


def _mentions_all(binding: Node, judged) -> bool:
    """Whether ``judged`` holds of every other mention of the name
    ``binding`` binds in its file (whatever it binds there); a mention in an
    object shorthand (``{ process }``) hands it on."""
    root = binding
    while root.parent is not None:
        root = root.parent
    name = _text(binding)
    for node in ts_syntax._walk(root):
        if node.type == "shorthand_property_identifier" and _text(node) == name:
            return False
        if node.type != "identifier" or _text(node) != name or _in_type(node):
            continue
        if node.start_byte == binding.start_byte and node.end_byte == binding.end_byte:
            continue
        if not judged(node):
            return False
    return True


def _process_module_read(call: Node) -> bool:
    """Whether the value of ``require('process')`` (``call``) only reads a
    member of :data:`_PROCESS_FIELDS`: at once (``require('process').env``),
    through a ``const`` name every mention of which does
    (:func:`_process_binding_read`), or destructured into those fields
    alone."""
    if _process_read(call):
        return True
    current = call
    while current.parent is not None and current.parent.type in _SEE_THROUGH:
        current = current.parent
    declarator = current.parent
    if declarator is None or declarator.type != "variable_declarator" or declarator.child_by_field_name("value") != current:
        return False
    declaration = declarator.parent
    if declaration is None or declaration.type != "lexical_declaration" or not _text(declaration).startswith("const"):
        return False
    bound = declarator.child_by_field_name("name")
    if bound is None:
        return False
    if bound.type == "identifier":
        return _process_binding_read(bound)
    if bound.type != "object_pattern":
        return False
    for part in bound.named_children:
        if part.type == "shorthand_property_identifier_pattern":
            if _text(part) not in _PROCESS_FIELDS or not _field_binding_read(part, _text(part)):
                return False
        elif part.type == "pair_pattern":
            key = part.child_by_field_name("key")
            value = part.child_by_field_name("value")
            if key is None or key.type != "property_identifier" or _text(key) not in _PROCESS_FIELDS:
                return False
            if value is None or value.type != "identifier" or not _field_binding_read(value, _text(key)):
                return False
        elif part.type != "comment":
            return False
    return True


def _process_import_read(statement: Node) -> bool:
    """Whether an ``import`` of Node's ``process`` module only reads members
    of :data:`_PROCESS_FIELDS`: each named import is one of them, and a
    default or namespace binding is read only that way
    (:func:`_process_binding_read`)."""
    for part in statement.named_children:
        if part.type == "import_require_clause":
            bound = next((c for c in part.named_children if c.type == "identifier"), None)
            if bound is None or not _process_binding_read(bound):
                return False
        if part.type != "import_clause":
            continue
        for clause in part.named_children:
            if clause.type == "identifier":
                if not _process_binding_read(clause):
                    return False
            elif clause.type == "namespace_import":
                bound = next((c for c in clause.named_children if c.type == "identifier"), None)
                if bound is None or not _process_binding_read(bound):
                    return False
            elif clause.type == "named_imports":
                for item in clause.named_children:
                    if item.type != "import_specifier" or any(c.type == "type" for c in item.children):
                        continue
                    imported = item.child_by_field_name("name")
                    if imported is None or _text(imported).strip("'\"") not in _PROCESS_FIELDS:
                        return False
                    local = item.child_by_field_name("alias") or imported
                    if local.type != "identifier" or not _field_binding_read(local, _text(imported)):
                        return False
    return True


def _names_builtin(value: str) -> bool:
    """Whether a string may name one of Node's built-in modules."""
    return value.startswith("node:") or value.split("/", 1)[0] in _NODE_BUILTINS


#: Callees, by their last name, that load or resolve a module named by their
#: first argument (``require``, ``require.resolve``, ``module.require``,
#: ``process.getBuiltinModule``).
_LOADER_CALLEES = frozenset({"require", "resolve", "getBuiltinModule"})


def _loader_position(string: Node) -> bool:
    """Whether a string sits where a module loader reads it: the source of
    an ``import`` or ``export … from``, ``import x = require(…)``, or the
    first argument of ``import(…)``, a call of a name or member in
    :data:`_LOADER_CALLEES`, or a call of a call (``createRequire(…)(…)``).

    A string anywhere else names no module: it loads one only by reaching
    one of these calls as a value, not a literal, and every load by a value
    is already a loader escape (:func:`_values_in`: ``require(name)``,
    ``import(name)``, ``process.getBuiltinModule``, ``createRequire``,
    ``module.require``, the global object's loaders)."""
    parent = string.parent
    if parent is None:
        return False
    if parent.type in ("import_statement", "export_statement") and parent.child_by_field_name("source") == string:
        return True
    if parent.type == "import_require_clause":
        return True
    if parent.type != "arguments":
        return False
    first = next((c for c in parent.named_children if c.type != "comment"), None)
    call = parent.parent
    if first != string or call is None or call.type != "call_expression":
        return False
    callee = call.child_by_field_name("function")
    while callee is not None and callee.type in _SEE_THROUGH and callee.named_children:
        callee = callee.named_children[0]
    if callee is None:
        return False
    if callee.type in ("import", "call_expression"):
        return True
    if callee.type == "identifier":
        return _text(callee) in _LOADER_CALLEES
    if callee.type == "member_expression":
        prop = callee.child_by_field_name("property")
        return prop is not None and _text(prop) in _LOADER_CALLEES
    return False


def _key_position(string: Node) -> bool:
    """Whether a string sits where it may be used as a property key: a call
    or ``new`` argument (``Reflect.get(fn, 'constructor')``), a computed
    member index, or an object or destructuring key; not a comparison
    operand or a ``case`` label."""
    parent = string.parent
    if parent is None:
        return False
    if parent.type in ("arguments", "computed_property_name"):
        return True
    if parent.type == "subscript_expression":
        return parent.child_by_field_name("index") == string
    if parent.type in ("pair", "pair_pattern"):
        return parent.child_by_field_name("key") == string
    return False


def _judged_process_specifier(string: Node) -> bool:
    """Whether a string naming Node's ``process`` module is the source of a
    static ``import`` (``import … from``, ``import p = require(…)``) or the
    sole argument of a plain ``require(…)``, and what it binds is read only
    as :func:`_process_import_read` / :func:`_process_module_read` allow.
    A re-export, ``import(…)`` or any other place is not judged."""
    parent = string.parent
    if parent is None:
        return False
    if parent.type == "import_statement" and parent.child_by_field_name("source") == string:
        return any(c.type == "type" for c in parent.children) or _process_import_read(parent)
    if parent.type == "import_require_clause" and parent.parent is not None and parent.parent.type == "import_statement":
        return _process_import_read(parent.parent)
    if parent.type == "arguments" and [c for c in parent.named_children if c.type != "comment"] == [string]:
        call = parent.parent
        if call is not None and call.type == "call_expression":
            callee = call.child_by_field_name("function")
            if callee is not None and callee.type == "identifier" and _text(callee) == "require":
                return _process_module_read(call)
    return False


def _code_from_strings(repo: "_Repo") -> bool:
    """Whether any scanned file may run a string as code: a use
    :func:`_evaluates_code` names, a string naming one of Node's built-in
    modules outside :data:`_INERT_BUILTINS` (``'vm'``, ``'node:inspector'``,
    whatever loads it; ``process`` only as the judged source of a static
    import or ``require``, :func:`_judged_process_specifier`), a string
    ``'constructor'`` or a ``constructor`` destructuring key (a function's
    ``constructor`` is ``Function``), or the global
    object used other than to read a member by a fixed name that is not
    ``eval``, ``Function``, ``process``, ``require``, ``module``,
    ``constructor`` or ``__proto__`` (:func:`_global_object_read`): a
    computed key, an alias (``const g = globalThis``) or a hand-off
    (``Reflect.get(globalThis, k)``) may reach ``eval``. Kept per run."""
    found = repo.__dict__.get("_code_from_strings")
    if found is None:
        found = any(_runs_strings(tree) for _path, tree in getattr(repo, "sources", ()))
        repo.__dict__["_code_from_strings"] = found
    return found


def _runs_strings(tree: Node) -> bool:
    """:func:`_code_from_strings` for one file."""
    for node in ts_syntax._walk(tree):
        kind = node.type
        if kind in _COPY_NODES and _evaluates_code(node):
            return True
        if kind in ("string", "template_string"):
            value = _decoded_string(node)
            if value is not None:
                if value in _STRING_HAZARDS and _key_position(node):
                    return True  # `getOwnPropertyDescriptor(proto, 'constructor')`
                if _names_builtin(value) and value.removeprefix("node:") not in _INERT_BUILTINS and _loader_position(node):
                    if not (value in _PROCESS_MODULES and _judged_process_specifier(node)):
                        return True  # `require('vm')`, `import('process')`, `export * from 'process'`
        if kind == "shorthand_property_identifier_pattern" and _text(node) == "constructor":
            return True  # `const { constructor } = () => {}`: `Function`
        if kind == "pair_pattern":
            key = node.child_by_field_name("key")
            if key is not None and key.type == "property_identifier" and _text(key) == "constructor":
                return True
        if (
            kind == "identifier"
            and _text(node) in _GLOBAL_OBJECTS
            and not _in_type(node)
            and _free_at(node, _text(node))
            and not _global_object_read(node)
        ):
            return True
    return False


def _import_hazard(repo: "_Repo", module: str) -> bool:
    """Whether a scanned file writes a binding it imports from ``module`` (a
    named, namespace or default import; under CommonJS emit a named import
    is read and written on the module object), or uses a default import of
    it other than by calling it or reading a member of it by a fixed name
    (an ES module importing a CommonJS one gets the whole object as its
    default). Any write of the name in that file counts, whatever it binds
    there. An import counts when it resolves to ``module`` or when its
    specifier may name it (:func:`_names_module`: one a bundler, compiler or
    Babel alias may map there, or one that resolves to nothing)."""
    from flag_cleanup import ts_scope
    from flag_cleanup.ts_table_importers import _written

    repo_dir = repo.scope_files().repo_dir
    for path, tree in getattr(repo, "sources", ()):
        if str(Path(path).resolve()) == module:
            continue
        locals_: list[str] = []
        defaults: list[str] = []
        for statement in ts_syntax._walk(tree):
            if statement.type != "import_statement" or any(c.type == "type" for c in statement.children):
                continue
            source = statement.child_by_field_name("source")
            spec = _decoded_string(source) if source is not None else None
            target = ts_scope.resolve(path, spec, repo_dir) if spec else None
            if not (target is not None and str(Path(target).resolve()) == module) and not (
                spec and _names_module(repo, path, spec, frozenset({module}))
            ):
                continue  # names another module, as far as any resolver can tell
            clause = next((c for c in statement.named_children if c.type == "import_clause"), None)
            if clause is None:
                continue
            for part in clause.named_children:
                if part.type == "identifier":
                    defaults.append(_text(part))
                elif part.type == "namespace_import":
                    locals_ += [_text(n) for n in part.named_children if n.type == "identifier"]
                elif part.type == "named_imports":
                    for spec_node in part.named_children:
                        if spec_node.type != "import_specifier" or any(c.type == "type" for c in spec_node.children):
                            continue
                        bound = spec_node.child_by_field_name("alias") or spec_node.child_by_field_name("name")
                        if bound is not None:
                            locals_.append(_text(bound))
        if not locals_ and not defaults:
            continue
        names = set(locals_) | set(defaults)
        for node in ts_syntax._walk(tree):
            if node.type in ("identifier", "shorthand_property_identifier_pattern") and _text(node) in names and _written(node):
                return True
            if node.type == "identifier" and _text(node) in defaults and not _in_type(node) and not _default_import_read(node):
                return True
    return False


def _default_import_read(use: Node) -> bool:
    """Whether a mention of a default import binding only calls it, reads a
    member of it by a fixed name (not written, not optional), or is the
    binding itself in its import."""
    parent = use.parent
    if parent is None:
        return False
    if parent.type == "import_clause":
        return True
    current = use
    while current.parent is not None and current.parent.type in _SEE_THROUGH:
        current = current.parent
    holder = current.parent
    if holder is not None and holder.type == "call_expression" and holder.child_by_field_name("function") == current:
        return True
    verdict, _where = _module_use(use)
    return verdict == "safe" and not _module_member_written(use) and holder is not None and holder.type == "member_expression"


def _this_hazard(repo: "_Repo", module: str) -> bool:
    """Whether a function of ``module``, or of a module it re-exports from,
    may write an export of ``module`` through ``this`` (:func:`_exports_fixed`):
    ``this.<name>`` written for a ``name`` the module exports, or a
    computed member of ``this`` written. An export list this cannot read
    (``export * from`` a package) counts every such write."""
    written, computed = _this_writes(repo, module, set())
    if computed:
        return True
    if not written:
        return False
    exported = _export_names(repo, module, set())
    return exported is None or bool(written & exported)


def _this_writes(repo: "_Repo", path: str, seen: set[str]) -> tuple[set[str], bool]:
    """The names ``this.<name>`` is written under in ``path`` and the
    modules it re-exports from, and whether a computed member of ``this``
    is written, or a re-export source cannot be followed (a package, an
    unresolved path), or a file cannot be read. A class constructor's own
    ``this`` counts only where classes compile to functions
    (:func:`_native_classes`)."""
    from flag_cleanup import ts_scope
    from flag_cleanup.ts_table_importers import _written

    names: set[str] = set()
    if path in seen:
        return names, False
    seen.add(path)
    tree = repo.tree(path)
    if tree is None:
        return names, True
    for node in ts_syntax._walk(tree):
        if node.type == "this" and node.parent is not None and node.parent.type in ("member_expression", "subscript_expression"):
            member = node.parent
            if member.child_by_field_name("object") != node or not _written(member):
                continue
            if _constructor(_enclosing_plain_function(node)) and _native_classes(repo, path):
                continue
            key = _fixed_key(member)
            if key is None:
                return names, True
            names.add(key)
        elif node.type == "export_statement" and (source := node.child_by_field_name("source")) is not None:
            if any(c.type == "type" for c in node.children):
                continue
            spec = _decoded_string(source)
            target = ts_scope.resolve(path, spec, repo.scope_files().repo_dir) if spec else None
            if target is None:
                return names, True
            more, unknown = _this_writes(repo, str(Path(target).resolve()), seen)
            names |= more
            if unknown:
                return names, True
    return names, False


def _export_names(repo: "_Repo", path: str, seen: set[str]) -> set[str] | None:
    """Every name ``path`` exports: its declarations, its specifiers under
    the name they export, ``default``, and each name of a module it
    re-exports ``*`` from. None when that cannot be read: a file that
    cannot, an ``export *`` this cannot follow, a CommonJS export
    (``exports.x``, ``module.exports``)."""
    from flag_cleanup import ts_scope

    if path in seen:
        return set()
    seen.add(path)
    tree = repo.tree(path)
    if tree is None:
        return None
    names: set[str] = set()
    for statement in tree.named_children:
        if statement.type == "expression_statement" and re.match(r"\s*\(?\s*(?:module\.)?exports\b", _text(statement)):
            return None
        if statement.type != "export_statement":
            continue
        if any(c.type == "default" for c in statement.children):
            names.add("default")
            continue
        source = statement.child_by_field_name("source")
        if any(c.type == "*" for c in statement.children):
            alias = next((c for c in statement.named_children if c.type == "namespace_export"), None)
            if alias is not None:
                names.add(_text(alias).split()[-1].strip("'\""))
                continue
            spec = _decoded_string(source) if source is not None else None
            target = ts_scope.resolve(path, spec, repo.scope_files().repo_dir) if spec else None
            more = _export_names(repo, str(Path(target).resolve()), seen) if target is not None else None
            if more is None:
                return None
            names |= more
            continue
        declaration = statement.child_by_field_name("declaration")
        if declaration is not None:
            if declaration.type in ("lexical_declaration", "variable_declaration"):
                for declarator in declaration.named_children:
                    if declarator.type == "variable_declarator":
                        bound = declarator.child_by_field_name("name")
                        if bound is None:
                            return None
                        if bound.type == "identifier":
                            names.add(_text(bound))
                        else:
                            names |= {_text(n) for n in ts_syntax._walk(bound) if n.type in ("identifier", "shorthand_property_identifier_pattern")}
            else:
                bound = declaration.child_by_field_name("name")
                if bound is not None:
                    names.add(_text(bound))
            continue
        for node in ts_syntax._walk(statement):
            if node.type == "export_specifier":
                shown = node.child_by_field_name("alias") or node.child_by_field_name("name")
                if shown is None:
                    return None
                names.add(_text(shown).strip("'\""))
    return names


def _called_index(value: Node, member: Node) -> bool:
    """Whether ``member`` is a computed index of the module value ``value``
    (``m[name]``, never ``m?.[name]``) that is at once the callee of a call:
    it reads one export and calls it, with the module as ``this``."""
    if member.type != "subscript_expression" or _fixed_key(member) is not None or "?." in _text(member):
        return False
    current = value
    while current.parent is not None and current.parent.type in _SEE_THROUGH:
        current = current.parent
    if current.parent != member or member.child_by_field_name("object") != current:
        return False
    call = member.parent
    return call is not None and call.type == "call_expression" and call.child_by_field_name("function") == member


def _module_member_written(value: Node) -> bool:
    """Whether a member of the module value ``value`` is written: the
    target of an assignment, a compound assignment, an update or a
    ``delete``, or of a destructuring assignment."""
    from flag_cleanup.ts_table_importers import _written

    node = value
    while node.parent is not None and node.parent.type in _SEE_THROUGH:
        node = node.parent
    member = node.parent
    if member is None or member.type not in ("member_expression", "subscript_expression"):
        return False
    if member.child_by_field_name("object") != node:
        return False
    return _written(member)


def _constructor(function: Node | None) -> bool:
    """Whether ``function`` is the ``constructor`` method of a class body."""
    if function is None or function.type != "method_definition":
        return False
    name = function.child_by_field_name("name")
    return name is not None and _text(name) == "constructor" and function.parent is not None and function.parent.type == "class_body"


def _es_exported(root: Node, name: str) -> bool:
    """Whether an ES ``export`` of the module names its top-level binding
    ``name``: ``export const name``, ``export function name``, ``export {
    name }`` under any alias, or ``export default name``."""
    for statement in root.named_children:
        if statement.type != "export_statement" or statement.child_by_field_name("source") is not None:
            continue
        declaration = statement.child_by_field_name("declaration")
        if declaration is not None:
            if declaration.type in ("lexical_declaration", "variable_declaration"):
                declared = [d.child_by_field_name("name") for d in declaration.named_children if d.type == "variable_declarator"]
            else:
                declared = [declaration.child_by_field_name("name")]
            if any(d is not None and _text(d) == name for d in declared):
                return True
            continue
        value = statement.child_by_field_name("value")
        if value is not None and value.type == "identifier" and _text(value) == name:
            return True
        for node in ts_syntax._walk(statement):
            if node.type == "export_specifier":
                local = node.child_by_field_name("name")
                if local is not None and _text(local) == name:
                    return True
    return False


def _module_values(repo: "_Repo", modules: frozenset[str]) -> _ModuleValues:
    """Every expression that may evaluate to the module object of one of
    ``modules`` (its CommonJS exports object or its namespace), in the
    scanned sources and the modules themselves, and whether any of them is
    handed on.

    A module object reaches code only as a value: a ``require``/``import()``
    of a specifier that may name it (:func:`_names_module`), a namespace,
    default, ``{ default as F }`` or ``import = require`` import of one, a
    ``const`` holding one, ``ns.default``, and in the module itself
    ``exports``, ``module.exports`` and a top-level ``this``. Each use is
    judged against a WHITELIST (:func:`_module_use`): the object of a member
    read by a fixed name (``F.isOn``, ``F["isOn"]``, a callee receiver
    ``F.m()``), a plain destructuring read, or a ``const`` that is not
    exported, whose own uses are judged the same way. Every other use is an
    ``escape`` (a write through it, a computed index, an operand, a
    pass-through, a return, an export, a ``let``, ``await``, a spread...),
    and an argument of a call or ``new`` is ``handed`` too: that callee may
    write it however it likes. Any loader that can return a module by a name
    this cannot read (a computed ``require``/``import()``, ``import()`` of it
    at all, ``require`` itself as a value, ``require.cache``,
    ``module.children``, ``process.mainModule``, a CommonJS module's
    top-level ``arguments``, an ``import.meta`` member other than the ones
    that load nothing (:data:`_META_FIELDS`), webpack's and AMD's loaders,
    the ``module`` package by any specifier) and a component file importing
    the module whole are escapes as well.

    When nothing escapes, no write target can be a module value, and one
    whose object chain starts at no shared ``this`` (:func:`_holds_module`)
    is another object. ``this`` is the module in a function called through
    it, so while any value exists a ``this`` used other than as a receiver
    is an escape too. Kept per run."""
    cache = repo.__dict__.setdefault("_module_values", {})
    if modules in cache:
        return cache[modules]
    spans: set[tuple[str, int, int]] = set()
    escape: list[tuple[str, int]] = []
    handed: list[tuple[str, int]] = []
    loose_this: list[tuple[str, int]] = []
    provable: list[tuple[str, int]] = []
    stored: set[str] = set()
    certain: set[tuple[str, int, int]] = set()
    called_indexes: list[tuple[str, int]] = []
    files: dict[str, Node] = {}
    for path, tree in getattr(repo, "sources", ()):
        files.setdefault(str(Path(path).resolve()), tree)
    for module in sorted(modules):
        tree = repo.tree(module)
        if tree is not None:
            files.setdefault(module, tree)
        elif module not in files:
            escape.append((_shown(repo, module), 1))
            provable.append((_shown(repo, module), 1))
    for here, tree in files.items():
        _values_in(repo, here, tree, modules, spans, escape, handed, loose_this, provable, stored, certain, called_indexes)
    components = _component_escapes(repo, modules)
    escape += components
    provable += components
    if spans and loose_this:
        escape += [at for at, _bound in loose_this]
        provable += [at for at, bound in loose_this if bound]
    found = _ModuleValues(
        frozenset(spans),
        min(escape) if escape else (min(handed) if handed else None),
        min(handed) if handed else None,
        min(provable) if provable else None,
        frozenset(stored),
        frozenset(certain),
        len(escape),
        len(called_indexes),
    )
    cache[modules] = found
    return found


#: ``import.meta`` members that load nothing.
_META_FIELDS = frozenset({"url", "env", "dirname", "filename", "resolve"})


def _values_in(
    repo: "_Repo",
    here: str,
    tree: Node,
    modules: frozenset[str],
    spans: set,
    escape: list,
    handed: list,
    loose_this: list,
    provable: list | None = None,
    stored: set | None = None,
    certain: set | None = None,
    called_indexes: list | None = None,
) -> None:
    """:func:`_module_values` for one file. ``loose_this`` gets ``(where,
    bound)``: ``bound`` when the function holding that ``this`` is one the
    module can be its receiver for (:func:`_module_bound_function`)."""
    own = here in modules
    provable = [] if provable is None else provable
    stored = set() if stored is None else stored
    certain = set() if certain is None else certain

    def at(node: Node) -> tuple[str, int]:
        return (_shown(repo, here), node.start_point[0] + 1)

    def may_be(spec: str | None) -> bool:
        return spec is not None and _names_module(repo, here, spec, modules)

    def is_module(spec: str | None) -> bool:
        """Whether a specifier that may name one of the modules is taken to BE
        it: all but a bare specifier of a package of the checkout none of
        whose folders holds one of the modules (:func:`_foreign_package`),
        which only re-exporting through files this does not read could make it."""
        return spec is not None and not _foreign_package(repo, spec, modules)

    uncertain: set[tuple[int, int]] = set()  # values that only MAY be a module value
    uncertain_binders: set[tuple[int, int]] = set()

    def span(node: Node) -> tuple[int, int]:
        return (node.start_byte, node.end_byte)

    def loads_by_name(spec: str | None, node: Node) -> None:
        if spec in _LOADER_PACKAGES:
            escape.append(at(node))  # `createRequire`, `Module._load`: any module by a name

    def free_at(node: Node, name: str) -> bool:
        """Whether this mention of ``name`` means the global one (the
        module's own, for ``module``/``exports``): no binding of the name has
        a scope that holds it (:func:`_scope_of`, which can only take a scope
        too narrow, so a doubt reads as free). A name written by an
        assignment (``require = …``) is an escape wherever it is."""
        for binder in _binders_by_name(repo, here, tree).get(name, ()):
            if _ambient(binder):
                continue  # `declare const require: any` declares a type, binds nothing
            if _written_target(binder):
                escape.append(at(binder))
                continue
            scope = _scope_of(binder)
            if scope is not None and scope.start_byte <= node.start_byte and node.end_byte <= scope.end_byte:
                return False
        return True

    queue: list[Node] = []
    here_this: list[Node] = []
    tracked: set[tuple[int, int]] = set()  # binder spans whose uses are values
    names: dict[str, list[Node]] = defaultdict(list)
    for node in ts_syntax._walk(tree):
        kind = node.type
        if kind in ("identifier", "shorthand_property_identifier"):
            name = _text(node)
            names[name].append(node)
            if (
                kind == "identifier"
                and name in _GLOBAL_OBJECTS
                and not _in_type(node)
                and free_at(node, name)
                and not _global_object_read(node, _GLOBAL_LOADERS)
            ):
                escape.append(at(node))  # `globalThis.process`, `global[k]`, the global object held: its loaders
                continue
            if kind != "identifier" or name not in _VALUE_SPELLINGS or _in_type(node):
                continue
            parent = node.parent
            if name == "require":
                if not free_at(node, name):
                    continue
                if parent is not None and parent.type == "call_expression" and parent.child_by_field_name("function") == node:
                    spec = _only_string_argument(parent)
                    if spec is None:
                        escape.append(at(node))  # `require(name)`: any module
                        continue
                    loads_by_name(spec, node)
                    if spec in _PROCESS_MODULES and not _process_module_read(parent):
                        escape.append(at(node))  # `require('process').mainModule`: the global `process`
                    if may_be(spec):
                        queue.append(parent)
                        if not is_module(spec):
                            uncertain.add(span(parent))
                elif not (
                    (parent is not None and parent.type == "member_expression" and parent.child_by_field_name("object") == node
                     and (_text(parent.child_by_field_name("property")) == "resolve"
                          or (_text(parent.child_by_field_name("property")) == "main" and _compared(parent))))
                    or _under_typeof(node)
                ):
                    escape.append(at(node))  # `require.cache`, `require` handed on
            elif name == "module":
                if not free_at(node, name):
                    continue
                prop = parent.child_by_field_name("property") if parent is not None and parent.type == "member_expression" and parent.child_by_field_name("object") == node else None
                field = _text(prop) if prop is not None else None
                if field == "exports":
                    if own:
                        queue.append(parent)
                elif field not in _MODULE_FIELDS and not _under_typeof(node) and not (prop is None and _compared(node)):
                    escape.append(at(node))  # `module.children`, `module.require`, `module` handed on
            elif name == "exports":
                if own and free_at(node, name):
                    queue.append(node)
            elif name in _LOADER_GLOBALS:
                if free_at(node, name):
                    escape.append(at(node))
            elif name == "arguments":
                if _top_level_this(node):
                    escape.append(at(node))  # a CommonJS module's wrapper: `exports, require, module, …`
            elif name == "process":
                if free_at(node, name) and not _process_read(node):
                    escape.append(at(node))  # `process.mainModule.require(…)`, `process.getBuiltinModule`, handed on
        elif kind == "call_expression":
            callee = node.child_by_field_name("function")
            if callee is not None and callee.type == "import":
                spec = _only_string_argument(node)
                loads_by_name(spec, node)
                if spec is None or may_be(spec):
                    escape.append(at(node))  # a Promise of a module: `.then(m => …)`, `await` hands it on
                    if is_module(spec):
                        provable.append(at(node))  # it IS the module, handed to whatever awaits it
        elif kind == "meta_property":
            parent = node.parent
            prop = parent.child_by_field_name("property") if parent is not None and parent.type == "member_expression" and parent.child_by_field_name("object") == node else None
            if prop is None or _text(prop) not in _META_FIELDS:
                escape.append(at(node))  # `import.meta.glob`, `import.meta.webpackContext`, `import.meta` handed on
        elif kind == "this":
            if not _fresh_this(node):
                if own and _top_level_this(node):
                    queue.append(node)
                else:
                    here_this.append(node)
        elif kind == "import_statement":
            spec = _string_of(node.child_by_field_name("source"))
            loads_by_name(spec, node)
            if any(c.type == "type" for c in node.children):
                continue
            if spec in _PROCESS_MODULES and not _process_import_read(node):
                escape.append(at(node))  # `import { mainModule } from 'process'`: the global `process`
            for part in node.named_children:
                if part.type == "import_require_clause":
                    name_node = next((c for c in part.named_children if c.type == "identifier"), None)
                    source = _string_of(part.child_by_field_name("source"))
                    loads_by_name(source, part)
                    if source in _PROCESS_MODULES and (name_node is None or not _process_binding_read(name_node)):
                        escape.append(at(part))  # `import p = require('process')`, read beyond its fixed fields
                    if name_node is not None and may_be(source):
                        tracked.add((name_node.start_byte, name_node.end_byte))
                        if not is_module(source):
                            uncertain_binders.add(span(name_node))
                        if node.parent is not None and node.parent.type == "export_statement":
                            escape.append(at(node))  # `export import F = require(…)`
                elif part.type == "import_clause":
                    for clause in part.named_children:
                        if clause.type == "identifier":
                            if may_be(spec) and not _es_default(repo, here, spec):
                                tracked.add((clause.start_byte, clause.end_byte))
                                if not is_module(spec):
                                    uncertain_binders.add(span(clause))
                        elif clause.type == "namespace_import":
                            name_node = next((c for c in clause.named_children if c.type == "identifier"), None)
                            if name_node is not None and may_be(spec):
                                tracked.add((name_node.start_byte, name_node.end_byte))
                                if not is_module(spec):
                                    uncertain_binders.add(span(name_node))
                        elif clause.type == "named_imports":
                            for item in clause.named_children:
                                imported = item.child_by_field_name("name") if item.type == "import_specifier" else None
                                if imported is None or _text(imported).strip("'\"") != "default" or any(c.type == "type" for c in item.children):
                                    continue
                                local = item.child_by_field_name("alias") or imported
                                if may_be(spec):
                                    # `{ default as F }` of a CommonJS module is its exports object
                                    tracked.add((local.start_byte, local.end_byte))
                                    if not is_module(spec):
                                        uncertain_binders.add(span(local))
        elif kind == "export_statement":
            spec = _string_of(node.child_by_field_name("source"))
            if spec is not None:
                loads_by_name(spec, node)
                if (
                    any(c.type == "namespace_export" for c in node.named_children)
                    or any(_text(c).strip("'\"") == "default" for c in ts_syntax._walk(node) if c.type in ("identifier", "property_identifier", "string"))
                ) and may_be(spec):
                    escape.append(at(node))  # `export * as ns from`, `export { default } from`
    handed_this = [n for n in here_this if _this_handed_on(n)]
    seen_binders: set[tuple[int, int]] = set()
    assigned: list[Node] = []  # `X.y = <a module value>`: judged once the file's values are known

    def follow(binder_span: tuple[int, int], name: str) -> None:
        if binder_span in seen_binders:
            return
        seen_binders.add(binder_span)
        binders = [
            b for b in _binders_by_name(repo, here, tree).get(name, [])
            if (b.start_byte, b.end_byte) == binder_span or _binds_name_here(b)
        ]
        only = len(binders) == 1
        for use in names.get(name, ()):
            if (use.start_byte, use.end_byte) == binder_span:
                continue
            if use.type == "identifier" and (_written_name(use) or _in_type(use) or _pattern_default(use)):
                continue
            if not only and _shadowed(use, binder_span, binders):
                continue
            queue.append(use)
            if binder_span in uncertain_binders:
                uncertain.add(span(use))

    for binder_span in list(tracked):
        node = tree.descendant_for_byte_range(binder_span[0], binder_span[1])
        if node is not None:
            follow(binder_span, _text(node))
    while queue:
        value = queue.pop()
        spans.add((here, value.start_byte, value.end_byte))
        doubt = span(value) in uncertain
        verdict, where = _module_use(value)
        if verdict == "alias":
            spans.add((here, where.start_byte, where.end_byte))
            if doubt:
                uncertain_binders.add(span(where))
                uncertain.add(span(where))
            follow((where.start_byte, where.end_byte), _text(where))
        elif verdict == "default":
            queue.append(where)  # `ns.default`: the exports object again under interop
            if doubt:
                uncertain.add(span(where))
        elif verdict == "handed":
            handed.append(at(where))
            escape.append(at(where))
            if not doubt and (own or _provably_handed(value, repo)):
                provable.append(at(where))
        elif verdict == "escape":
            escape.append(at(where))
            if called_indexes is not None and _called_index(value, where):
                called_indexes.append(at(where))
            if not doubt and ((own and not _top_level_exports_assignment(where)) or _provably_handed(value, repo)):
                provable.append(at(where))
            left = _assigned_to(value)
            if left is not None and not doubt:
                assigned.append(left)
    sure = {(h, a, b) for (h, a, b) in spans if h == here and (a, b) not in uncertain}
    certain.update(sure)
    for left in assigned:
        root = _chain_root(left)
        if root is not None and (
            (root.type == "identifier" and _text(root) in _GLOBAL_OBJECTS and free_at(root, _text(root)))
            or (here, root.start_byte, root.end_byte) in sure
        ):
            stored.add(_text(left).replace(" ", ""))  # `F.self = F`, `window[name] = F` as spelled
        key = _chain_key(repo, here, tree, left)
        if key is not None:
            stored.add(key)  # `global.flags = F`, `process.fl = F`, `reg.fl = F` with `const reg`
    def sure_value(node: Node) -> bool:
        node = _unwrapped(node)
        return (here, node.start_byte, node.end_byte) in sure

    loose_this += [(at(n), _module_bound_function(here, n, modules, sure_value)) for n in handed_this]


def _only_string_argument(call: Node) -> str | None:
    """The literal of a call's one argument (``require("./x")``), else None."""
    from flag_cleanup import cross_file_ts

    arguments = call.child_by_field_name("arguments")
    args = [c for c in arguments.named_children if c.type != "comment"] if arguments is not None else []
    return cross_file_ts._string_value(args[0]) if len(args) == 1 else None


def _config_scope(repo: "_Repo", folder: str) -> str:
    """The nearest folder at or above ``folder`` holding a ``package.json``,
    ``tsconfig.json`` or ``jsconfig.json``: what a bare specifier read from
    ``folder`` resolves against (its ``paths``, ``baseUrl``, workspace and
    ``node_modules``). Kept per run."""
    cache = repo.__dict__.setdefault("_config_scopes", {})
    if folder in cache:
        return cache[folder]
    current = Path(folder)
    found = folder
    for candidate in (current, *current.parents):
        if any((candidate / name).is_file() for name in ("package.json", "tsconfig.json", "jsconfig.json")) or (candidate / "node_modules").is_dir():
            found = str(candidate)
            break
    cache[folder] = found
    return found


def _ambient(node: Node) -> bool:
    """Whether ``node`` sits in a ``declare`` statement (types only)."""
    current = node.parent
    while current is not None:
        if current.type == "ambient_declaration":
            return True
        current = current.parent
    return False


#: Where an identifier declares its name, as (parent, field): the names of
#: declarations, parameters and the parts of a pattern. Not the ``name`` of a
#: JSX tag, nor a pattern's default value (``{ a = M }``): both read it.
_BINDING_PLACES = frozenset({
    ("variable_declarator", "name"), ("function_declaration", "name"), ("generator_function_declaration", "name"),
    ("function_expression", "name"), ("generator_function", "name"), ("function_signature", "name"),
    ("class_declaration", "name"), ("abstract_class_declaration", "name"), ("class", "name"), ("enum_declaration", "name"),
    ("internal_module", "name"), ("module", "name"), ("required_parameter", "pattern"), ("optional_parameter", "pattern"),
    ("arrow_function", "parameter"), ("catch_clause", "parameter"), ("for_in_statement", "left"),
    ("pair_pattern", "value"), ("assignment_pattern", "left"), ("object_assignment_pattern", "left"),
    ("array_pattern", None), ("rest_pattern", None), ("formal_parameters", None), ("import_clause", None), ("namespace_import", None),
})


def _binds_name_here(node: Node) -> bool:
    """Whether the identifier ``node`` declares its name (or writes it, as a
    part of a destructuring assignment) rather than reads it."""
    parent = node.parent
    if parent is None:
        return False
    if node.type == "shorthand_property_identifier_pattern":
        return True
    if parent.type == "import_specifier":
        return node == (parent.child_by_field_name("alias") or parent.child_by_field_name("name"))
    if parent.type in ("import_alias", "import_require_clause"):
        return node == next(c for c in parent.named_children if c.type == "identifier")  # `import N = M` reads `M`
    at = next((parent.field_name_for_child(i) for i, c in enumerate(parent.children) if c == node), None)
    return (parent.type, at) in _BINDING_PLACES


def _pattern_default(node: Node) -> bool:
    """Whether the identifier ``node`` is a default inside a destructuring
    pattern (``constructor({ labs = M } = {})``). Known gap: what the name it
    is given to does with the module is not followed. A service that takes
    its dependencies this way only reads them, and refusing kept its flags."""
    parent = node.parent
    return (
        parent is not None and parent.type in ("object_assignment_pattern", "assignment_pattern")
        and parent.child_by_field_name("right") == node
    )


def _written_name(node: Node) -> bool:
    """Whether the identifier ``node`` is a declaration or a plain
    assignment's target: the value its name held before goes nowhere. (The
    value of ``m ||= x`` may be the old one.)"""
    parent = node.parent
    return _binds_name_here(node) or parent is not None and parent.type == "assignment_expression" and parent.child_by_field_name("left") == node


#: Types and declarations without a body that name parameters: such a name
#: binds nothing outside them (``(flags: string[]) => void``).
_BODILESS = _SIGNATURE_KINDS | {"function_type", "constructor_type", "call_signature", "construct_signature", "index_signature", "tuple_type"}
#: Nodes that open a scope a binding inside them is confined to.
_SCOPES = frozenset(
    {"statement_block", "switch_body", "for_statement", "for_in_statement", "catch_clause", "class_body", "program",
     *_FUNCTION_NODES, *_BODILESS}
)


def _scope_of(binder: Node) -> Node | None:
    """The node a binding is visible in: the nearest scope-opening ancestor
    (a parameter's function, a ``let``/``const``/``class``'s block), past
    the function a declaration names. A ``var`` is taken at its block,
    narrower than its function, which only ever widens what counts as the
    tracked binding's use."""
    current = binder.parent
    if current is not None and current.child_by_field_name("name") == binder:
        if current.type in _NAMED_EXPRESSIONS:
            return current  # `const f = function require() {}`: the name is bound inside it only
        if current.type in _FUNCTION_NODES or current.type == "function_signature":
            current = current.parent  # `function f() {}`: `f` lives where it is declared
    while current is not None and current.type not in _SCOPES:
        current = current.parent
    return current


#: Function and class expressions, whose own name only their body sees.
_NAMED_EXPRESSIONS = frozenset({"function_expression", "function", "generator_function", "class"})


def _shadowed(use: Node, binder_span: tuple[int, int], binders: list[Node]) -> bool:
    """Whether ``use`` provably means another binding of its name than the
    tracked one at ``binder_span``: one whose scope holds the use and sits
    inside the tracked one's scope. Anything else (no such binding, or
    scopes this cannot order) is taken as the tracked one."""
    tracked = next((b for b in binders if (b.start_byte, b.end_byte) == binder_span), None)
    outer = _scope_of(tracked) if tracked is not None else None
    if outer is None:
        return False
    for other in binders:
        if other == tracked or (other.start_byte, other.end_byte) == binder_span:
            continue
        scope = _scope_of(other)
        if scope is None or scope == outer:
            continue
        inside_outer = outer.start_byte <= scope.start_byte and scope.end_byte <= outer.end_byte
        holds_use = scope.start_byte <= use.start_byte and use.end_byte <= scope.end_byte
        if inside_outer and holds_use:
            return True
    return False


def _binders_by_name(repo: "_Repo", path: str, tree: Node) -> dict[str, list[Node]]:
    """:func:`ts_scope.bindings` of every name in the file at once (the same
    nodes, in one walk), kept per run."""
    from flag_cleanup import cross_file_keys, ts_scope

    cache = repo.__dict__.setdefault("_binders_by_name", {})
    if path in cache:
        return cache[path]
    found: dict[str, list[Node]] = defaultdict(list)
    for node in ts_syntax.binding_nodes(tree):
        parent = node.parent
        if parent is not None and parent.type == "export_specifier":
            continue
        if parent is not None and parent.type == "import_specifier" and parent.child_by_field_name("alias") is not None and parent.child_by_field_name("name") == node:
            continue
        found[_text(node)].append(node)
    for node in cross_file_keys.walk(tree):
        if node.type == "import_specifier":
            alias = node.child_by_field_name("alias")
            if alias is not None:
                found[_text(alias)].append(alias)
        elif node.type in ts_scope._IMPORT_HOLDERS:
            for c in node.named_children:
                if c.type == "identifier":
                    found[_text(c)].append(c)
        elif node.type in ("assignment_expression", "augmented_assignment_expression"):
            target = ts_scope._assigned_identifier(node.child_by_field_name("left"))
            if target is not None and not any(t.id == target.id for t in found[_text(target)]):
                found[_text(target)].append(target)
    result = dict(found)
    cache[path] = result
    return result


def _module_stems(modules: frozenset[str]) -> frozenset[str]:
    """The names a specifier's last segment may spell to reach one of
    ``modules``: each file's name before its first dot, and its folder's name
    for an ``index``."""
    stems = set()
    for module in modules:
        stem = Path(module).name.split(".", 1)[0]
        stems.add(stem)
        if stem == "index":
            stems.add(Path(module).parent.name)
    return frozenset(stems)


def _could_name(spec: str, stems: frozenset[str]) -> bool:
    """Whether a relative specifier may resolve to a file of one of ``stems``
    (:func:`_module_stems`): its last segment, before any dot, is one, or it
    names a folder (``./``, ``..``)."""
    last = spec.rstrip("/").rsplit("/", 1)[-1]
    if last in ("", ".", "..") or spec.endswith("/"):
        return True
    return last.split(".", 1)[0] in stems


def _compared(node: Node) -> bool:
    """Whether ``node`` is an operand of an equality (``require.main === module``)."""
    parent = node.parent
    operator = parent.child_by_field_name("operator") if parent is not None and parent.type == "binary_expression" else None
    return operator is not None and _text(operator) in _COMPARISON


def _es_default(repo: "_Repo", path: str, spec: str) -> bool:
    """Whether a default import of ``spec`` from ``path`` is an ES module's
    ``export default`` (a binding, never the module object): the specifier
    resolves to a file that has an ``export`` statement other than
    ``export =``. Interop gives a CommonJS module's exports object instead."""
    from flag_cleanup import ts_scope

    cache = repo.__dict__.setdefault("_es_default", {})
    key = (str(Path(path).parent), spec)
    if key in cache:
        return cache[key]
    target = ts_scope.resolve(path, spec, repo.scope_files().repo_dir)
    tree = repo.tree(target) if target is not None else None
    cache[key] = tree is not None and any(
        c.type == "export_statement" and not _text(c).replace(" ", "").startswith("export=")
        for c in tree.named_children
    )
    return cache[key]


def _under_typeof(node: Node) -> bool:
    parent = node.parent
    while parent is not None and parent.type in _SEE_THROUGH:
        parent = parent.parent
    return parent is not None and parent.type == "unary_expression" and _text(parent.children[0]) == "typeof"


def _top_level_this(node: Node) -> bool:
    """Whether ``this`` is the module's own (no function or class around it but arrows)."""
    current = node.parent
    while current is not None:
        if current.type in _FUNCTION_NODES and current.type != "arrow_function":
            return False
        if current.type in ("class_body", "class_static_block"):
            return False
        current = current.parent
    return True


def _this_handed_on(node: Node) -> bool:
    """Whether a ``this`` is used other than as the object of a member (a
    receiver, or a write by name, which moves no object): handed on, stored,
    returned, compared or aliased."""
    current = node
    while current.parent is not None and current.parent.type in _SEE_THROUGH:
        current = current.parent
    parent = current.parent
    return not (
        parent is not None
        and parent.type in ("member_expression", "subscript_expression")
        and parent.child_by_field_name("object") == current
    )


#: Globals whose calls only read what they are given (a log, a freeze, a list of keys): a module
#: value handed to one is not handed to code that may replace its members.
_READING_CALLEES = frozenset(
    {"console.log", "console.info", "console.warn", "console.error", "console.debug", "console.dir", "console.trace",
     "Object.freeze", "Object.seal", "Object.preventExtensions", "Object.isFrozen", "Object.isSealed",
     "Object.keys", "Object.values", "Object.entries", "Object.getOwnPropertyNames", "JSON.stringify", "Array.isArray"}
)


def _package_dirs(top: Path) -> dict[str, list[Path]]:
    """Every folder of the checkout with a ``package.json``, by its ``name`` (all of them)."""
    memo = source_index.run_memo("ts_async_reads.package_dirs")
    if memo is not None and top in memo:
        return memo[top]
    found: dict[str, list[Path]] = defaultdict(list)
    for current, directories, files in os.walk(top):
        directories[:] = [
            d for d in directories
            if d not in {"node_modules", ".git", ".worktrees", ".claude"} and not (Path(current) / d / ".git").exists()
        ]
        if "package.json" in files:
            name = (_manifest(Path(current) / "package.json") or {}).get("name")
            if isinstance(name, str):
                found[name].append(Path(current).resolve())
    if memo is not None:
        memo[top] = found
    return found


def _foreign_package(repo: "_Repo", spec: str, modules: frozenset[str]) -> bool:
    """Whether ``spec`` is a bare specifier naming a package of the checkout
    (by a ``package.json`` ``name``) none of whose folders holds one of
    ``modules``: Node loads that package's own files, so only a re-export
    there could hand back one of the modules."""
    if spec.startswith((".", "/", "#")) or spec.startswith("node:"):
        return False
    package = _package_name(spec)
    if package is None:
        return False
    cache = repo.__dict__.setdefault("_foreign_package", {})
    key = (package, modules)
    if key not in cache:
        dirs = _package_dirs(_checkout_top(repo.root)).get(package, [])
        cache[key] = bool(dirs) and not any(Path(m).resolve().is_relative_to(d) for d in dirs for m in modules)
    return cache[key]


def _passes_through(node: Node) -> bool:
    """Whether ``node``'s parent may evaluate to ``node`` itself, as
    :func:`_provable_target` reads it: an operand of ``||``/``??``/``&&``, an
    arm of a ternary (not its condition), the last of a sequence, the right
    side of an assignment (``o = F``) and the operand of ``await``."""
    parent = node.parent
    if parent is None:
        return False
    kind = parent.type
    if kind == "binary_expression":
        operator = parent.child_by_field_name("operator")
        return operator is not None and _text(operator) in _LOGICAL
    if kind == "ternary_expression":
        return parent.child_by_field_name("condition") != node
    if kind == "sequence_expression":
        parts = [c for c in parent.named_children if c.type != "comment"]
        return bool(parts) and parts[-1] == node
    if kind in _ASSIGNMENTS:
        return parent.child_by_field_name("right") == node
    return kind == "await_expression"


def _reading_call(call: Node) -> bool:
    """Whether a call of a :data:`_READING_CALLEES` name only reads what it is
    handed: ``JSON.stringify`` only without a replacer function (one
    argument, or a second that is ``null`` or an array)."""
    if _callee_name(call.child_by_field_name("function") or call) != "JSON.stringify":
        return True
    args = call.child_by_field_name("arguments")
    items = [c for c in args.named_children if c.type != "comment"] if args is not None else []
    if len(items) == 1:
        return items[0].type != "spread_element"
    replacer = _unwrapped(items[1]) if len(items) >= 2 else None
    return replacer is not None and replacer.type in ("null", "array") and not any(i.type == "spread_element" for i in items)


#: The globals whose calls :data:`_READING_CALLEES` lists, beyond the relied-on ones.
_READER_GLOBALS = frozenset({"console", "JSON"})


def _reading_callees_patched(repo: "_Repo | None") -> bool:
    """Whether the whitelist of :data:`_READING_CALLEES` cannot be trusted:
    a built-in the proofs rely on may be patched (:func:`_builtins_patched`),
    or ``console`` or ``JSON`` is used other than through a member read
    that is not written (``console.log = …``, ``Object.assign(console, …)``,
    ``const c = console``, ``global.console = …``). Computed once per run;
    True without a repository."""
    if repo is None:
        return True
    cached = getattr(repo, "_readers_patched", None)
    if cached is not None:
        return cached
    patched = _builtins_patched(repo)
    for _path, tree in getattr(repo, "sources", ()) if not patched else ():
        for node in ts_syntax._walk(tree):
            if node.type == "identifier" and _text(node) in _READER_GLOBALS:
                parent = node.parent
                if parent is None or parent.type not in ("member_expression", "subscript_expression") or parent.child_by_field_name("object") != node or _written_target(parent):
                    patched = True
            elif node.type == "property_identifier" and _text(node) in _READER_GLOBALS:
                parent = node.parent
                if parent is not None and parent.type == "member_expression" and parent.child_by_field_name("property") == node:
                    patched = True  # `global.console`: the global's own, which a write there replaces
            elif node.type == "subscript_expression" and _static_key(node.child_by_field_name("index")) in _READER_GLOBALS:
                patched = True
            if patched:
                break
        if patched:
            break
    repo._readers_patched = patched  # type: ignore[attr-defined]
    return patched


def _provably_handed(value: Node, repo: "_Repo | None" = None) -> bool:
    """Whether a module value is handed on to code that may write it, by its
    position alone: an argument of a call or ``new`` (by itself, or in an
    array or a spread), a substitution of a tagged template, a default
    parameter, or an element of an array anywhere, through whatever may
    evaluate to it (:func:`_passes_through`: ``put(F || {}, …)``,
    ``put(o = F, …)``). Not: inside an object
    literal (``new Service({ labs })``, which hands on a container the
    module is one member of), the target of a known copier (judged as a copy,
    :func:`_exact_member_hazard`), or an argument of a global that only reads
    it (:data:`_READING_CALLEES`, when :func:`_reading_call` and the
    whitelist holds, :func:`_reading_callees_patched`)."""
    from flag_cleanup import ts_scope

    current = value
    in_array = False
    while current.parent is not None and (
        current.parent.type in _SEE_THROUGH | {"array"}
        or (current.parent.type == "spread_element" and current.parent.parent is not None
            and current.parent.parent.type in ("array", "arguments"))
        or _passes_through(current)
    ):
        in_array = in_array or current.parent.type in ("array", "spread_element")
        current = current.parent
    parent = current.parent
    if parent is None:
        return in_array
    if parent.type in ("assignment_pattern", "object_assignment_pattern") and parent.child_by_field_name("right") == current:
        return True  # `function put(o = F)`: the parameter is the module
    if parent.type in ("required_parameter", "optional_parameter") and parent.child_by_field_name("value") == current:
        return True
    if parent.type == "variable_declarator" and parent.child_by_field_name("value") == current:
        name = parent.child_by_field_name("name")
        if name is not None and name.type == "object_pattern" and any(
            e.type == "pair_pattern" and (k := e.child_by_field_name("key")) is not None and _text(k).strip("'\"`[]") == "default"
            for e in name.named_children
        ):
            return True  # `const { default: d } = F`: `d` is the exports object, not followed
    if parent.type == "template_substitution":
        template = parent.parent
        call = template.parent if template is not None else None
        return call is not None and call.type == "call_expression" and call.child_by_field_name("arguments") == template
    if parent.type == "arguments" and parent.parent is not None and parent.parent.type in ("call_expression", "new_expression"):
        call = parent.parent
        if call.type == "call_expression":
            copy = _bulk_copy(call)
            if not in_array and copy is not None and copy[0] is not None and any(
                t.start_byte == current.start_byte and t.end_byte == current.end_byte for t in copy[0]
            ):
                return False  # a known copier's target: judged as a copy
            callee = call.child_by_field_name("function")
            name = _callee_name(callee) if callee is not None else ""
            tree = call
            while tree.parent is not None:
                tree = tree.parent
            if (
                not in_array
                and name in _READING_CALLEES
                and not ts_scope.bindings(tree, name.split(".", 1)[0])
                and _reading_call(call)
                and not _reading_callees_patched(repo)
            ):
                return False
        return True
    return in_array


def _top_level_exports_assignment(node: Node) -> bool:
    """Whether ``node`` is a ``module.exports = …`` / ``exports = …``
    statement at the top of its file: the exports object the exact reach
    already read (:func:`_export_lookup`)."""
    if node.type != "assignment_expression":
        return False
    left = node.child_by_field_name("left")
    if left is None or _text(left).replace(" ", "") not in ("module.exports", "exports"):
        return False
    statement = node.parent
    return statement is not None and statement.type == "expression_statement" and statement.parent is not None and statement.parent.type == "program"


def _assigned_to(value: Node) -> Node | None:
    """The member a module value is assigned to (``global.flags = F``), else None."""
    current = value
    while current.parent is not None and current.parent.type in _SEE_THROUGH:
        current = current.parent
    parent = current.parent
    if parent is None or parent.type != "assignment_expression" or parent.child_by_field_name("right") != current:
        return None
    left = parent.child_by_field_name("left")
    return left if left is not None and left.type in ("member_expression", "subscript_expression") else None


def _chain_root(node: Node) -> Node | None:
    """The object a member chain starts at (``global`` for ``global.a.b``)."""
    current: Node | None = node
    while current is not None and (current.type in ("member_expression", "subscript_expression") or current.type in _SEE_THROUGH):
        current = current.child_by_field_name("object") if current.type in ("member_expression", "subscript_expression") else _unwrap_once(current)
    return current


def _enclosing_plain_function(node: Node) -> Node | None:
    """The function whose ``this`` ``node`` sees: arrows looked through."""
    current = node.parent
    while current is not None:
        if current.type in _FUNCTION_NODES and current.type != "arrow_function":
            return current
        if current.type == "class_static_block":
            return current
        current = current.parent
    return None


def _module_bound_function(here: str, this: Node, modules: frozenset[str], is_module: Callable[[Node], bool]) -> bool:
    """Whether the function holding ``this`` is one a call through the module
    makes the module its ``this``: it is written in one of ``modules``; or
    it, or the name it is declared under (``function install() {}``,
    ``const install = function () {}``), is assigned to a member of a module
    value (``F.install = install``) or is a method, a pair value or a
    shorthand in an object literal copied onto one
    (``Object.assign(F, { install() {…} })``). ``is_module`` says whether a
    node is a module value."""
    if here in modules:
        return True
    function = _enclosing_plain_function(this)
    if function is None:
        return False
    sites: list[Node] = [function]
    name: Node | None = None
    if function.type in ("function_declaration", "generator_function_declaration"):
        name = function.child_by_field_name("name")
    else:
        holder = function
        while holder.parent is not None and holder.parent.type in _SEE_THROUGH:
            holder = holder.parent
        if holder.parent is not None and holder.parent.type == "variable_declarator" and holder.parent.child_by_field_name("value") == holder:
            name = holder.parent.child_by_field_name("name")
    if name is not None and name.type == "identifier":
        tree = function
        while tree.parent is not None:
            tree = tree.parent
        for node in ts_syntax._walk(tree):
            if node.type in ("identifier", "shorthand_property_identifier") and _text(node) == _text(name) and node != name:
                sites.append(node)
    for site in sites:
        current = site
        while current.parent is not None and current.parent.type in _SEE_THROUGH:
            current = current.parent
        parent = current.parent
        if parent is None:
            continue
        if parent.type == "assignment_expression" and parent.child_by_field_name("right") == current:
            left = parent.child_by_field_name("left")
            root = _chain_root(left) if left is not None and left.type in ("member_expression", "subscript_expression") else None
            if root is not None and is_module(root):
                return True
            continue
        literal = None
        if current.type in ("method_definition", "shorthand_property_identifier") and parent.type == "object":
            literal = parent
        elif parent.type == "pair" and parent.child_by_field_name("value") == current and parent.parent is not None:
            literal = parent.parent
        if literal is None or literal.type != "object":
            continue
        holder = literal
        while holder.parent is not None and holder.parent.type in _SEE_THROUGH:
            holder = holder.parent
        args = holder.parent
        call = args.parent if args is not None and args.type == "arguments" else None
        copy = _bulk_copy(call) if call is not None and call.type == "call_expression" else None
        if copy is not None and (copy[0] is None or any(is_module(t) for t in copy[0])):
            return True
    return False


def _binding_reassigned(tree: Node, name: str, declarator: Node) -> bool:
    """Whether ``name`` itself (not a member of it) is written anywhere in
    ``tree`` but by ``declarator``."""
    for node in ts_syntax._walk(tree):
        if node.type != "identifier" or _text(node) != name or node == declarator.child_by_field_name("name"):
            continue
        top = node
        while top.parent is not None and top.parent.type in ("parenthesized_expression", "non_null_expression"):
            top = top.parent
        parent = top.parent
        if parent is None:
            continue
        if parent.type in _WRITES and parent.child_by_field_name("left") == top:
            return True
        if parent.type == "update_expression" or (parent.type in _PATTERN_NODES and _written_target(top)):
            return True
    return False


def _provable_target(repo: "_Repo", values: "_ModuleValues", path: str, tree: Node, target: Node | None,
                     modules: frozenset[str], depth: int = 0) -> bool:
    """Whether a write target or a handed value in ``path`` IS a module value
    of ``modules`` by what the file says, not merely may be one: a value
    :func:`_module_values` traced from a load that is the module
    (``values.certain``), either operand of ``||``/``??``/``&&``, either arm of a
    ternary, the last of a sequence, ``F.default``, a member chain a module
    value was assigned to (``values.stored``), a ``let``/``var`` that holds
    one and is never reassigned, what a copier returns of it
    (``Object.assign(F, {})``), a proxy of it, and a ``this`` in a function
    the module is the receiver of (:func:`_module_bound_function`)."""
    from flag_cleanup import ts_scope

    while target is not None and target.type in _SEE_THROUGH:
        target = _unwrap_once(target)
    if target is None or depth > 8:
        return False
    here = str(Path(path).resolve())
    if (here, target.start_byte, target.end_byte) in values.certain:
        return True

    def again(node: Node | None) -> bool:
        return _provable_target(repo, values, path, tree, node, modules, depth + 1)

    kind = target.type
    if kind == "binary_expression":
        operator = target.child_by_field_name("operator")
        if operator is not None and _text(operator) in _LOGICAL:
            return again(target.child_by_field_name("left")) or again(target.child_by_field_name("right"))
        return False
    if kind == "ternary_expression":
        return again(target.child_by_field_name("consequence")) or again(target.child_by_field_name("alternative"))
    if kind == "sequence_expression":
        parts = [c for c in target.named_children if c.type != "comment"]
        return bool(parts) and again(parts[-1])
    if kind == "await_expression":
        return again(next(iter(target.named_children), None))
    if kind in ("member_expression", "subscript_expression"):
        if _text(target).replace(" ", "") in values.stored or (
            values.stored and _chain_key(repo, here, tree, target) in values.stored
        ):
            return True
        return _fixed_key(target) == "default" and again(target.child_by_field_name("object"))
    if kind == "call_expression":
        returned = _returned_argument(target)
        return returned is not None and again(returned)
    if kind == "new_expression":
        proxied = _proxied(target)
        return proxied is not False and proxied is not None and again(proxied)
    if kind == "this":
        return _module_bound_function(here, target, modules, again)
    if kind == "identifier":
        if values.stored and _chain_key(repo, here, tree, target) in values.stored:
            return True  # `fl[k] = v` after `global.fl = F`
        binders = ts_scope.bindings(tree, _text(target))
        declarators = [
            b for b in binders
            if b.parent is not None and b.parent.type == "variable_declarator" and b.parent.child_by_field_name("name") == b
        ]
        if len(declarators) != 1:
            return False
        holder = declarators[0].parent
        if len(binders) == 1 and not _binding_reassigned(tree, _text(target), holder):
            return again(holder.child_by_field_name("value"))
        # `let F; F = require(…)`, `let F = {}; F = require(…)`: any value it is
        # given that IS the module makes it one (as either arm of a ternary does).
        given = [holder.child_by_field_name("value")] + [
            b.parent.child_by_field_name("right") for b in binders
            if b != declarators[0] and b.parent is not None and b.parent.type in _ASSIGNMENTS
        ]
        return any(v is not None and again(v) for v in given)
    return False


def _chain_key(repo: "_Repo", here: str, tree: Node, node: Node | None) -> str | None:
    """A member chain (or a bare name) spelled by what it reaches, for
    :attr:`_ModuleValues.stored`, else None: ``global``, ``globalThis``,
    ``window`` and ``self`` are one root ``<global>``, a free name ``x`` is
    ``<global>.x`` (``process.fl`` and ``global.process.fl`` are one chain),
    a name bound once, by a declarator, is that binding
    (``@<file>:<offset>``), and a key :func:`_static_key` reads is a member
    (``global['fl']`` is ``<global>.fl``). A computed key, ``this``, a call
    or any other root gives None."""
    segments: list[str] = []
    current = node
    while current is not None:
        while current is not None and current.type in _SEE_THROUGH:
            current = _unwrap_once(current)
        if current is None:
            return None
        if current.type == "member_expression":
            prop = current.child_by_field_name("property")
            if prop is None:
                return None
            segments.append(_text(prop))
        elif current.type == "subscript_expression":
            key = _static_key(current.child_by_field_name("index"))
            if key is None:
                return None
            segments.append(key)
        else:
            break
        current = current.child_by_field_name("object")
    if current is None or current.type != "identifier":
        return None
    name = _text(current)
    binders = [
        b for b in _binders_by_name(repo, here, tree).get(name, ())
        if not _ambient(b) and (
            (scope := _scope_of(b)) is None or (scope.start_byte <= current.start_byte and current.end_byte <= scope.end_byte)
        )
    ]
    if not binders:
        root = "<global>" if name in _GLOBAL_OBJECTS else f"<global>.{name}"
    elif len(binders) == 1 and binders[0].parent is not None and binders[0].parent.type == "variable_declarator" and (
        binders[0].parent.child_by_field_name("name") == binders[0]
    ):  # a `const`, or a `let`/`var` nothing reassigns (an assignment is a binder too)
        root = f"@{here}:{binders[0].start_byte}"
    else:
        return None
    return ".".join([root, *reversed(segments)])


def _stored_handed(repo: "_Repo", values: "_ModuleValues") -> tuple[str, int, str] | None:
    """Where a member chain a module value was assigned to (``values.stored``)
    is handed on (:func:`_provably_handed`): ``put(globalThis.fl, …)``, or
    ``put(fl, …)`` after ``global.fl = F``."""
    last = {key.rsplit(".", 1)[-1] for key in values.stored}
    for path, tree in getattr(repo, "sources", ()):
        here = str(Path(path).resolve())
        for node in ts_syntax._walk(tree):
            if node.type in ("member_expression", "subscript_expression", "identifier"):
                if node.type == "identifier":
                    if _text(node) not in last:
                        continue
                    parent = node.parent
                    if parent is not None and parent.type in ("member_expression", "subscript_expression") and parent.child_by_field_name("object") == node:
                        continue  # the root of a chain, judged as the chain
                    stored = _chain_key(repo, here, tree, node) in values.stored
                else:
                    stored = _text(node).replace(" ", "") in values.stored or (
                        (_fixed_key(node) or _static_key(node.child_by_field_name("index") if node.type == "subscript_expression" else None)) in last
                        and _chain_key(repo, here, tree, node) in values.stored
                    )
                if stored and _provably_handed(node, repo):
                    return (_shown(repo, str(path)), node.start_point[0] + 1, "a call it is handed to")
    return None


def _names_member(source: Node, name: str) -> bool:
    """Whether a copy's source names ``name`` itself: an object literal with a
    key of that name (``{ isOn: … }``, ``{ ['isOn']: … }``, ``{ [K]: … }`` with
    ``const K = 'isOn'``; nested ones too for a deep copy,
    :func:`_deep_source`), or a key or path string spelling it."""
    deep = _deep_source(source)
    while source.type in _SEE_THROUGH:
        inner = _unwrap_once(source)
        if inner is None:
            break
        source = inner
    if source.type in ("string", "template_string"):
        spelled = _static_key(source)
        return spelled is not None and name in re.split(r"[.\[\]'\"]+", spelled)
    if source.type != "object":
        return False
    for entry, key in _object_keys(source, deep):
        if key is not None and entry.type != "spread_element" and _static_key(key) == name:
            return True
    return False


def _exact_member_hazard(repo: "_Repo", modules: frozenset[str], accessor: str) -> tuple[str, int, str] | None:
    """What may replace ``accessor`` on the module an exact namespace or
    ``require`` member read reaches (``labs.isSet(…)``), or None.

    Accepted residue (user ruling, 2026-12-04): such a read is judged by the
    declarations its exact reach proved and by the writes that NAME the
    member. A write that names no member onto a module object that escapes
    the whitelist (:func:`_module_use`) is no longer assumed to reach it
    unless its target IS a module value (:func:`_provable_target`), which is
    how a non-exact ``client.isOn()`` read has always been judged. What
    still counts:

    - the module provably handed on (``values.provable``: an argument, an
      array, ``import()``, any escape in the module's own files, a ``this``
      the module calls a function with, a component file);
    - code run from a string, and a copier taken as a value (no target known);
    - a copy or a computed write onto a provable module value;
    - while the module escapes, a copy whose source names the member
      (``Object.assign(o, { isOn: … })``);
    - when nothing escapes, every target that may be a module value, as before
      (:func:`_holds_module`)."""
    cache = repo.__dict__.setdefault("_exact_member_hazard", {})
    key = (modules, accessor)
    if key in cache:
        return cache[key]
    _load_module_copies(repo, modules)
    values = _module_values(repo, modules)
    found: tuple[str, int, str] | None = None
    if values.provable is not None:
        found = (*values.provable, "a use that hands the module object on")
    if found is None and (handed := _machinery_handed(repo)) is not None:
        found = (*handed, "the module machinery handed on where this does not follow it")
    if found is None and (foreign := _unbased_load(repo)) is not None:
        found = (*foreign, "a load by a loader that may resolve from another folder")
    if found is None and (untracked := _untracked_load(repo, modules, values)) is not None:
        found = (*untracked, "a load of the module by a loader this does not follow")
    if found is None and values.stored:
        found = _stored_handed(repo, values)
    for path, tree, targets, sources in repo.bulk_copies if found is None else ():
        if sources is not None and not any(_carries(source, accessor) for source in sources):
            continue
        if targets is None:
            found = (_shown(repo, path), 1, "code this cannot read")
            break
        kinds = [_method_target_kind(repo, path, tree, t, modules) for t in targets]
        live = [(k, t) for k, t in zip(kinds, targets) if k != "fresh"]
        if not live:
            continue
        if values.escape is None:
            counted = any(k == "module" or _holds_module(values, path, t) for k, t in live)
        else:
            counted = any(_provable_target(repo, values, path, tree, t, modules) for _k, t in live) or (
                sources is not None and any(_names_member(source, accessor) for source in sources)
            )
        if counted:
            found = (_shown(repo, path), targets[0].start_point[0] + 1, "a write that names no member")
            break
    cache[key] = found
    return found


def _fixed_key(member: Node) -> str | None:
    """The name a member expression reads by: ``F.isOn``, ``F["isOn"]``,
    ``F[0]``; None for a computed one."""
    from flag_cleanup import cross_file_ts

    if member.type == "member_expression":
        prop = member.child_by_field_name("property")
        return _text(prop) if prop is not None and prop.type in ("property_identifier", "private_property_identifier") else None
    index = member.child_by_field_name("index")
    if index is None:
        return None
    if index.type == "number":
        return _text(index)
    return cross_file_ts._string_value(index) if index.type == "string" else None


def _member_written(member: Node) -> bool:
    """Whether a member expression is written (an assignment's or update's
    target, a ``for … in/of`` or destructuring target) or deleted."""
    current = member
    while current.parent is not None and current.parent.type in _SEE_THROUGH:
        current = current.parent
    parent = current.parent
    if parent is not None and parent.type == "unary_expression" and _text(parent.children[0]) == "delete":
        return True
    return _written_target(member)


def _plain_read_pattern(pattern: Node) -> bool:
    """Whether an object pattern only reads members by fixed names other
    than ``default`` (``{ isOn, getAll: all, ...rest }``): no computed key."""
    for entry in pattern.named_children:
        if entry.type == "comment":
            continue
        if entry.type == "shorthand_property_identifier_pattern":
            if _text(entry) == "default":
                return False
        elif entry.type == "object_assignment_pattern":
            left = entry.child_by_field_name("left")
            if left is None or _text(left) == "default":
                return False
        elif entry.type == "pair_pattern":
            key = entry.child_by_field_name("key")
            if key is None or key.type not in ("property_identifier", "string") or _text(key).strip("'\"`") == "default":
                return False
        elif entry.type != "rest_pattern":
            return False
    return True


def _module_use(value: Node) -> tuple[str, Node]:
    """How a module value is used, against a whitelist: ``("safe", node)``
    as the object of a member read by a fixed name (``F.isOn``, a callee
    receiver ``F.m()``, ``F["x"]``), or a plain destructuring read;
    ``("alias", name)`` held by a ``const`` that is not exported;
    ``("default", member)`` for ``F.default`` (the exports object under
    interop, followed as a value); ``("handed", call)`` as an argument of a
    call or ``new``; ``("escape", node)`` for every other use. Casts and
    parentheses are seen through (they change no object)."""
    current = value
    while current.parent is not None and current.parent.type in _SEE_THROUGH:
        current = current.parent
    parent = current.parent
    if parent is None:
        return "escape", current
    kind = parent.type
    if kind in ("member_expression", "subscript_expression") and parent.child_by_field_name("object") == current:
        key = _fixed_key(parent)
        if key is None:
            return "escape", parent  # a computed index
        if _member_written(parent):
            # `F.name = v` writes one name, which the declaration scan judges
            # by name, and moves no object (a function it installs is
            # called with `this` the module: the `this` rule). Any other
            # write (`F.name += v`, `delete F.name`, a destructuring target)
            # is an escape.
            holder = parent
            while holder.parent is not None and holder.parent.type in _SEE_THROUGH:
                holder = holder.parent
            plain = (
                holder.parent is not None and holder.parent.type == "assignment_expression"
                and holder.parent.child_by_field_name("left") == holder and key != "default"
            )
            return ("safe", parent) if plain else ("escape", parent)
        if key == "default":
            return "default", parent
        return "safe", parent
    if kind == "variable_declarator" and parent.child_by_field_name("value") == current:
        declaration = parent.parent
        if declaration is not None and declaration.parent is not None and declaration.parent.type == "export_statement":
            return "escape", parent  # an exported holder: followed in no other file
        name = parent.child_by_field_name("name")
        if name is not None and name.type == "identifier" and _const_declarator(parent):
            return "alias", name
        if name is not None and name.type == "object_pattern" and _plain_read_pattern(name):
            return "safe", parent
        return "escape", parent
    holder = current
    while holder.parent is not None and holder.parent.type in _HOLDERS:
        holder = holder.parent  # `[F, s]`, `{ m: F }`, `...[F]`: still handed if the holder is an argument
    above = holder.parent
    if above is not None and above.type == "arguments" and above.parent is not None and above.parent.type in ("call_expression", "new_expression"):
        call = above.parent
        copy = _bulk_copy(call) if call.type == "call_expression" and holder == current else None
        if copy is not None and copy[0] is not None and any(t.start_byte == current.start_byte and t.end_byte == current.end_byte for t in copy[0]):
            return "escape", call  # a known copier's target: an escape, the copy judged with the others
        return "handed", call
    return "escape", parent


#: Expressions that hold a value as part of a bigger one: still handed when an argument.
_HOLDERS = frozenset(
    {"array", "object", "pair", "spread_element", "parenthesized_expression", "as_expression", "satisfies_expression",
     "non_null_expression", "type_assertion"}
)


def _names_module(repo: "_Repo", here: str, spec: str, modules: frozenset[str]) -> bool:
    """Whether a load of ``spec`` from ``here`` may be one of ``modules``.

    A relative specifier: one that names a folder counts when the folder has
    a ``package.json`` (its ``main`` may be the module) or its index resolves
    to the module or to nothing; a file counts when its last segment, before
    any dot, is a module's stem (:func:`_could_name`) and it resolves to the
    module or not at all. ``#name`` is read from the nearest
    ``package.json`` ``imports`` (every condition), and counts when any
    target may be the module or no entry maps it. Any other bare specifier
    counts when it resolves to the module, and, when it resolves to nothing,
    unless it names a Node built-in, a package a ``package.json`` in reach
    declares that is no package of the checkout, or a package installed
    under a ``node_modules`` above the file: an alias this cannot read
    (webpack, vite, babel) may map anything else to the module. Declared
    packages are excluded because a checkout in CI has no ``node_modules``:
    without that, every package import would be a module value. (A module
    re-exporting one, ``module.exports = require(…)``, needs no resolution
    here: that require is an escape in its own file.) Kept per run."""
    from flag_cleanup import ts_scope

    cache = repo.__dict__.setdefault("_names_module", {})
    folder = str(Path(here).parent)
    relative = spec.startswith((".", "/"))
    key = (folder if relative or spec.startswith("#") else _config_scope(repo, folder), spec, modules)
    if key in cache:
        return cache[key]
    repo_dir = repo.scope_files().repo_dir

    def lands(target: str | None) -> bool:
        return target is None or str(Path(target).resolve()) in modules

    if relative:
        joined = Path(spec) if spec.startswith("/") else Path(folder) / spec
        if joined.is_dir():
            found = (joined / "package.json").is_file() or lands(ts_scope.resolve(here, spec, repo_dir))
        else:
            linked = any(
                c.is_symlink() for c in (joined, *(joined.with_name(joined.name + e) for e in _EXTENSIONS))
            )  # `./flags-v2.js` linked to `flags.js`: named otherwise, the same file
            found = (linked or _could_name(spec, _module_stems(modules))) and lands(ts_scope.resolve(here, spec, repo_dir))
    elif spec.startswith("#"):
        targets = _package_imports(here, spec)
        found = targets is None or any(t.is_dir() or str(t.resolve()) in modules or not t.exists() for t in targets)
    else:
        target = ts_scope.resolve(here, spec, repo_dir)
        found = str(Path(target).resolve()) in modules if target is not None else not _known_package(repo, here, spec)
    cache[key] = found
    return found


def _known_package(repo: "_Repo", here: str, spec: str) -> bool:
    """Whether a bare specifier that resolves to no file names a package
    outside the checkout: a Node built-in, a dependency a ``package.json``
    from the file up declares that no ``package.json`` of the checkout is
    named after, or one installed in a ``node_modules`` above the file."""
    if spec.startswith("node:"):
        return True
    package = _package_name(spec)
    if package is None:
        return False
    if package in _NODE_BUILTINS:
        return True
    folder = Path(here).resolve().parent
    memo = repo.__dict__.setdefault("_package_facts", {})
    if "top" not in memo:
        memo["top"] = _checkout_top(repo.root)
        memo["workspace"] = frozenset(_workspace_packages(memo["top"]))
    if folder not in memo:
        memo[folder] = _dependencies_in_reach(memo["top"], here)
    if "local" not in memo:
        memo["local"] = _local_dependencies(memo["top"], memo["workspace"])
    if package in memo[folder] and package not in memo["workspace"] and package not in memo["local"]:
        return True
    cache = repo.__dict__.setdefault("_installed", {})
    if (folder, package) not in cache:
        cache[(folder, package)] = any((d / "node_modules" / package).exists() for d in (folder, *folder.parents))
    return cache[(folder, package)]


#: Dependency specs that point into the checkout (a plain path is npm's ``file:``).
_LOCAL_SPECS = ("workspace:", "file:", "link:", "portal:", "./", "../", "/", "~/")


def _local_dependencies(top: Path, workspace: frozenset[str]) -> frozenset[str]:
    """Every dependency name any ``package.json`` of the checkout maps to a
    local package (``workspace:``, ``file:``, ``link:``, ``portal:``, or
    ``npm:<name>`` of a package of the checkout): such a name is a file of
    the checkout under another name, never a package outside it."""
    found: set[str] = set()
    for directory in _workspace_package_dirs(top):
        for name, spec in _declared_dependencies(_manifest(directory / "package.json")).items():
            if spec.startswith(_LOCAL_SPECS) or (spec.startswith("npm:") and _package_name(spec) in workspace):
                found.add(name)
    return frozenset(found)


def _workspace_package_dirs(top: Path) -> list[Path]:
    """Every folder of the checkout holding a ``package.json``, named or not."""
    found: list[Path] = []
    for current, directories, files in os.walk(top):
        directories[:] = [
            d for d in directories
            if d not in {"node_modules", ".git", ".worktrees", ".claude"} and not (Path(current) / d / ".git").exists()
        ]
        if "package.json" in files:
            found.append(Path(current))
    return found


def _package_imports(here: str, spec: str) -> list[Path] | None:
    """The files a ``#name`` specifier may load, from the nearest
    ``package.json`` with an ``imports`` field (exact key or ``*`` pattern,
    every condition's target), or None when no entry maps it or it maps to a
    package."""
    folder = Path(here).resolve().parent
    for directory in (folder, *folder.parents):
        manifest = directory / "package.json"
        if not manifest.is_file():
            continue
        imports = (_manifest(manifest) or {}).get("imports")
        if not isinstance(imports, dict):
            continue
        targets: list[str] = []
        for pattern, target in imports.items():
            if not isinstance(pattern, str):
                continue
            if pattern == spec:
                targets += _strings_in(target)
            elif "*" in pattern:
                head, _, tail = pattern.partition("*")
                if spec.startswith(head) and spec.endswith(tail) and len(spec) >= len(head) + len(tail):
                    middle = spec[len(head):len(spec) - len(tail)]
                    targets += [t.replace("*", middle) for t in _strings_in(target)]
        if not targets:
            return None
        found: list[Path] = []
        for target in targets:
            if not target.startswith("."):
                return None  # a package: followed no further
            base = (directory / target).resolve()
            candidates = [base] + [base.with_name(base.name + ext) for ext in (".js", ".ts", ".tsx", ".mjs", ".cjs", ".mts", ".cts", ".jsx")]
            found.append(next((c for c in candidates if c.is_file()), base))
        return found
    return None


def _strings_in(value: object) -> list[str]:
    """Every string in a ``package.json`` target (a string, a conditions object, an array)."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [s for v in value.values() for s in _strings_in(v)]
    if isinstance(value, list):
        return [s for v in value for s in _strings_in(v)]
    return []


def _component_escapes(repo: "_Repo", modules: frozenset[str]) -> list[tuple[str, int]]:
    """Where a component file (``.vue``, ``.svelte``, ``.astro``, ``.mdx``),
    which the scan does not parse, may hold one of ``modules`` whole: a
    namespace or default import, a ``require`` or ``import()`` of a specifier
    ending in its name, or any loader by a computed name. Read as text."""
    from flag_cleanup.piranha_runner import _SKIP_DIRS, source_files

    texts = repo.__dict__.get("_component_texts")
    if texts is None:
        texts = []
        if repo.root.is_dir():
            for path in source_files(repo.root, (*_FOREIGN_SUFFIXES, ".html", ".htm"), _SKIP_DIRS):
                try:
                    texts.append((path, path.read_text(encoding="utf-8", errors="replace")))
                except OSError:
                    texts.append((path, "require.cache"))
        repo._component_texts = texts  # type: ignore[attr-defined]
    found: list[tuple[str, int]] = []
    stems = set()
    for module in modules:
        stem = Path(module).name.split(".", 1)[0]
        stems.add(Path(module).parent.name if stem == "index" else stem)
    whole = re.compile(
        r"""(?:import\s+(?:\*\s*as\s+[\w$]+|[\w$]+)\s*(?:,\s*(?:\{[^}]*\}|\*\s*as\s+[\w$]+))?\s*from|require\s*\(|import\s*\(|export\s*\*\s*as\s+[\w$]+\s*from)"""
        r"""\s*['"`][^'"`]*\b(?:""" + "|".join(re.escape(s) for s in sorted(stems)) + r""")(?:\.[\w.]+)?['"`]"""
    ) if stems else None
    loaders = re.compile(r"require\.cache|require\.context|import\.meta\.glob|__webpack_require__|\bcreateRequire\b|require\s*\(\s*[^'\"`\s)]")
    for path, text in texts:
        match = (whole.search(text) if whole is not None else None) or loaders.search(text)
        if match is not None:
            found.append((_shown(repo, str(path)), text.count("\n", 0, match.start()) + 1))
    return found


def _fresh_this_write(node: Node) -> bool:
    """Whether ``node`` writes a member of ``this`` in the constructor of a
    class that extends nothing (``constructor({ isOn }) { this.isOn = isOn }``),
    arrows on the way looked through: ``this`` is then the object ``new`` has
    just made, which no import, ``require`` or exports object can be. A
    derived class's ``this`` is what its base constructor returned, and a
    plain function's is whatever it is called on, so neither is one."""
    if node.type not in _ASSIGNMENTS:
        return False
    left = node.child_by_field_name("left")
    while left is not None and left.type in _SEE_THROUGH:
        left = _unwrap_once(left)
    if left is None or left.type != "member_expression":
        return False
    obj = left.child_by_field_name("object")
    return obj is not None and obj.type == "this" and _fresh_this(obj)


def _fresh_this(this: Node) -> bool:
    """Whether ``this`` (the node) is the instance ``new`` just made: it sits
    in the constructor of a class that extends nothing, arrows on the way
    looked through (see :func:`_fresh_this_write`)."""
    current = this.parent
    while current is not None and current.type not in _FUNCTION_NODES and current.type != "class_static_block":
        current = current.parent
    while current is not None and current.type == "arrow_function":
        current = current.parent
        while current is not None and current.type not in _FUNCTION_NODES and current.type != "class_static_block":
            current = current.parent
    if current is None or current.type != "method_definition" or _name_of(current) != "constructor":
        return False
    body = current.parent
    cls = body.parent if body is not None and body.type == "class_body" else None
    return (
        cls is not None
        and cls.type in ("class_declaration", "class", "abstract_class_declaration")
        and not any(c.type == "class_heritage" for c in cls.children)
        and not any(c.type == "static" for c in current.children)
    )


def _write_of(node: Node, name: str) -> tuple[str, Node | None] | None:
    """How ``node`` writes ``name``, when it does: ``("binding", value)`` for
    ``name = value`` (``||=`` and friends too), ``("member", value)`` for
    ``x.name = value``, ``x["name"] = value`` (or any key
    :func:`_static_key` spells as the name),
    ``Object.defineProperty(x, "name", desc)`` (the value is then the
    descriptor). A write whose key cannot be read (``x[k] = v``) adds no
    declaration, and no declaration it could replace is exempt
    (:func:`_const_declarator`). A destructuring assignment or a ``for … of``
    / ``for … in`` that writes a member of the name writes what nothing here
    can read (``[o.name] = [f]``, ``for (o.name of fs)``)."""
    if node.type == "for_in_statement":
        left = node.child_by_field_name("left")
        if left is None or any(c.type in ("const", "let", "var") for c in node.children):
            return None
        return _pattern_write(left, name)
    if node.type in _ASSIGNMENTS:
        left = node.child_by_field_name("left")
        while left is not None and left.type in _SEE_THROUGH:
            left = _unwrap_once(left)  # `(isOn as any) = …` writes `isOn`
        value = node.child_by_field_name("right")
        if left is None:
            return None
        if left.type in ("object_pattern", "array_pattern"):
            # `[o.isOn] = [f]`, `({ isOn } = src)`, `[isOn] = [f]`: what it
            # writes cannot be read here.
            return _pattern_write(left, name)
        if left.type == "identifier":
            return ("binding", value) if _text(left) == name else None
        if left.type == "member_expression":
            prop = left.child_by_field_name("property")
            return ("member", value) if prop is not None and _text(prop) == name else None
        if left.type == "subscript_expression":
            # `x["name"]`, ``x[`name`]``, `x[K]` with `const K = "name"` (:func:`_static_key`)
            return ("member", value) if _static_key(left.child_by_field_name("index")) == name else None
        return None
    if node.type == "call_expression" and _callee_text(node) == "Reflect.set":
        # `Reflect.set(o, "name", v)`: `v` itself is written.
        args = node.child_by_field_name("arguments")
        items = [c for c in args.named_children if c.type != "comment"] if args is not None else []
        if len(items) < 2 or _static_key(items[1]) != name:
            return None
        return ("member", items[2] if len(items) > 2 else None)
    if node.type == "call_expression" and _callee_text(node) in _DEFINE_PROPERTY:
        args = node.child_by_field_name("arguments")
        items = [c for c in args.named_children if c.type != "comment"] if args is not None else []
        if len(items) < 2 or _static_key(items[1]) != name:
            return None
        return ("member", items[2] if len(items) > 2 else None)
    return None


def _pattern_write(target: Node, name: str) -> tuple[str, Node | None] | None:
    """How ``target`` (a destructuring assignment pattern, or a ``for … of`` /
    ``for … in`` left side) writes ``name``, with a value nothing here can
    read: ``("binding", None)`` for the name itself (``[isOn] = …``,
    ``({ isOn } = …)``, ``({ a: isOn } = …)``, ``for (isOn of …)``),
    ``("member", None)`` for a member of that name (``[o.isOn] = …``)."""
    binding = False
    for node in ts_syntax._walk(target):
        if node.type == "shorthand_property_identifier_pattern" and _text(node) == name:
            binding = True
        elif node.type == "identifier" and _text(node) == name:
            parent = node.parent
            if parent is None or parent.type in ("member_expression", "subscript_expression", "call_expression", "arguments"):
                continue  # an object or index of a member target, not a target
            if parent.type == "assignment_pattern" and parent.child_by_field_name("left") != node:
                continue  # a default value, read
            if parent.type == "object_assignment_pattern" and parent.child_by_field_name("left") != node:
                continue
            binding = True
        if node.type == "member_expression":
            prop = node.child_by_field_name("property")
            if prop is not None and _text(prop) == name:
                return ("member", None)
        elif node.type == "subscript_expression":
            if _static_key(node.child_by_field_name("index")) == name:
                return ("member", None)
    return ("binding", None) if binding else None


def _named_entry(node: Node, accessors) -> tuple[str, Node | None] | None:
    """``(name, value)`` when ``node`` gives a value a key that is one of
    ``accessors``: a JSX attribute (``isOn={v}``; a bare or string attribute
    holds no function) or a two-element array whose first element is the
    name as a string (``["isOn", v]``, an entry ``Object.fromEntries`` or a
    ``Map`` keys by it)."""
    named = [c for c in node.named_children if c.type != "comment"]
    if node.type == "jsx_attribute":
        if not named or _text(named[0]) not in accessors:
            return None
        value = named[1] if len(named) > 1 else None
        if value is None or value.type != "jsx_expression":
            return None
        inner = [c for c in value.named_children if c.type != "comment"]
        return _text(named[0]), (inner[0] if inner else None)
    if len(named) != 2 or named[0].type != "string":
        return None
    key = _text(named[0])[1:-1]
    return (key, named[1]) if key in accessors else None


def _declared_scope(declaration: Node) -> Node | None:
    """The node a declaration's name is certainly visible throughout: a
    ``let``/``const``'s enclosing block or statement, a ``var``'s enclosing
    function (or the file), a ``function`` declaration's enclosing block.
    An ``export`` around one is looked through."""
    if declaration.type == "variable_declarator":
        holder = declaration.parent
        if holder is None:
            return None
        if holder.type == "variable_declaration":  # `var`
            current = holder.parent
            while current is not None and current.type not in _FUNCTION_NODES and current.type != "program":
                current = current.parent
            return current
        scope = holder.parent
    else:
        scope = declaration.parent
    if scope is not None and scope.type == "export_statement":
        scope = scope.parent
    return scope


#: Values a declarator names after its binding (``SetFunctionName`` by inference).
_NAMED_BY_INFERENCE = frozenset({"arrow_function", "function_expression", "function", "generator_function", "class"})
#: What a destructuring pattern nests in; the first other ancestor is what binds it.
_PATTERN_NODES = frozenset(
    {"object_pattern", "array_pattern", "pair_pattern", "assignment_pattern", "object_assignment_pattern", "rest_pattern"}
)
#: Where a pattern DECLARES its names (an assignment pattern only writes them).
_DECLARING = frozenset(
    {"variable_declarator", "required_parameter", "optional_parameter", "formal_parameters", "catch_clause",
     "arrow_function", "for_in_statement"}
)


def _binder_site(node: Node) -> Node | None:
    """The node that DECLARES ``node`` (an ``identifier`` or a shorthand
    ``{ name }`` pattern) as a destructured name or a parameter, or ``None``.

    Every binder a pattern holds counts, however deep: a renamed pair
    (``{ a: name }``), an array element, a rest element, a nested pattern, a
    pattern or parameter with a default. So do a plain parameter (of a
    function that has a body: a signature or a function type binds no
    value), a single arrow parameter, a ``catch`` binding and a declared
    ``for … of`` / ``for … in`` variable. A declarator's own plain name is
    not one (it is judged on its value), and neither is a default value or
    a pattern that only WRITES its names (``[name] = …``, judged as a write)."""
    current = node
    while True:
        parent = current.parent
        if parent is None:
            return None
        kind = parent.type
        if kind == "pair_pattern":
            if parent.child_by_field_name("value") != current:
                return None
        elif kind in ("assignment_pattern", "object_assignment_pattern"):
            if parent.child_by_field_name("left") != current:
                return None
        elif kind in ("array_pattern", "object_pattern", "rest_pattern"):
            pass
        elif kind in ("required_parameter", "optional_parameter"):
            if parent.child_by_field_name("pattern") != current:
                return None
            return parent if _has_body(parent.parent) else None
        elif kind == "formal_parameters":
            return parent if _has_body(parent) else None
        elif kind in ("arrow_function", "catch_clause"):
            return parent if parent.child_by_field_name("parameter") == current else None
        elif kind == "for_in_statement":
            declared = any(c.type in ("const", "let", "var") for c in parent.children)
            return parent if declared and parent.child_by_field_name("left") == current else None
        elif kind == "variable_declarator":
            name = parent.child_by_field_name("name")
            return parent if name == current and current != node else None
        else:
            return None
        current = parent


def _has_body(parameters: Node | None) -> bool:
    """Whether ``parameters`` (a ``formal_parameters``) belong to a function
    that runs: not a signature, an overload or a function type."""
    owner = parameters.parent if parameters is not None and parameters.type == "formal_parameters" else None
    return owner is not None and owner.type in _FUNCTION_NODES and owner.child_by_field_name("body") is not None


def _binder_default(node: Node) -> Node | None:
    """The default a binder takes when its value is ``undefined``
    (``[name = d]``, ``{ a: name = d }``, ``{ name = d }``, ``(name = d)``),
    seen through parentheses and casts."""
    parent = node.parent
    value = None
    if parent is not None and parent.type in ("assignment_pattern", "object_assignment_pattern"):
        if parent.child_by_field_name("left") == node:
            value = parent.child_by_field_name("right")
    elif parent is not None and parent.type in ("required_parameter", "optional_parameter"):
        if parent.child_by_field_name("pattern") == node:
            value = parent.child_by_field_name("value")
    while value is not None and value.type in _SEE_THROUGH:
        value = _unwrap_once(value)
    return value


def _parameter_property(site: Node) -> bool:
    """``constructor(private isOn: …)``: the parameter is also a field."""
    return site.type in ("required_parameter", "optional_parameter") and any(
        c.type in ("accessibility_modifier", "override_modifier", "readonly") for c in site.children
    )


def _for_in_key(statement: Node, target: Node | None) -> bool:
    """Whether ``statement`` is a ``for … in`` that DECLARES ``target``, its
    whole left side, as its key, a string: ``for (const isOn in o)``. A
    pattern destructures the key (and a default fills what it lacks), and an
    Annex B initializer (``for (var isOn = f in o)``) stays when there is no
    key: neither counts."""
    if target is None or statement.type != "for_in_statement" or statement.child_by_field_name("left") != target:
        return False
    operator = statement.child_by_field_name("operator")
    if operator is None or operator.type != "in" or statement.child_by_field_name("value") is not None:
        return False
    return target.type == "identifier" and any(c.type in ("const", "let", "var") for c in statement.children)


def _binder_possibly_async(node: Node, site: Node, written: Callable[[Node], bool | None]) -> bool | None:
    """Whether a destructured or parameter binder may hold an async function.

    Its value is handed in, so it may be anything, unless it is a plain
    parameter whose declared type says what it holds: a function type that
    returns a primitive, or a primitive (which no read calls). A default
    that ``written`` (:func:`_written_value_possibly_async`) finds possibly
    async still counts."""
    plain = site.type in ("required_parameter", "optional_parameter") and site.child_by_field_name("pattern") == node
    annotation = site.child_by_field_name("type") if plain else None
    if annotation is None or _jsdoc_promise(site):
        return True
    default = _binder_default(node)
    if default is not None and written(default):
        return True
    if _sync_function_annotation(annotation):
        return None if default is None else False
    return None if _primitive_return(annotation) else True


def _unescaped_local(node: Node, name: str, memo: dict | None = None, module: bool = False) -> bool:
    """Whether ``node`` binds ``name`` inside a function in a way no property
    named ``name`` can ever hold: a declarator or a destructured declaration
    whose enclosing function holds no shorthand ``{ name }`` object property,
    and whose value is not a function or class the binding NAMES.

    A function value carries its name (``Function.prototype.name``), and that
    name can become a key (``registry[f.name] = f``,
    ``module.exports[f.name] = f``, ``Object.fromEntries([[f.name, f]])``)
    wherever the value goes. A function declaration, and a declarator whose
    initializer is an arrow, function or class expression (named by
    inference: ``const isOn = async () => …`` has ``.name === "isOn"``), are
    therefore never left out. A destructured value or a declarator holding
    anything else got its name, if any, where it was made, and that place is
    judged on its own.

    A read through a receiver (``client.name(...)``) calls a property. A
    binding's value reaches a property named ``name`` through a construct
    naming ``name`` at the property (a pair, a write, ``defineProperty``),
    each judged as a declaration of its own, or through one that turns the
    BINDING's name into the property's: a shorthand ``{ name }``, an export
    (a module's namespace object) or a classic script's top-level binding
    (the global object). The last two need a binding outside every function;
    the first is looked for in the function, which holds every use of the
    binding. A computed key reaches any property whatever its value's name,
    and is the residue the name-wide scan already has. The caller excludes a
    file that can rebind by reflection (``eval``, ``with``).

    A binding outside every function counts as local only in a ``module``
    (the caller's proof that the file is not a classic script), only where
    nothing but plain statements holds it (no namespace, ``declare``, class
    or ``export``), and only when no export names it and no shorthand
    ``{ name }`` appears anywhere in the file: a module binding is visible
    only inside its module. A TS import alias (``import name = N.x``) is
    judged as a declarator is: its value got its name where it was made."""
    if node.type in ("shorthand_property_identifier_pattern", "identifier"):
        site = _binder_site(node)
        if site is None or site.type not in _DECLARING:
            return False  # `({ isOn } = o)` writes a name declared elsewhere
        if _parameter_property(site):
            return False  # `constructor(private isOn: …)` declares a field too
        default = _binder_default(node)
        if default is not None and default.type in _NAMED_BY_INFERENCE:
            # `[isOn = () => …]`, `{ isOn = () => … }`, `(isOn = () => …)`:
            # the default is named `isOn`, async or not, and so is a value
            # handed in under a computed key or renamed by `defineProperty`.
            return False
    elif node.type == "import_alias":
        pass  # `import isOn = N.load`: the entity was named where it was declared
    elif node.type != "variable_declarator":
        return False  # a function declaration is named after the binding
    else:
        value = node.child_by_field_name("value")
        while value is not None and value.type in _SEE_THROUGH:
            value = _unwrap_once(value)
        if value is not None and value.type in _NAMED_BY_INFERENCE:
            return False  # `const isOn = async () => …`: the value is named `isOn`
    function = _enclosing_function(node)
    if function is None:
        return module and _module_local(node, name, memo)
    return name not in _shorthand_names(function, memo)


#: What may hold a module-level binding that no property can reach: plain
#: statements and the declaration itself. A namespace, an ambient
#: (``declare``) block, a class or an ``export`` is not on the list.
_MODULE_HOLDERS = _PATTERN_NODES | {
    "program", "statement_block", "lexical_declaration", "variable_declaration", "variable_declarator",
    "if_statement", "else_clause", "try_statement", "catch_clause", "finally_clause", "for_statement",
    "for_in_statement", "while_statement", "do_statement", "labeled_statement", "switch_statement",
    "switch_body", "switch_case", "switch_default",
}


def _module_local(node: Node, name: str, memo: dict | None) -> bool:
    """Whether a binding outside every function of a module is one no
    property can hold (see :func:`_unescaped_local`)."""
    current: Node | None = node.parent
    root = None
    while current is not None:
        if current.type not in _MODULE_HOLDERS:
            return False
        if current.type == "program":
            root = current
        current = current.parent
    if root is None or name in _shorthand_names(root, memo):
        return False
    key = ("computed-store", root.start_byte, root.end_byte)
    if memo is not None and key not in memo:
        memo[key] = _computed_store(root)
    if (memo[key] if memo is not None else _computed_store(root)):
        return False
    for statement in root.named_children:
        if statement.type != "export_statement" or statement.child_by_field_name("declaration") is not None:
            continue  # a declaration an `export` holds is excluded above
        if statement.child_by_field_name("source") is not None:
            continue  # `export { a } from "./m"` names another module's bindings
        if any(n.type == "identifier" and _text(n) == name for n in ts_syntax._walk(statement)):
            return False  # `export { isOn }`, `export { isOn as x }`, `export default isOn`, `export = isOn`
    return True


def _literal_key(node: Node | None) -> bool:
    return node is not None and node.type in ("string", "number")


def _string_consts(tree: Node) -> frozenset[str]:
    """The names a ``const`` of the file initialises with a string or a
    template literal: the only identifiers :func:`_static_key` resolves."""
    memo = source_index.run_memo("ts_async_reads.string_consts")
    # Every caller climbs to its own Python object for the same root, so the node's own id is the key
    # and `==` the test. The memo keeps the node, and with it the tree: its id is never given to another file.
    if memo is not None and tree.id in memo and memo[tree.id][0] == tree:
        return memo[tree.id][1]
    names: set[str] = set()
    for node in ts_syntax._walk(tree):
        if node.type == "variable_declarator" and _const_declarator(node):
            name, value = node.child_by_field_name("name"), node.child_by_field_name("value")
            while value is not None and value.type in _SEE_THROUGH:
                value = _unwrap_once(value)
            if name is not None and name.type == "identifier" and value is not None and value.type in ("string", "template_string"):
                names.add(_text(name))
    found = frozenset(names)
    if memo is not None:
        memo[tree.id] = (tree, found)
    return found


def _static_key(node: Node | None, depth: int = 0) -> str | None:
    """The name a key or index spells by its syntax, else None: a property
    name, a string, a template with no substitution (``o[`isOn`]``), a number,
    a computed key of one of those (``{ ['isOn']: v }``), or an identifier
    bound once, by a ``const``, to one (``const K = 'isOn'; o[K] = v``)."""
    from flag_cleanup import cross_file_ts, ts_scope

    while node is not None and node.type in _SEE_THROUGH:
        node = _unwrap_once(node)
    if node is None or depth > 4:
        return None
    kind = node.type
    if kind in ("property_identifier", "shorthand_property_identifier", "private_property_identifier", "number"):
        return _text(node)
    if kind == "string":
        value = cross_file_ts._string_value(node)
        return value if value is not None else _text(node)[1:-1]
    if kind == "template_string":
        if any(c.type == "template_substitution" for c in node.named_children):
            return None
        return _text(node)[1:-1]
    if kind == "computed_property_name":
        inner = next((c for c in node.named_children if c.type != "comment"), None)
        return _static_key(inner, depth + 1)
    if kind == "identifier":
        tree = node
        while tree.parent is not None:
            tree = tree.parent
        if _text(node) not in _string_consts(tree):
            return None  # no `const` of the file holds a string under that name
        binders = ts_scope.bindings(tree, _text(node))
        holder = binders[0].parent if len(binders) == 1 else None
        if holder is None or holder.type != "variable_declarator" or holder.child_by_field_name("name") != binders[0]:
            return None
        if not _const_declarator(holder):
            return None
        value = holder.child_by_field_name("value")
        while value is not None and value.type in _SEE_THROUGH:
            value = _unwrap_once(value)
        if value is None or value.type not in ("string", "template_string"):
            return None
        return _static_key(value, depth + 1)
    return None


#: Through which a write target is still the target: patterns, parentheses, casts.
_TARGET_HOLDERS = _PATTERN_NODES | {
    "parenthesized_expression", "non_null_expression", "as_expression", "satisfies_expression", "type_assertion",
    "array", "object", "pair", "spread_element",
}
#: Calls that store a value under a key they are handed, or build an object from entries.
_KEYED_STORES = _KEYED_WRITERS | {"Object.defineProperties", "Object.fromEntries"}


def _written_target(node: Node) -> bool:
    """Whether ``node`` is (inside a pattern) what an assignment, compound
    assignment, update or ``for … in/of`` writes."""
    current = node
    while current.parent is not None and current.parent.type in _TARGET_HOLDERS:
        current = current.parent
    parent = current.parent
    if parent is None:
        return False
    if parent.type in _ASSIGNMENTS or parent.type == "for_in_statement":
        return parent.child_by_field_name("left") == current
    return parent.type == "update_expression"


def _computed_store(root: Node) -> bool:
    """Whether the file stores ANY value under a key it computes. Checked
    whole-file and whatever the value, so that no way of reaching a value
    (a sequence, a ternary, ``||``, ``.bind``, a helper) has to be followed:

    - a computed key (``{ [k]: v }``, ``class C { [k] = v }``, a computed
      descriptor key);
    - a write to a subscript whose index is not a literal (``o[k] = v``,
      ``o[k] ??= v``, ``[o[k]] = [v]``, ``for (o[k] of vs)``, ``o[k]++``);
    - ``Reflect.set``, ``Reflect.defineProperty`` or ``Object.defineProperty``
      with a key that is not a literal, ``Object.defineProperties`` with a
      descriptor map that is not an object literal, and ``Object.fromEntries``;
    - a ``Map`` built from entries, or any ``.set(k, …)`` whose key is not a literal."""
    for node in ts_syntax._walk(root):
        kind = node.type
        if kind == "computed_property_name":
            return True
        if kind == "subscript_expression":
            if not _literal_key(node.child_by_field_name("index")) and _written_target(node):
                return True
        elif kind == "new_expression":
            constructor = node.child_by_field_name("constructor")
            args = node.child_by_field_name("arguments")
            if constructor is not None and _text(constructor) in ("Map", "WeakMap") and args is not None and args.named_children:
                return True
        elif kind == "call_expression":
            callee = _callee_text(node)
            args = node.child_by_field_name("arguments")
            items = [c for c in args.named_children if c.type != "comment"] if args is not None else []
            if callee in _KEYED_STORES:
                if callee == "Object.fromEntries":
                    return True
                if callee == "Object.defineProperties":
                    if len(items) < 2 or items[1].type != "object":
                        return True
                elif len(items) < 2 or not _literal_key(items[1]):
                    return True
            function = node.child_by_field_name("function")
            prop = function.child_by_field_name("property") if function is not None and function.type == "member_expression" else None
            if prop is not None and _text(prop) == "set" and (not items or not _literal_key(items[0])):
                return True
    return False


def _stem(name: str) -> str:
    """A file name without any extension: ``b.ts``, ``b.js`` and ``b.min.js`` are all ``b``."""
    return name.split(".", 1)[0] or name


_VALUE_DECLARATIONS = frozenset(
    {"lexical_declaration", "variable_declaration", "function_declaration", "generator_function_declaration",
     "class_declaration", "abstract_class_declaration"}
)


def _type_marked(node: Node) -> bool:
    """``import type …``, ``export type { … }``, ``import { type X }``."""
    return any(c.type == "type" for c in node.children)


def _top_value_names(tree: Node) -> set[str]:
    """The names the file's top-level value declarations bind (not a type, an
    interface, an enum, a namespace or an ambient declaration)."""
    names: set[str] = set()
    for child in tree.named_children:
        node = child.child_by_field_name("declaration") if child.type == "export_statement" else child
        if node is None or node.type not in _VALUE_DECLARATIONS:
            continue
        if node.type in ("lexical_declaration", "variable_declaration"):
            for declarator in node.named_children:
                pattern = declarator.child_by_field_name("name") if declarator.type == "variable_declarator" else None
                if pattern is not None:
                    names.update(_text(n) for n in ts_syntax._walk(pattern)
                                 if n.type in ("identifier", "shorthand_property_identifier_pattern"))
        elif (name := _name_of(node)) is not None:
            names.add(name)
    return names


def _module_syntax_survives(tree: Node) -> bool:
    """Whether the file keeps module syntax however it is compiled.

    A compiler erases type-only syntax (``import type``, ``export type``,
    ``export interface``, an ``export { T }`` of a type) and an import used
    only in types, and ``--module preserve`` then emits a classic script. What
    survives: a side-effect import, an import binding used as a value, an
    exported value declaration, ``export default`` of a value, ``export =``,
    or an ``export { x }`` of a top-level value declaration."""
    imported: set[str] = set()
    for child in tree.named_children:
        if child.type == "import_statement":
            if _type_marked(child):
                continue
            clause = next((c for c in child.named_children if c.type in ("import_clause", "import_require_clause")), None)
            if clause is None:
                return True  # `import './polyfill'`
            for node in ts_syntax._walk(clause):
                if node.type == "import_specifier":
                    if not _type_marked(node):
                        local = node.child_by_field_name("alias") or node.child_by_field_name("name")
                        if local is not None:
                            imported.add(_text(local))
                elif node.type == "identifier" and node.parent is not None and node.parent.type in (
                    "import_clause", "namespace_import", "import_require_clause"
                ):
                    imported.add(_text(node))
        elif child.type == "export_statement":
            if _type_marked(child):
                continue
            declaration = child.child_by_field_name("declaration")
            if declaration is not None:
                if declaration.type in _VALUE_DECLARATIONS or (
                    any(c.type == "default" for c in child.children) and declaration.type not in (
                        "interface_declaration", "type_alias_declaration", "ambient_declaration"
                    )
                ):
                    return True
                continue
            if any(c.type in ("default", "=") for c in child.children):
                return True  # `export default <expression>`, `export = x`
            if child.child_by_field_name("source") is not None:
                continue  # a re-export may be of types only
            clause = next((c for c in child.named_children if c.type == "export_clause"), None)
            if clause is not None:
                values = _top_value_names(tree)
                for spec in clause.named_children:
                    local = spec.child_by_field_name("name")
                    if spec.type == "export_specifier" and not _type_marked(spec) and local is not None and _text(local) in values:
                        return True
    if not imported:
        return False
    for node in ts_syntax._walk(tree):
        if node.type in ("identifier", "shorthand_property_identifier") and _text(node) in imported:
            holder = node.parent
            while holder is not None and holder.type not in ("import_statement", "program"):
                holder = holder.parent
            if holder is not None and holder.type == "import_statement":
                continue
            if not _in_type(node):
                return True
    return False


def _es_module(path: Path, tree: Node, scripts: Callable[[], frozenset[str]]) -> bool:
    """Whether the file is a module, never a classic script whose top-level
    bindings the global scope holds: module syntax that survives compilation
    (:func:`_module_syntax_survives`), and no HTML ``<script src>`` of the
    checkout loads a file of the same stem (``b.ts`` compiles to ``dist/b.js``:
    the output directory and extension are not mapped, so any stem match
    counts). An extension alone (``.mjs``, ``.mts``) proves nothing: a classic
    loader (``importScripts``, a classic ``Worker``, an injected ``<script>``)
    runs such a file as a script."""
    if _stem(path.name) in {_stem(n) for n in scripts()}:
        return False
    return _module_syntax_survives(tree)


def _shorthand_names(function: Node, memo: dict | None) -> frozenset[str]:
    """Every name a shorthand ``{ name }`` property spells in ``function``,
    once per function (``memo`` is per file: a function with many binders
    is walked once, not once per binder)."""
    key = (function.start_byte, function.end_byte, function.type)
    if memo is not None and key in memo:
        return memo[key]
    found = frozenset(_text(n) for n in ts_syntax._walk(function) if n.type == "shorthand_property_identifier")
    if memo is not None:
        memo[key] = found
    return found


def _bound_anywhere(tree: Node, name: str) -> bool:
    from flag_cleanup import ts_scope

    return bool(ts_scope.bindings(tree, name))


def _possibly_async(
    node: Node,
    sync_call: Callable[[Node], bool] | None = None,
    imported_double: Callable[[Node], bool] | None = None,
    not_callable: Callable[[Node], bool] | None = None,
    boolean_leaf: Callable[[Node], str | None] | None = None,
    checked_value: Callable[[Node], bool] | None = None,
) -> bool | None:
    """Whether a declaration of the name is, or could be, async. None: says nothing.

    Possibly async UNLESS it has an explicit return type that is ``boolean`` or
    another primitive (or a union of them), or is a non-``async`` function
    whose every returned expression is certainly a primitive or, given
    ``sync_call``, a call it proves returns no Promise
    (:func:`_audited_sync_call`). A value that is a reference, any other call,
    an alias or a returned local, or a ternary or ``&&`` with such an arm, all
    count as possibly async.

    A function with an empty body says nothing (:func:`_does_nothing`): its
    call runs no code and gives ``undefined``.

    A ``const`` whose value cannot be a function says nothing, since no read
    calls it and nothing can replace it: one ``not_callable`` proves
    (:func:`_not_callable`), or one whose declared type is a primitive
    (``const enabled: boolean = …``). Neither does a property or field whose
    value is a primitive (``{ enabled: true }``), nor a member or
    field typed with a primitive (``enabled: boolean``): none holds a
    function, and a write that gives it one is judged where it is written
    (:func:`_write_of`). Every other declaration of the name counts.
    """
    if node.type in _VALUE_KINDS:
        value = node.child_by_field_name("value")
        annotation = node.child_by_field_name("type")
        if _is_test_double(value, imported_double):
            return None
        ftype = _whole_function_type(annotation)
        # `((k) => …) as T`, `satisfies T`, `!`, `<T>(…)`: erased when compiled,
        # so the function they wrap is the value. Their type is no evidence.
        function = _unwrapped(value) if value is not None else None
        if function is not None and function.type in _FUNCTION_VALUES:
            subject = function
            if annotation is not None and not (_has_async_token(function) or _jsdoc_promise(node)):
                # `const isEnabled: (k: string) => R = (k) => …`: a primitive R
                # decides; else the body does when the binding is a `const`
                # and R names no Promise (:func:`_body_decides`).
                if _sync_function_annotation(annotation) and not (_unchecked(node, value) or _asserts_type(value)):
                    return False
                if ftype is not None:
                    declared = ftype.child_by_field_name("return_type")
                    if _body_decides(node, declared):
                        return not _returns_only_booleans(function, sync_call, boolean_leaf)
                    return True
                if _function_type(annotation) is not None:
                    return True  # a union, an object or a generic of function types proves nothing
        else:
            if _sync_function_annotation(annotation) and not (_unchecked(node, value) or _asserts_type(value)) and (
                # An `any` passes every annotation: the value's roots must be
                # ones the compiler checked (:meth:`_Repo.checked_value`).
                value is None or (checked_value is not None and checked_value(value))
            ):
                return _jsdoc_promise(node)
            if _function_type(annotation) is not None:
                return True  # a function type inside a union, an object, a generic or an alias
            if annotation is None and value is None:
                return None
            if (
                node.type in ("property_signature", "public_field_definition")
                and annotation is not None
                and _primitive_return(annotation)
                and (value is None or _certainly_boolean(value))
            ):
                # `isOn: boolean` in an interface, an object type or a class:
                # a member typed with a primitive holds no function, and a
                # signature creates no value at all. A function a write puts
                # there is judged at the write. A field's initializer must
                # agree (`isOn: boolean = (async () => true) as any` does not).
                return None
            if node.type in ("pair", "public_field_definition") and annotation is None and _certainly_boolean(value):
                # `{ isOn: true }`, `isOn = false`: no function, and a write
                # that replaces it is a declaration of its own. Not an object
                # (`defineProperties(o, { isOn: { value: f } })` reads it as a
                # descriptor), nor a name bound to one.
                return None
            if _const_declarator(node):
                if annotation is not None and _primitive_return(annotation):
                    return None  # `const enabled: boolean = …`: never called
                if annotation is None and not_callable is not None and not_callable(value):
                    return None  # `const enabled = opts.enabled !== false`: never called
            return True
    else:
        subject = node
    if _has_async_token(subject) or _jsdoc_promise(node):
        return True
    if _does_nothing(subject):
        return None
    rtype = subject.child_by_field_name("return_type")
    if rtype is not None and (_proven_primitive(rtype) or not _body_decides(node, rtype)):
        return not _proven_primitive(rtype)
    if node.type in _SIGNATURE_KINDS:
        return True
    return not _returns_only_booleans(subject, sync_call, boolean_leaf)


#: An annotation naming a Promise or a thenable, whatever alias wraps it
#: (`MaybePromise<T>`, `PromiseLike<T>`, `Awaitable<T>`).
_PROMISE_NAMED = re.compile(r"Promise|Thenable|Awaitable", re.IGNORECASE)


def _body_decides(node: Node, annotation: Node | None) -> bool:
    """Whether a non-primitive return ``annotation`` gives way to the body:
    ``node`` is a BINDING nothing can replace (a function declaration, or a
    ``const`` holding an arrow or function expression) and the annotation's
    text names no Promise (:data:`_PROMISE_NAMED`). A function that is not
    ``async`` returns what its ``return``s give, whatever its type says
    (``useFlag<K>(key: K): FlagValue<K>``). A class or interface member, or a
    property, keeps "the annotation decides": another implementation of the
    same member may return what the type allows."""
    if annotation is None or _PROMISE_NAMED.search(_text(annotation)):
        return False
    if node.type == "function_declaration":
        return True
    if node.type == "variable_declarator" and _const_declarator(node):
        value = node.child_by_field_name("value")
        return value is not None and value.type in ("arrow_function", "function_expression", "function")
    return False


#: Text that can make or name a Promise, a thenable or a getter (whose read runs code).
_PROMISE_TOKENS = re.compile(_PROMISEISH.pattern + r"|\bawait\b|\bthen\b|(?i:thenable)|\bget\s+[\w$'\"\[]")
_RUNS_CODE = frozenset(
    {"call_expression", "new_expression", "await_expression", "yield_expression", "method_definition", "class",
     "spread_element", "tagged_template_expression"}
) | _FUNCTION_NODES
_WRITES = frozenset({"assignment_expression", "augmented_assignment_expression"})


def _a_fake(node: Node, tree: Node) -> bool:
    """A declaration in test support code that reads like a fake and provably
    returns no Promise of its own making.

    It is a function that is not ``async`` and carries no return type, declared
    type or ``@returns``; its text holds no Promise-ish token; every returned
    expression only reads (``(key) => key === flag && enabled``,
    ``(key) => flags[key] ?? false``); and every name those returns read
    resolves (``_resolved``) to a parameter or to a binding of this file that
    itself only reads. What a PARAMETER carries is whatever a caller passes,
    and is not decided here."""
    subject = node
    if node.type in _VALUE_KINDS:
        if node.child_by_field_name("type") is not None:
            return False
        subject = node.child_by_field_name("value")
        if subject is None or subject.type not in _FUNCTION_VALUES:
            return False
    elif node.type in _SIGNATURE_KINDS:
        return False
    if _has_async_token(subject) or _jsdoc_promise(node) or subject.child_by_field_name("return_type") is not None:
        return False
    if _PROMISE_TOKENS.search(_text(subject)):
        return False
    returns = _returned_expressions(subject)
    if not returns or not all(_only_reads(r) for r in returns):
        return False
    return all(r is not None and _resolved(r, tree, set(), subject) for r in returns)


def _resolved(expr: Node, tree: Node, seen: set[int], fake: Node) -> bool:
    """Every name ``expr`` reads is a parameter of an enclosing function, or a
    ``const``/``let`` of this file bound once, whose initializer is a primitive
    or an object/array literal that runs no code and whose names resolve too,
    and which nothing in the file writes to (``x = ``, ``x.a = ``, ``x[k]++``,
    ``delete x.a``) or hands on (``_escapes``). ``this`` never resolves."""
    for node in [expr, *ts_syntax._walk(expr)]:
        if node.type in {"this", "super"}:
            return False
        if node.type in _RUNS_CODE:
            return False
        if node.type in {"identifier", "shorthand_property_identifier", "undefined"}:
            if not _name_resolves(node, _text(node), tree, seen, fake):
                return False
    return True


def _params(function: Node) -> list[Node]:
    params = function.child_by_field_name("parameters")
    nodes = list(params.named_children) if params is not None else []
    single = function.child_by_field_name("parameter")
    if single is not None:
        nodes.append(single)
    return nodes


def _param_names(function: Node) -> set[str]:
    names: set[str] = set()
    for param in _params(function):
        names |= _names_bound_by(param)
    return names


def _names_bound_by(param: Node) -> set[str]:
    """The names one parameter binds; its default values bind nothing."""
    names: set[str] = set()
    stack = [param]
    while stack:
        current = stack.pop()
        if current.type in {"identifier", "shorthand_property_identifier_pattern"}:
            names.add(_text(current))
            continue
        if current.type in {"assignment_pattern", "object_assignment_pattern"}:
            left = current.child_by_field_name("left")
            if left is not None:
                stack.append(left)
            continue  # a default value binds nothing
        if current.type in {"required_parameter", "optional_parameter"}:
            pattern = current.child_by_field_name("pattern")
            if pattern is not None:
                stack.append(pattern)
            continue
        if current.type == "pair_pattern":
            value = current.child_by_field_name("value")
            if value is not None:
                stack.append(value)
            continue
        stack.extend(current.named_children)
    return names


def _bindings_of(tree: Node, name: str) -> list[Node]:
    """Every node of the file that binds ``name``."""
    found = []
    for node in ts_syntax._walk(tree):
        kind = node.type
        if kind == "variable_declarator" and _binds(node.child_by_field_name("name"), name):
            found.append(node)
        elif kind in _FUNCTION_NODES and name in _param_names(node):
            found.append(node)
        elif kind in {"function_declaration", "generator_function_declaration", "class_declaration", "class", "function_expression"}:
            own = node.child_by_field_name("name")
            if own is not None and _text(own) == name:
                found.append(node)
        elif kind == "import_statement" and _binds(node, name):
            found.append(node)
        elif kind == "catch_clause" and _binds(node.child_by_field_name("parameter"), name):
            found.append(node)
        elif kind == "for_in_statement" and _binds(node.child_by_field_name("left"), name):
            found.append(node)
    return found


def _defaults_read_only(function: Node, name: str, tree: Node, seen: set[int], fake: Node) -> bool:
    """Every default value in the parameter that binds ``name`` runs no code, and
    is a primitive or resolves (``(key, v = load(key)) => v`` is a call's
    result, not a parameter's; ``enabled = def.mode === 'on'`` is a boolean)."""
    for param in _params(function):
        if name not in _names_bound_by(param):
            continue
        if -1 - param.start_byte in seen:
            continue  # a default naming its own parameter list is checked once
        seen.add(-1 - param.start_byte)
        for node in [param, *ts_syntax._walk(param)]:
            if node.type in {"assignment_pattern", "object_assignment_pattern"}:
                default = node.child_by_field_name("right")
            elif node.type in {"required_parameter", "optional_parameter"}:
                default = node.child_by_field_name("value")  # `(key, v = load(key))`
            else:
                continue
            if default is None:
                continue
            if any(n.type in _RUNS_CODE for n in [default, *ts_syntax._walk(default)]):
                return False
            # A comparison or other operator yields a primitive whatever it reads.
            if not _certainly_boolean(default) and not _resolved(default, tree, seen, fake):
                return False
    return True


def _name_resolves(use: Node, name: str, tree: Node, seen: set[int], fake: Node) -> bool:
    current = use.parent
    while current is not None:
        if current.type in _FUNCTION_NODES and name in _param_names(current):
            body = current.child_by_field_name("body")
            if body is not None and (_written(body, name) or _bindings_of(body, name)):
                return False  # written, or shadowed by a binding inside (`let`, `catch`, `for … of`)
            return _defaults_read_only(current, name, tree, seen, fake)
        current = current.parent
    bindings = _bindings_of(tree, name)
    if not bindings:
        return name == "undefined"
    if len(bindings) != 1 or bindings[0].type != "variable_declarator":
        return False
    declarator = bindings[0]
    if declarator.start_byte in seen:
        return True  # a cycle adds nothing a first visit does not check
    seen.add(declarator.start_byte)
    holder = declarator.parent
    if holder is None or holder.type != "lexical_declaration":
        return False  # `var` hoists; only `const`/`let`
    if declarator.child_by_field_name("name").type != "identifier":
        return False
    scope = holder.parent
    if scope is None or not _is_ancestor(scope, use):
        return False
    value = declarator.child_by_field_name("value")
    if value is None or _PROMISE_TOKENS.search(_text(value)):
        return False
    if not _resolved(value, tree, seen, fake):
        return False
    if _certainly_boolean(value):
        return not _written(tree, name, declarator)  # a primitive cannot be changed through an alias
    return not _escapes(tree, name, declarator, fake)


def _is_parameter(use: Node, name: str) -> bool:
    current = use.parent
    while current is not None:
        if current.type in _FUNCTION_NODES and name in _param_names(current):
            return True
        current = current.parent
    return False


def _escapes(tree: Node, name: str, declarator: Node, fake: Node) -> bool:
    """Whether any use of an object-valued binding could change what it holds.

    Every use must only read it: through property or index reads into an
    operator that consumes the value, a condition, or the fake's own return.
    Anything else (a write, a method call on it, an alias, an argument) may
    replace a property with a Promise. The one exception is an argument, bare
    or inside an object or array literal, of a call to a PARAMETER: that
    callback is the caller's, the same as what a parameter carries."""
    own = declarator.child_by_field_name("name")
    for node in ts_syntax._walk(tree):
        if node.type not in {"identifier", "shorthand_property_identifier"} or _text(node) != name or node == own:
            continue
        if not _read_use(node, fake):
            return True
    return False


def _read_use(node: Node, fake: Node) -> bool:
    top = node
    while True:
        parent = top.parent
        if parent is None:
            return False
        kind = parent.type
        if kind in {"member_expression", "subscript_expression"} and parent.child_by_field_name("object") == top:
            top = parent
        elif kind in {"parenthesized_expression", "non_null_expression"}:
            top = parent
        elif kind == "binary_expression":
            if _text(parent.child_by_field_name("operator")) not in _LOGICAL:
                return True  # a comparison or arithmetic consumes the value
            top = parent
        elif kind == "ternary_expression":
            if parent.child_by_field_name("condition") == top:
                return True
            top = parent
        elif kind == "unary_expression":
            return _text(parent.child_by_field_name("operator")) != "delete"
        elif kind == "subscript_expression":
            return True  # used as an index
        elif kind in {"template_substitution", "if_statement", "while_statement", "do_statement", "expression_statement"}:
            return True
        elif kind == "return_statement" or (kind == "arrow_function" and parent.child_by_field_name("body") == top):
            return _is_ancestor(fake, top) or top.parent == fake
        elif kind in {"pair", "object", "array", "arguments"} or top.type == "shorthand_property_identifier":
            container = top
            while container.parent is not None and container.parent.type in {"pair", "object", "array"}:
                if container.parent.type == "pair" and container.parent.child_by_field_name("value") != container:
                    return False
                container = container.parent
            if container.parent is None or container.parent.type != "arguments" and container.type != "arguments":
                return False
            arguments = container if container.type == "arguments" else container.parent
            call = arguments.parent
            callee = call.child_by_field_name("function") if call is not None and call.type == "call_expression" else None
            return callee is not None and callee.type == "identifier" and _is_parameter(callee, _text(callee))
        else:
            return False


def _is_ancestor(scope: Node, node: Node) -> bool:
    current = node.parent
    while current is not None:
        if current == scope:
            return True
        current = current.parent
    return False


def _written(scope: Node, name: str, declarator: Node | None = None) -> bool:
    """Whether anything in ``scope`` writes ``name`` or through it."""
    for node in ts_syntax._walk(scope):
        if node.type != "identifier" or _text(node) != name:
            continue
        if declarator is not None and node == declarator.child_by_field_name("name"):
            continue
        top = node
        while top.parent is not None and top.parent.type in {"member_expression", "subscript_expression", "parenthesized_expression", "non_null_expression"} and top.parent.child_by_field_name("index") != top:
            top = top.parent
        parent = top.parent
        if parent is None:
            continue
        if parent.type in _WRITES and parent.child_by_field_name("left") == top:
            return True
        if parent.type == "update_expression":
            return True
        if parent.type == "unary_expression" and _text(parent.child_by_field_name("operator")) == "delete":
            return True
    return False


@dataclass(frozen=True)
class Site:
    path: str
    accessor: str
    callee: tuple[int, int]
    call: tuple[int, int]
    decision: str
    #: The first argument is the flag's key as a string literal. Any other first
    #: argument (a constant, a variable) may still name the key through a
    #: constant, and the decision matters for it too: a read that is left must
    #: keep its constant's declaration. Only keyed reads are marked.
    keyed: bool = True
    #: Why a LEAVE decision was made.
    why: str = ""
    #: The key is a property of an object argument (``getFlag{key}``). The
    #: awaited reads have rules of their own, so these sites are un-awaited ones
    #: and a LITERAL decision is marked too: no bare-call rule exists to fold it.
    prop: bool = False
    #: A property read whose key is a constant of its own file bound once to the
    #: flag's key (``useFlag({ key: KEY })``), decided LITERAL. It is keyed, and
    #: marked only where Gate 2 counted it among the constant's removable reads
    #: (:func:`const_marks`), so the declaration goes with the last read.
    const_key: bool = False


class _Repo:
    """Repo-wide facts, built once per plan: declarations by name, parsed files."""

    def __init__(self, repo_dir: str, accessors: frozenset[str], flag_key: str | None = None, scan: bool = True) -> None:
        from flag_cleanup.piranha_runner import _SKIP_DIRS, source_files

        self.accessors = accessors
        #: The flag being removed: a table read by its key is judged against it (:func:`_table_read`).
        self.flag_key = flag_key
        #: Every declaration of the name that may be async, whatever it is,
        #: and where the first one is: what a member read may call.
        self.possibly_async: dict[str, bool] = defaultdict(bool)
        self.async_at: dict[str, tuple[str, int]] = {}
        #: The same, of bindings only: all a bare ``name(...)`` read can call.
        self.binding_async: dict[str, tuple[str, int]] = {}
        #: The same, without the bindings no property can hold (:func:`_unescaped_local`):
        #: all a read through a receiver (``client.name(...)``) can call.
        self.member_async: dict[str, tuple[str, int]] = {}
        #: Relays (:func:`_relay_calls`): a member, pair or field of the name
        #: that returns only booleans and un-awaited reads of the same name
        #: (``isSet: (flag) => labs.isSet(flag)``). Left out of every set
        #: above; each counts only when one of its inner reads may itself be a
        #: Promise (:func:`_relay_unproven`). ``(where, path, inner calls)``.
        self.relays: dict[str, list[tuple[tuple[str, int], str, list[Node]]]] = defaultdict(list)
        #: The same, of bindings no property can hold left out: what a bare call
        #: reached exactly (:func:`_direct_reach`) can still be handed.
        self.binding_nonlocal_async: dict[str, tuple[str, int]] = {}
        #: The same, of WRITES only (``x.name = …``, ``name = …``, ``defineProperty``).
        self.write_async: dict[str, tuple[str, int]] = {}
        #: Declarations of the name DECLARED to return something other than a
        #: boolean (``variant(f: string): string``), by the same reach as the
        #: async sets: ``(where, the declared type)``. See :func:`_nonboolean_why`.
        self.nonbool_at: dict[str, tuple[str, int, str]] = {}
        self.nonbool_binding: dict[str, tuple[str, int, str]] = {}
        self.nonbool_member: dict[str, tuple[str, int, str]] = {}
        #: The same, of writes only (``api.variant = (f): string => …``).
        self.nonbool_write: dict[str, tuple[str, int, str]] = {}
        #: Every bulk copy in the scanned sources (:func:`_bulk_copy`):
        #: ``(path, tree, target, sources)``, ``sources`` None when what it
        #: copies cannot be read.
        self.bulk_copies: list[tuple[str, Node, Node | None, list[Node] | None]] = []
        #: The same, without the writes to ``this`` in a constructor of a
        #: class that extends nothing (:func:`_fresh_this_write`): those write
        #: the object ``new`` just made, which no module or import can be.
        self.shared_write_async: dict[str, tuple[str, int]] = {}
        #: (path, callee span) -> :func:`_direct_reach`.
        self.direct: dict[tuple[str, int, int], tuple[bool, str | None]] = {}
        #: The same, of declarations that SAY so (an `async` token, a Promise-naming return type or
        #: JSDoc): the evidence a key-index read refuses on, not the conservative "could be".
        self.declared_promise: dict[str, tuple[str, int]] = {}
        #: The same, of bindings no property can hold left out (:func:`_unescaped_local`).
        self.declared_promise_nonlocal: dict[str, tuple[str, int]] = {}
        self.trees: dict[str, Node] = {}
        #: Per accessor name, what each declaration in the repository says it returns.
        self.declared_kinds: dict[str, set[str]] = defaultdict(set)
        #: The same, of plain functions and function-valued bindings only (a bare call reaches no method).
        self.declared_function_kinds: dict[str, set[str]] = defaultdict(set)
        #: The same, per file: (resolved path, name) -> kinds.
        self.function_kinds_in: dict[tuple[str, str], set[str]] = defaultdict(set)
        root = Path(repo_dir)
        self.root = root
        #: The whole git checkout holding ``repo_dir``: what the repository-wide
        #: guards (rewire, `<script src>`) read, whatever directory the run is given.
        self.checkout = Path(source_index.checkout_root(repo_dir)) if root.is_dir() else root.parent
        files = [root] if root.is_file() else source_files(root, _EXTENSIONS, _SKIP_DIRS)
        if not scan:
            # Only the per-file facts are asked for (a plain SDK read's
            # receiver and packages): no declaration scan of the repository.
            files = []
        sources = []
        for path in files:
            tree = self.tree(str(path))
            if tree is None:
                continue
            if _TEST_FILE.search(str(path).replace("\\", "/")):
                continue  # a test file's fakes say nothing about the production accessor
            sources.append((path, tree))
        #: The parsed sources the scan reads: what :func:`_module_values` reads.
        self.sources = sources
        for path, tree in sources:
            support = root.is_dir() and _TEST_DIRECTORY.search(path.relative_to(root).as_posix()) is not None
            shown = str(path.relative_to(root)) if root.is_dir() else path.name

            def note(
                name: str, node: Node, binding: bool, local: bool = False, write: bool = False, fresh: bool = False
            ) -> None:
                at = (shown, node.start_point[0] + 1)
                self.possibly_async[name] = True
                self.async_at[name] = min(self.async_at.get(name, at), at)
                if binding:
                    self.binding_async[name] = min(self.binding_async.get(name, at), at)
                if not local:
                    self.member_async[name] = min(self.member_async.get(name, at), at)
                    if binding:
                        self.binding_nonlocal_async[name] = min(self.binding_nonlocal_async.get(name, at), at)
                if write:
                    self.write_async[name] = min(self.write_async.get(name, at), at)
                    if not fresh:
                        self.shared_write_async[name] = min(self.shared_write_async.get(name, at), at)

            reflective: list[bool] = []
            shorthands: dict = {}

            def local(node: Node, name: str, tree: Node = tree, shorthands: dict = shorthands, path: Path = path) -> bool:
                if not reflective:
                    reflective.append(_file_reflects(tree) is not None)
                    reflective.append(_es_module(Path(path), tree, lambda: _html_script_names(self)))
                return not reflective[0] and _unescaped_local(node, name, shorthands, reflective[1])

            def note_nonbool(name: str, node: Node, declared: str, binding: bool, unescaped: bool) -> None:
                at = (shown, node.start_point[0] + 1, declared)
                self.nonbool_at[name] = min(self.nonbool_at.get(name, at), at)
                if binding:
                    self.nonbool_binding[name] = min(self.nonbool_binding.get(name, at), at)
                if not unescaped:
                    self.nonbool_member[name] = min(self.nonbool_member.get(name, at), at)

            for node in ts_syntax._walk(tree):
                if (node.type in _CALLABLE_KINDS or node.type in _VALUE_KINDS or node.type in _FUNCTION_VALUES) and (
                    _name_of(node) in accessors
                ):
                    declared = _nonboolean_declared(node, tree)
                    if declared is not None:
                        name = _name_of(node)
                        binding = node.type in _BINDING_KINDS
                        note_nonbool(name, node, declared, binding, binding and local(node, name))
                if node.type in _COPY_NODES:
                    copy = _bulk_copy(node)
                    if copy is not None:
                        self.bulk_copies.append((str(Path(path).resolve()), tree, *copy))
                if node.type in ("function_expression", "function", "generator_function") and _name_of(node) in accessors:
                    # `async function isOn() {}` as a value: it carries the name
                    # (`registry[f.name] = f`), so it is judged as a declaration
                    # is; only its own body can call it by that name.
                    name = _name_of(node)
                    if _possibly_async(
                        node,
                        lambda call, tree=tree, path=path: _audited_sync_call(call, tree, str(path), repo_dir),
                        lambda callee, tree=tree, path=path: _imported_test_double(callee, tree, str(path), repo_dir),
                        lambda value, tree=tree: _not_callable(value, tree),
                        lambda expr, tree=tree, path=path: _builtin_result(self, str(path), tree, expr),
                        lambda value, path=path: self.checked_value(str(path), value),
                    ):
                        note(name, node, False)
                if node.type in _CALLABLE_KINDS or node.type in _VALUE_KINDS:
                    name = _name_of(node)
                    if name in accessors:
                        verdict = _possibly_async(
                            node,
                            lambda call, tree=tree, path=path: _audited_sync_call(call, tree, str(path), repo_dir),
                            lambda callee, tree=tree, path=path: _imported_test_double(callee, tree, str(path), repo_dir),
                            lambda value, tree=tree: _not_callable(value, tree),
                            lambda expr, tree=tree, path=path: _builtin_result(self, str(path), tree, expr),
                            lambda value, path=path: self.checked_value(str(path), value),
                        )
                        if verdict and support and _a_fake(node, tree):
                            verdict = None  # a fake in test support code that only reads
                        relayed = _relay_calls(node, name, tree) if verdict and node.type not in _BINDING_KINDS else None
                        if relayed:
                            # The relay adds no Promise of its own: its inner reads are judged where it counts.
                            self.relays[name].append(((shown, node.start_point[0] + 1), str(Path(path).resolve()), relayed))
                        elif verdict:
                            binding = node.type in _BINDING_KINDS
                            unescaped = binding and local(node, name)
                            note(name, node, binding, unescaped)
                            if _declares_promise(node):
                                at = (shown, node.start_point[0] + 1)
                                self.declared_promise[name] = min(self.declared_promise.get(name, at), at)
                                if not unescaped:
                                    self.declared_promise_nonlocal[name] = min(self.declared_promise_nonlocal.get(name, at), at)
                        kind = "async" if verdict else (_member_kind(node) or "other")
                        self.declared_kinds[name].add(kind)
                        if node.type in _BINDING_KINDS:
                            self.declared_function_kinds[name].add(kind)
                            self.function_kinds_in[(str(Path(path).resolve()), name)].add(kind)
                if node.type in ("jsx_attribute", "array"):
                    # `<Child isOn={check} />` makes a prop, `[["isOn", check]]` an
                    # entry `Object.fromEntries` (or a Map) keys by the name:
                    # both are judged on the value, as a pair is.
                    entry = _named_entry(node, accessors)
                    if entry is not None:
                        name, value = entry
                        if value is not None and _written_value_possibly_async(
                            value,
                            lambda call, tree=tree, path=path: _audited_sync_call(call, tree, str(path), repo_dir),
                            lambda callee, tree=tree, path=path: _imported_test_double(callee, tree, str(path), repo_dir),
                            lambda v, tree=tree: _not_callable(v, tree),
                            lambda expr, tree=tree, path=path: _builtin_result(self, str(path), tree, expr),
                        ):
                            note(name, node, False)
                if node.type in _ASSIGNMENTS or node.type in ("call_expression", "for_in_statement"):
                    # A write is a declaration too (`o.enabled = async …`,
                    # `exports.enabled = …`, `enabled = asyncFn`), judged on
                    # what it writes.
                    for name in accessors:
                        write = _write_of(node, name)
                        if write is None:
                            continue
                        kind, value = write
                        if node.type == "call_expression" and _callee_text(node) in _DEFINE_PROPERTY:
                            verdict = _descriptor_possibly_async(value, lambda v, tree=tree: _not_callable(v, tree))
                        else:
                            verdict = _written_value_possibly_async(
                                value,
                                lambda call, tree=tree, path=path: _audited_sync_call(call, tree, str(path), repo_dir),
                                lambda callee, tree=tree, path=path: _imported_test_double(callee, tree, str(path), repo_dir),
                                lambda v, tree=tree: _not_callable(v, tree),
                                lambda expr, tree=tree, path=path: _builtin_result(self, str(path), tree, expr),
                            )
                        if verdict:
                            # A `for … in` key written to a name or member counts:
                            # it replaces what an import of a module export reads.
                            note(name, node, kind == "binding", write=True, fresh=_fresh_this_write(node))
                        written_value = value
                        while written_value is not None and written_value.type in _SEE_THROUGH:
                            written_value = _unwrap_once(written_value)
                        if written_value is not None and written_value.type in _FUNCTION_VALUES:
                            declared = _nonboolean_declared(written_value, tree)
                            if declared is not None:
                                # `api.variant = (f): string => …`: a declaration of the name too.
                                note_nonbool(name, node, declared, kind == "binding", False)
                                at = (shown, node.start_point[0] + 1, declared)
                                self.nonbool_write[name] = min(self.nonbool_write.get(name, at), at)
                elif node.type in ("shorthand_property_identifier_pattern", "identifier") and _text(node) in accessors:
                    # `const { isEnabled } = api`, `const { a: isEnabled } = api`,
                    # `const [isEnabled] = api`, `function f(isEnabled) {}`: a
                    # value handed in, which may be anything.
                    name = _text(node)
                    site = _binder_site(node)
                    if site is None and node.type == "identifier":
                        continue  # a use, a declarator's own name, or a write judged above
                    written = lambda value, tree=tree, path=path: _written_value_possibly_async(
                        value,
                        lambda call: _audited_sync_call(call, tree, str(path), repo_dir),
                        lambda callee: _imported_test_double(callee, tree, str(path), repo_dir),
                        lambda v: _not_callable(v, tree),
                        lambda expr: _builtin_result(self, str(path), tree, expr),
                    )
                    verdict = True if site is None else _binder_possibly_async(node, site, written)
                    if verdict and site is not None and self.destructured_sync(str(path), node, site):
                        verdict = None  # `const { isOn } = useHook()`, the hook's type says what it holds
                    if verdict:
                        # A `for … in` key is a string, whatever escapes: it can
                        # be the callee only of a read inside its own loop.
                        unescaped = (site is not None and _for_in_key(site, node)) or local(node, name)
                        note(name, node, True, unescaped)
                        if site is not None and _declares_promise(site) and site.child_by_field_name("pattern") == node:
                            at = (shown, node.start_point[0] + 1)
                            self.declared_promise[name] = min(self.declared_promise.get(name, at), at)
                            if not unescaped:
                                self.declared_promise_nonlocal[name] = min(self.declared_promise_nonlocal.get(name, at), at)
                    default = _binder_default(node) if site is not None else None
                    if default is not None and default.type in _NAMED_BY_INFERENCE and written(default):
                        # The default is named after the binder by inference
                        # (`[isOn = async () => …]` has `.name === "isOn"`), so,
                        # like a function declaration, it is never a local
                        # (:func:`_unescaped_local` makes the binder non-local
                        # for any such default, async or not).
                        note(name, default, True)
                        if _has_async_token(default):
                            at = (shown, default.start_point[0] + 1)
                            self.declared_promise[name] = min(self.declared_promise.get(name, at), at)
                            self.declared_promise_nonlocal[name] = min(self.declared_promise_nonlocal.get(name, at), at)
                elif node.type == "export_specifier":
                    alias = _export_name(node.child_by_field_name("alias"))
                    if alias is not None and alias in accessors:
                        note(alias, node, True)
                elif node.type == "import_alias":
                    # `import isOn = N.load`, `export import isOn = N.load`: a
                    # binding of an entity whose value is not followed here.
                    alias = _import_alias_name(node)
                    if alias is not None and alias in accessors:
                        note(alias, node, True, local(node, alias))

    def scope_files(self):
        """The import-resolving file cache the direct-declaration check reads through."""
        from flag_cleanup import ts_scope

        if getattr(self, "_scope", None) is None:
            self._scope = ts_scope.Files(str(self.root if self.root.is_dir() else self.root.parent))
        return self._scope

    def declaration_verdict(self, path: str, tree: Node, node: Node) -> bool | None:
        """:func:`_possibly_async` of one declaration in ``path``, with the same
        proofs the repository-wide scan uses, and a fake in test support code
        that only reads counted as none."""
        verdict = _possibly_async(
            node,
            lambda call: _audited_sync_call(call, tree, path, str(self.root)),
            lambda callee: _imported_test_double(callee, tree, path, str(self.root)),
            lambda value: _not_callable(value, tree),
            lambda expr: _builtin_result(self, path, tree, expr),
            lambda value: self.checked_value(path, value),
        )
        if verdict and self.root.is_dir():
            try:
                relative = Path(path).resolve().relative_to(self.root.resolve()).as_posix()
            except ValueError:
                relative = None
            if relative is not None and _TEST_DIRECTORY.search(relative) and _a_fake(node, tree):
                return None
        return verdict

    def locally_declared(self, path: str, use: Node) -> bool:
        """Whether ``use``, a bare name, means a ``const``, ``let``, ``var``
        or ``function`` declaration of its own file: every binding of the
        name there is one (no import, parameter or assignment, which can
        hand it anything), and ``use`` sits inside the scope of one of them
        (:func:`_declared_scope`). Otherwise it may mean a global, which
        any module can set."""
        from flag_cleanup import ts_scope

        tree = self.tree(path)
        if tree is None:
            return False
        binders = ts_scope.bindings(tree, _text(use))
        if not binders or not all(
            b.parent is not None
            and b.parent.type in ("variable_declarator", "function_declaration")
            and b.parent.child_by_field_name("name") == b
            for b in binders
        ):
            return False
        return any(
            (scope := _declared_scope(b.parent)) is not None
            and scope.start_byte <= use.start_byte
            and use.end_byte <= scope.end_byte
            for b in binders
        )

    def has_with(self, path: str) -> bool:
        tree = self.tree(path)
        return tree is None or any(n.type == "with_statement" for n in ts_syntax._walk(tree))

    def tree(self, path: str) -> Node | None:
        key = str(Path(path).resolve())
        if key in self.trees:
            return self.trees[key]
        grammar = _EXTENSIONS.get(Path(path).suffix)
        tree = None
        if grammar is not None:
            try:
                tree = ts_syntax._parse(mock_stubs._read_exact(path), grammar)
            except (OSError, UnicodeDecodeError):
                tree = None
        self.trees[key] = tree
        return tree

    # -- type resolution ---------------------------------------------------------

    def declarations_in(self, tree: Node, type_name: str) -> list[Node]:
        found = []
        for child in tree.named_children:
            node = child
            if node.type == "export_statement":
                node = node.child_by_field_name("declaration") or node
            if _name_of(node) != type_name:
                continue
            if node.type == "interface_declaration":
                found.append(node)
            elif node.type == "type_alias_declaration":
                value = node.child_by_field_name("value")
                if value is not None and value.type == "object_type":
                    found.append(node)
        return found

    def destructured_sync(self, path: str, node: Node, site: Node) -> bool:
        """Whether the binder ``node`` of ``const { name } = hook()``, of a
        parameter ``({ name }: Props)``, or of ``const { name } = props`` with
        ``props: Props`` a parameter, is proven to hold no async function by
        the TYPE the value is declared with.

        Proven only in a TypeScript source file (not JavaScript, whose
        values no type checks, nor a declaration file), for a shorthand
        binder of the declarator's or the parameter's own object pattern,
        with no default. A parameter's annotation is that type: the compiler
        checks every argument against it. For a declarator, a ``const``
        whose value is a plain call (no ``?.``, no type arguments) of a bare
        name that :meth:`_hook_function` resolves to one function implemented
        in a TypeScript source of the checkout. That function is not
        ``async``, has no type parameters, and declares its return type, on
        itself or as its ``const``'s function type (through the file's own
        aliases, :func:`_annotation_members`): the compiler checks the hook's
        own ``return`` against it. Either type must be an inline object type
        or a plain reference to an interface or object type alias
        (:meth:`resolve_type`) whose every member of that name is a required
        function returning a proven primitive (:func:`_member_proven_sync`)."""
        if not _typed_source(path) or node.type != "shorthand_property_identifier_pattern":
            return False
        pattern = node.parent
        if pattern is None or pattern.type != "object_pattern" or _binder_default(node) is not None:
            return False
        name = _text(node)
        if _unchecked(node):
            return False  # `@ts-nocheck`: nothing here was checked against a type
        if site.type == "required_parameter" and site.child_by_field_name("pattern") == pattern:
            # `({ isOn }: { isOn: (k: string) => boolean }) => …`
            return self._declares_sync_member(path, _bare_type(site.child_by_field_name("type")), name)
        if site.type != "variable_declarator" or site.child_by_field_name("name") != pattern or not _const_declarator(site):
            return False
        value = site.child_by_field_name("value")
        while value is not None and value.type == "parenthesized_expression" and value.named_children:
            value = value.named_children[0]
        if value is not None and value.type == "identifier":
            # `const { isOn } = input`, `input` a typed parameter of an
            # enclosing function that nothing in it rebinds.
            return self._declares_sync_member(path, _parameter_annotation(site, _text(value)), name)
        if (
            value is None
            or value.type != "call_expression"
            or value.child_by_field_name("type_arguments") is not None
            or any(c.type == "?." for c in value.children)
        ):
            return False
        callee = value.child_by_field_name("function")
        if callee is None or callee.type != "identifier":
            return False
        return self._proven_hook(path, _text(callee), name)

    def _proven_hook(self, path: str, hook: str, member: str, depth: int = 0) -> bool:
        """Whether a call of the function ``hook`` means in ``path`` returns a
        value whose ``member`` is a sync function: the function
        (:meth:`_hook_function`) is not ``async`` or generic, declares its
        return type (on itself, or as the function type its ``const`` is
        declared with, through an alias of its file) naming no ``any`` or
        ``unknown``, that type declares ``member`` a required function
        returning a primitive (:meth:`_declares_sync_member`), and every
        value it returns is one the compiler checked against that type
        (:meth:`_returns_typed_values`)."""
        if depth > _TYPED_ROOT_DEPTH:
            return False
        found = self._hook_function(path, hook)
        if found is None:
            return False
        hook_path, function, holder = found
        if _has_async_token(function) or function.child_by_field_name("type_parameters") is not None:
            return False
        if holder is not None and _asserts_type(holder.child_by_field_name("value")):
            return False  # `const useInfos: UseInfos = (() => made) as UseInfos`
        returned = function.child_by_field_name("return_type")
        if returned is None and holder is not None:
            # `const useInfos: UseInfos = () => …`, the function type read
            # through an alias of the file (`type UseInfos = () => { … }`).
            typed = _annotation_members(holder.child_by_field_name("type"))
            ftype = typed[0] if len(typed) == 1 and typed[0].type == "function_type" else None
            if ftype is None or ftype.child_by_field_name("type_parameters") is not None:
                return False
            returned = ftype.child_by_field_name("return_type")
        if returned is None or _NAMES_ANY.search(_text(returned)):
            return False
        if _unchecked(function, function):
            return False
        if not self._declares_sync_member(hook_path, _bare_type(returned), member):
            return False
        if not self._returns_typed_values(hook_path, function, member, depth):
            return False  # the compiler may have let `any` (an async function among them) through
        hook_file = self.scope_files().file(hook_path)
        return hook_file is not None and not _runs_strings(hook_file.root)  # `eval`/`Function`: code from a string

    def _declares_sync_member(self, path: str, declared: Node | str | None, name: str) -> bool:
        """Whether ``declared``, a type written in ``path``, is an inline object
        type or a plain reference to an interface or object type alias
        (:meth:`resolve_type`, never a type parameter; a name is one
        :func:`_parameter_annotation` already proved is none) that declares
        ``name``, every declaration of it a required function returning a
        proven primitive (:func:`_member_proven_sync`)."""
        if declared is None:
            return False
        if isinstance(declared, str) or (declared.type == "type_identifier" and _type_parameter_of(declared) is None):
            type_name = declared if isinstance(declared, str) else _text(declared)
            tree = self.tree(path)
            if tree is None or _nested_type_declaration(tree, type_name):
                return False  # a block's or namespace's own type may be the one meant
            declarations: list[Node] | None = self.resolve_type(path, type_name)
        elif declared.type == "object_type":
            declarations = [declared]
        else:
            return False
        members = [member for decl in declarations or [] for member in self._members(decl, name)]
        return bool(members) and all(_member_proven_sync(member) for member in members)

    def _returns_typed_values(self, path: str, function: Node, member: str, depth: int = 0) -> bool:
        """Whether every value the hook ``function`` returns is one the
        compiler checked against its declared type: never an ``any`` it
        passes unchecked. A WHITELIST of roots (:meth:`_typed_root`), each
        followed through parentheses, ``!``, ``satisfies``, a ternary's arms
        and both sides of ``&&``, ``||`` and ``??``:

        - an object literal whose every key is written plainly (no computed
          or escaped key), its ``member`` entry (a pair, a shorthand, a
          method) judged as a member value and each spread as a value of the
          hook's type; its other entries are not the member;
        - a literal;
        - a name bound to a ``const`` of the hook's own body that declares
          its type naming no ``any`` or ``unknown``, whose value is such a
          root, and that only the hook's returns and plain member reads
          mention (:meth:`_const_uses_ok`): an object made afresh on every
          call, so no other code can reach the copy a reader gets. A
          module-level or imported ``const`` is one shared object, and
          refuses here (it counts as a member's function only);
        - a call of a function of the checkout that is itself proven so
          (:meth:`_proven_hook`).

        A member value is a function value that is not ``async``, a generator
        or generic and whose every return is certainly a primitive (a
        literal, a comparison, ``!``, ``typeof``, arithmetic, or a ``const``
        holding one), or a name bound to such a function. Anything else
        refuses: a parameter, a ``let``, a ``declare const`` (no value to
        check), a global (``JSON.parse(…)``), a member read, any other call,
        a call of a package function or of ``useContext``, and anything
        holding a type assertion (:func:`_asserts_type`)."""
        file = self.scope_files().file(path)
        if file is None or depth > _TYPED_ROOT_DEPTH:
            return False
        returns = _returned_expressions(function)
        budget = [256]
        return bool(returns) and all(
            self._typed_root(file, (function,), r, member, "object", depth, budget) for r in returns
        )

    def _typed_root(self, file, scopes: tuple[Node, ...], expr: Node | None, member: str, level: str, depth: int, budget: list[int]) -> bool:
        """Whether ``expr`` is on :meth:`_returns_typed_values`' whitelist at
        ``level``: ``object`` (a value of the hook's type), ``member`` (the
        member's function) or ``value`` (what that function returns, never a
        Promise). ``scopes`` are the functions around it, innermost first."""
        budget[0] -= 1
        if expr is None or budget[0] < 0:
            return False
        if expr.type != "object" and _asserts_type(expr):
            return False  # `made as Infos`, `<any>x`: taken on the author's word
        # `satisfies T` checks the value against `T` and evaluates to it
        while expr.type in ("parenthesized_expression", "non_null_expression", "satisfies_expression") and expr.named_children:
            expr = expr.named_children[0]
        kind = expr.type
        if kind in _PRIMITIVE_NODES or kind == "undefined":
            return True
        if kind == "ternary_expression":
            return all(
                self._typed_root(file, scopes, expr.child_by_field_name(f), member, level, depth, budget)
                for f in ("consequence", "alternative")
            )
        if kind == "binary_expression":
            operator = expr.child_by_field_name("operator")
            op = _text(operator) if operator is not None else ""
            sides = (expr.child_by_field_name("left"), expr.child_by_field_name("right"))
            if op in _LOGICAL or (level == "value" and op == "+"):
                # `any + 1` is `any`; every other operator yields a primitive
                return all(self._typed_root(file, scopes, side, member, level, depth, budget) for side in sides)
            return level == "value" and bool(op)
        if kind == "unary_expression":
            operator = expr.child_by_field_name("operator")
            return level == "value" and operator is not None and _text(operator) != "delete"
        if kind in ("identifier", "shorthand_property_identifier"):
            return self._typed_name(file, scopes, _text(expr), member, level, depth, budget)
        if level == "member":
            return kind in _FUNCTION_VALUES and self._typed_member_function(file, scopes, expr, member, depth, budget)
        if level != "object":
            return False
        if kind == "object":
            for entry in expr.named_children:
                if entry.type == "comment":
                    continue
                if entry.type == "spread_element":
                    spread = next((c for c in entry.named_children if c.type != "comment"), None)
                    if not self._typed_root(file, scopes, spread, member, "object", depth, budget):
                        return False
                    continue
                key = _plain_entry_key(entry)
                if key is None:
                    return False  # `[name]: …`, an escaped key: it may be the member
                if entry.type == "method_definition" and any(c.type in ("get", "set") for c in entry.children):
                    return False  # an accessor runs code on every read or write of its key
                if key != member and _mentions_this(entry):
                    return False  # `reset() { Object.assign(this, …) }`: it can replace the member
                if key != member:
                    continue
                if entry.type == "shorthand_property_identifier":
                    if not self._typed_name(file, scopes, member, member, "member", depth, budget):
                        return False
                elif entry.type == "pair":
                    if not self._typed_root(file, scopes, entry.child_by_field_name("value"), member, "member", depth, budget):
                        return False
                elif not self._typed_member_function(file, scopes, entry, member, depth, budget):
                    return False
            return True
        if kind == "call_expression":
            return self._typed_call(file, expr, member, depth)
        return False

    def _typed_member_function(self, file, scopes: tuple[Node, ...], function: Node, member: str, depth: int, budget: list[int]) -> bool:
        """A member's function value: not ``async``, a generator or generic,
        and every return certainly a primitive (:meth:`_typed_root`, ``value``)."""
        if (
            _has_async_token(function)
            or function.child_by_field_name("type_parameters") is not None
            or any(c.type == "*" for c in function.children)
        ):
            return False
        returns = _returned_expressions(function)
        return bool(returns) and all(
            self._typed_root(file, (function, *scopes), r, member, "value", depth, budget) for r in returns
        )

    def _typed_name(self, file, scopes: tuple[Node, ...], name: str, member: str, level: str, depth: int, budget: list[int]) -> bool:
        """A name root: the ``const`` it is bound to in the nearest of
        ``scopes`` that binds it (a body ``const`` nothing else there binds
        or writes), else, for a member's function only, at the file's top
        level or through a named import of a TypeScript module of the
        checkout. A parameter, a ``let``, a pattern or any other binding
        refuses."""
        from flag_cleanup import ts_scope

        for scope in scopes:
            value = _body_const(scope, name)
            if value is not None:
                return self._typed_declarator(file, scopes, value.parent, member, level, depth, budget)
            if _binds_name(scope, name):
                return False  # a parameter, a `let`, a pattern, a nested declaration
        if level == "object":
            return False  # a module-level or imported `const`: one object every call and every reader shares
        declarator = ts_scope.top_value(file.root, name)
        if declarator is not None:
            if _es_exported(file.root, name) and not _exports_fixed(self, file.path):
                return False  # an export something may replace (CommonJS emit)
            return self._typed_declarator(file, (), declarator, member, level, depth, budget)
        imported = file.import_of(name)
        if imported is None:
            if level == "member":
                found = self._hook_function(file.path, name)  # `function check(flag: string) { … }`
                return found is not None and found[2] is None and self._typed_member_function(
                    self.scope_files().file(found[0]), (), found[1], member, depth, budget
                )
            return False  # a global, a `let`, a parameter of no scope here
        if imported.module is None or imported.type_only or imported.imported in (None, "default", "="):
            return False
        module = self.scope_files().file(imported.module)
        if module is None or not _typed_source(module.path) or not ts_scope._exports_directly(module.root, imported.imported):
            return False
        if not _exports_fixed(self, module.path):
            return False  # an export something may replace (CommonJS emit)
        declarator = ts_scope.top_value(module.root, imported.imported)
        if declarator is None:
            if level == "member":
                found = self._hook_function(file.path, name)
                return found is not None and found[2] is None and self._typed_member_function(
                    self.scope_files().file(found[0]), (), found[1], member, depth, budget
                )
            return False
        return self._typed_declarator(module, (), declarator, member, level, depth, budget)

    def _typed_declarator(self, file, scopes: tuple[Node, ...], declarator: Node | None, member: str, level: str, depth: int, budget: list[int]) -> bool:
        """A ``const`` declarator with a value that is a root at ``level``.
        A value of the hook's type must also declare it: an annotation naming
        no ``any`` or ``unknown``."""
        if declarator is None or declarator.type != "variable_declarator" or not _const_declarator(declarator):
            return False
        value = declarator.child_by_field_name("value")
        if value is None:
            return False  # `declare const made: Infos`: nothing the compiler checked
        annotation = declarator.child_by_field_name("type")
        if annotation is not None and _NAMES_ANY.search(_text(annotation)):
            return False
        if level == "object" and (annotation is None or not scopes or not self._const_uses_ok(file, declarator, scopes[-1])):
            return False
        return self._typed_root(file, scopes, value, member, level, depth, budget)

    def _typed_call(self, file, call: Node, member: str, depth: int) -> bool:
        """A call root: a call of a function of the checkout that
        :meth:`_proven_hook` proves. Nothing else: not ``useContext(Ctx)``
        (no ``<Ctx.Provider value>`` is checked against the context's type
        here, and the type itself may hide ``any``), and not a package
        function as a declaration file types it (the declaration this finds
        need not be the one the compiler binds: a subpath, ``typesVersions``,
        ``export =``, ``paths``, a module augmentation)."""
        if call.child_by_field_name("type_arguments") is not None or any(c.type == "?." for c in call.children):
            return False
        callee = call.child_by_field_name("function")
        if callee is None or callee.type != "identifier":
            return False
        imported = file.import_of(_text(callee))
        if imported is not None and imported.module is None:
            return False  # an installed package
        return self._proven_hook(file.path, _text(callee), member, depth + 1)

    def _const_uses_ok(self, file, declarator: Node, hook: Node) -> bool:
        """Whether the ``const`` ``declarator``, at the object level, holds an
        object made afresh on every call of ``hook``: declared in the hook's
        own body (not in a nested function, not exported, not at module
        level), and every mention of its name in that body a value the hook
        itself returns or a member read that is only read
        (:func:`_member_only_read`). Outside code then only ever reaches its
        own call's copy. A hook calling ``eval`` or ``Function`` refuses."""
        name_node = declarator.child_by_field_name("name")
        if name_node is None or name_node.type != "identifier":
            return False
        owner = _enclosing_function(declarator)
        if owner is None or (owner.start_byte, owner.end_byte) != (hook.start_byte, hook.end_byte) or _runs_strings(hook):
            return False
        name = _text(name_node)
        stack = [hook]
        budget = 4096
        while stack:
            node = stack.pop()
            budget -= 1
            if budget < 0:
                return False
            if node.type in _MENTION_NODES and _text(node) == name and node != name_node:
                parent = node.parent
                if parent is not None and parent.type in ("member_expression", "subscript_expression") and parent.child_by_field_name("object") == node:
                    if node.type != "identifier" or not _member_only_read(parent):
                        return False
                elif node.type != "identifier" or not _returned_by(node, hook):
                    return False
                continue
            stack.extend(node.named_children)
        return True

    def checked_value(self, path: str, value: Node) -> bool:
        """Whether the compiler checked ``value``, in ``path``, against the
        sync function type it is declared with: a value typed ``any`` passes
        every annotation. A WHITELIST of roots, each followed through
        parentheses, ``!``, ``satisfies``, ``as const``, a ternary's arms and
        both sides of ``&&``, ``||`` and ``??``: a function literal, a
        literal, a comparison, or a name :meth:`_checked_name` accepts.
        Anything else refuses: a call, a member read, ``new``, and anything
        holding a type assertion."""
        file = self.scope_files().file(path)
        return file is not None and not _asserts_type(value) and self._checked_root(file, value, [64])

    def _checked_root(self, file, expr: Node | None, budget: list[int]) -> bool:
        budget[0] -= 1
        if expr is None or budget[0] < 0 or (expr.type == "as_expression" and _asserts_type(expr)):
            return False  # a returned `box as any` reaches here unscreened
        while expr.type in ("parenthesized_expression", "non_null_expression", "satisfies_expression", "as_expression"):
            if not expr.named_children:
                return False
            expr = expr.named_children[0]
        kind = expr.type
        if kind in _FUNCTION_VALUES or kind in _PRIMITIVE_NODES or kind in ("undefined", "unary_expression"):
            return True
        if kind == "ternary_expression":
            return all(self._checked_root(file, expr.child_by_field_name(f), budget) for f in ("consequence", "alternative"))
        if kind == "binary_expression":
            operator = expr.child_by_field_name("operator")
            if operator is None:
                return False
            return _text(operator) not in _LOGICAL or all(
                self._checked_root(file, expr.child_by_field_name(f), budget) for f in ("left", "right")
            )
        if kind == "call_expression":
            return self._checked_call(file, expr, budget)
        return kind == "identifier" and self._checked_name(file, expr, budget)

    def _checked_call(self, file, call: Node, budget: list[int]) -> bool:
        """A call root: a call of a top-level function of the checkout (its
        own file's, or a named import's) whose declared return type is a sync
        function type, or which declares none and returns only checked roots.
        A body's returns are checked too: ``any`` passes a declared return
        type as well."""
        callee = call.child_by_field_name("function")
        if callee is None or callee.type != "identifier":
            return False
        found = self._checked_binding(file, callee)
        if found is None:
            return False
        file, bound = found
        function = bound.parent
        if function is None or function.child_by_field_name("name") != bound or _unchecked(function, function):
            return False
        holder = None
        if function.type == "variable_declarator":
            holder, function = function, function.child_by_field_name("value")
            if not _const_declarator(holder) or holder.child_by_field_name("type") is not None:
                return False
            if function is None or function.type not in _FUNCTION_VALUES:
                return False
        elif function.type not in ("function_declaration", "function_signature"):
            return False
        if _has_async_token(function) or any(c.type == "*" for c in function.children):
            return False
        declared = function.child_by_field_name("return_type")
        if declared is not None and not _sync_function_annotation(declared):
            return False
        if function.type == "function_signature":
            return declared is not None
        returns = _returned_expressions(function)
        return bool(returns) and all(self._checked_root(file, r, budget) for r in returns)

    def _checked_binding(self, file, use: Node):
        """``(file, binding)`` for the binding the name ``use`` means: in its
        own file, or the top-level one a named import reaches in a TypeScript
        module of the checkout that exports it directly."""
        from flag_cleanup import ts_scope

        bound = file.binding_of(use)
        if bound is None:
            return None
        if not ts_scope._in_import(bound):
            return file, bound
        imported = file.import_of(_text(use))
        if imported is None or imported.module is None or imported.type_only or imported.imported in (None, "default", "="):
            return None
        module = self.scope_files().file(imported.module)
        if (
            module is None
            or not _typed_source(module.path)
            or not ts_scope._exports_directly(module.root, imported.imported)
            or not _exports_fixed(self, module.path)
        ):
            return None
        bound = module.binding(imported.imported)
        return None if bound is None or ts_scope._in_import(bound) else (module, bound)

    def _checked_name(self, file, use: Node, budget: list[int]) -> bool:
        """A name root: a ``const`` naming no ``any`` or ``unknown`` whose
        value is a checked root (a function literal under no sync function
        annotation of its own must return primitives by itself), a top-level
        function that returns primitives, or a named import of either from a
        TypeScript module of the checkout. A ``let``, a ``var``, a parameter,
        a pattern, a global and any other binding refuses."""
        from flag_cleanup import ts_scope

        found = self._checked_binding(file, use)
        if found is None:
            return False
        file, bound = found
        parent = bound.parent
        if parent is None or parent.child_by_field_name("name") != bound or _unchecked(parent, parent):
            return False
        if parent.type == "function_declaration":
            name = _text(bound)
            return (
                ts_scope.top_level(parent)
                and not ts_scope.top_declarations(file.root, ("function_signature",), name)
                and _returns_primitives(parent)
            )
        if parent.type != "variable_declarator" or not _const_declarator(parent):
            return False
        annotation = parent.child_by_field_name("type")
        if annotation is not None and _NAMES_ANY.search(_text(annotation)):
            return False
        value = parent.child_by_field_name("value")
        if value is None or _asserts_type(value):
            return False
        if value.type in _FUNCTION_VALUES and not _sync_function_annotation(annotation):
            return _returns_primitives(value)
        return self._checked_root(file, value, budget)

    def _replaced_hook_result(self, path: str, callee: Node, accessor: str) -> str | None:
        """Why the read's receiver, a proven typed hook's result, may no longer
        hold the member the hook put there, or ``None``. The proof
        (:meth:`_proven_hook`) speaks for what the hook returns; the reader can
        replace the member afterwards (``Object.assign(infos, loaded)``), so
        every mention of the name in its scope must be a plain member read,
        the read accessor's own call, or a type."""
        receiver = callee.child_by_field_name("object") if callee.type == "member_expression" else None
        declarator = None
        for _hop in range(_TYPED_ROOT_DEPTH):
            while receiver is not None and receiver.type in ("parenthesized_expression", "non_null_expression"):
                receiver = receiver.named_children[0] if receiver.named_children else None
            if receiver is None or receiver.type != "identifier":
                break
            found = _visible_declarator(receiver)
            if found is None:
                return None
            declarator, receiver = found, found.child_by_field_name("value")
        if declarator is None or receiver is None or receiver.type != "call_expression":
            return None
        hook = receiver.child_by_field_name("function")
        if hook is None or hook.type != "identifier" or not self._proven_hook(path, _text(hook), accessor):
            return None
        if _only_member_reads(declarator, accessor):
            return None
        return (
            f"the hook's result held in `{_text(declarator.child_by_field_name('name'))}` is used other than "
            f"by reading its members, so {accessor} may have been replaced on it"
        )

    def _hook_function(self, path: str, name: str) -> tuple[str, Node, Node | None] | None:
        """``(file, function, declarator or None)`` for the one function a bare
        ``name`` means in ``path``: a top-level ``function`` declaration (never
        assigned to) or ``const`` arrow or function expression of the file, or
        of the checkout module a named import of ``name`` reaches, which exports
        it directly under that name. Both files must be TypeScript sources."""
        from flag_cleanup import ts_scope

        files = self.scope_files()
        file = files.file(path)
        if file is None:
            return None
        bound = file.binding(name)
        if bound is None:
            return None
        module, target = file, name
        if ts_scope._in_import(bound):
            imported = file.import_of(name)
            if (
                imported is None
                or imported.module is None
                or imported.type_only
                or not imported.top
                or imported.imported in (None, "default", "=")
                or ts_scope._via_require(bound)
                or "node_modules" in Path(imported.module).parts
            ):
                return None
            module = files.file(imported.module)
            target = imported.imported
            if module is None or not ts_scope._exports_directly(module.root, target):
                return None
        if not _typed_source(module.path):
            return None
        if (module.path != file.path or _es_exported(module.root, target)) and not _exports_fixed(self, module.path):
            return None  # an export something may replace (CommonJS emit)
        bound = module.binding(target)
        parent = bound.parent if bound is not None else None
        if parent is None or not ts_scope.top_level(parent if parent.type != "variable_declarator" else parent.parent):
            return None
        if parent.type == "function_declaration" and parent.child_by_field_name("name") == bound:
            if ts_scope.top_declarations(module.root, ("function_signature",), target):
                return None  # overloads: a call is typed by a signature, not the implementation
            if parent.child_by_field_name("body") is None or any(
                n.type in ("assignment_expression", "augmented_assignment_expression")
                and (left := n.child_by_field_name("left")) is not None
                and left.type == "identifier"
                and _text(left) == target
                for n in ts_syntax._walk(module.root)
            ):
                return None
            return module.path, parent, None
        if parent.type == "variable_declarator" and parent.child_by_field_name("name") == bound and _const_declarator(parent):
            value = parent.child_by_field_name("value")
            if value is not None and value.type in _FUNCTION_VALUES:
                return module.path, value, parent
        return None

    def resolve_type(self, path: str, type_name: str) -> list[Node] | None:
        """The declarations of ``type_name`` as ``path`` itself sees it: a
        declaration of the file, or a named import from one relative file."""
        tree = self.tree(path)
        if tree is None:
            return None
        local = self.declarations_in(tree, type_name)
        if local:
            return local
        for child in tree.named_children:
            if child.type != "import_statement":
                continue
            for spec in ts_syntax._walk(child):
                if spec.type != "import_specifier":
                    continue
                name = spec.child_by_field_name("name")
                alias = spec.child_by_field_name("alias")
                if alias is not None:
                    if _text(alias) == type_name:
                        return None  # a renamed import is not followed
                    continue
                if name is None or _text(name) != type_name:
                    continue
                source = child.child_by_field_name("source")
                target = self._relative_file(path, _text(source).strip("'\"")) if source is not None else None
                if target is None:
                    return None
                target_tree = self.tree(str(target))
                if target_tree is None:
                    return None
                found = self.declarations_in(target_tree, _text(name))
                return found or None
        return None

    @staticmethod
    def _relative_file(path: str, specifier: str) -> Path | None:
        """TypeScript's order: the file with .ts, .tsx, .d.ts, then a directory index."""
        if not specifier.startswith("."):
            return None
        base = (Path(path).parent / specifier).resolve()
        stem = Path(str(base)[: -len(base.suffix)]) if base.suffix in {".js", ".jsx", ".mjs", ".cjs"} else base
        candidates = [Path(str(stem) + suffix) for suffix in (".ts", ".tsx", ".d.ts")]
        candidates += [stem / f"index{suffix}" for suffix in (".ts", ".tsx", ".d.ts")]
        if base.suffix in {".ts", ".tsx", ".js", ".jsx"}:
            candidates.append(base)
        for candidate in candidates:
            if candidate.is_file():
                return candidate
        return None

    def receiver_declarations(self, path: str, call: Node, callee: Node) -> list[Node] | None:
        """The declarations of a member read's receiver type, when it is
        resolved soundly (:meth:`receiver_kind`); an inline object type is its
        own declaration."""
        if callee.type != "member_expression":
            return None
        receiver = callee.child_by_field_name("object")
        if receiver is None or receiver.type != "identifier":
            return None
        found = _parameter_annotation(call, _text(receiver))
        if found is None:
            return None
        if not isinstance(found, str):
            return [found]
        return self.resolve_type(path, found)

    @staticmethod
    def _members(decl: Node, accessor: str) -> list[Node]:
        body = decl if decl.type == "object_type" else (decl.child_by_field_name("body") or decl.child_by_field_name("value"))
        if body is None:
            return []
        return [
            member
            for member in ts_syntax._walk(body)
            if (member.type in _CALLABLE_KINDS or member.type in _VALUE_KINDS)
            and _name_of(member) == accessor
            and _enclosing_body(member) == body
        ]

    def member_kind(self, declarations: list[Node], accessor: str) -> str | None:
        """What every member ``accessor`` of ``declarations`` returns, None if none declares it."""
        kinds: set[str] = set()
        for decl in declarations:
            mine = self._members(decl, accessor)
            signatures = [m for m in mine if m.type in _SIGNATURE_KINDS]
            for member in mine:
                if signatures and member.type == "method_definition":
                    continue  # the implementation of an overload set
                kind = _member_kind(member)
                if kind is not None:
                    kinds.add(kind)
        if not kinds:
            return None
        return kinds.pop() if len(kinds) == 1 else "other"

    def receiver_may_return_promise(self, path: str, call: Node, callee: Node, accessor: str) -> bool:
        """Whether any member ``accessor`` of the receiver's declared type, overloads
        and unions included, may return a Promise (see :func:`_may_return_promise`)."""
        declarations = self.receiver_declarations(path, call, callee) or []
        return any(
            _may_return_promise(member) for decl in declarations for member in self._members(decl, accessor)
        )

    def receiver_kind(self, path: str, call: Node, callee: Node, accessor: str) -> str | None:
        """``promise`` / ``sync`` / ``other``, or None when the receiver is not soundly resolved.

        Resolved only for a plain identifier that is a typed PARAMETER of an
        enclosing function, rebound nowhere inside that function, annotated with
        a plain reference to an interface or object type that is not a type
        parameter, or with an inline object type."""
        declarations = self.receiver_declarations(path, call, callee)
        if not declarations:
            return _jsdoc_receiver_kind(self, path, call, callee, accessor)
        return self.member_kind(declarations, accessor)


def _enclosing_body(member: Node) -> Node | None:
    current = member.parent
    while current is not None:
        if current.type in {"class_body", "object_type", "interface_body"}:
            return current
        current = current.parent
    return None


def _enclosing_function(node: Node) -> Node | None:
    current = node.parent
    while current is not None:
        if current.type in _FUNCTION_NODES:
            return current
        current = current.parent
    return None


_TRANSPARENT = frozenset({"parenthesized_expression", "non_null_expression", "as_expression", "satisfies_expression", "type_assertion"})


def _unwrap(call: Node) -> tuple[Node, bool]:
    """The outermost node that is still just the read, and whether a cast says Promise."""
    node, cast = call, False
    while node.parent is not None and node.parent.type in _TRANSPARENT:
        node = node.parent
        if node.type in {"as_expression", "satisfies_expression"} and node.named_children:
            cast = cast or _text(node.named_children[-1]).strip() != "boolean"
        elif node.type == "type_assertion" and node.named_children:
            cast = cast or _text(node.named_children[0]).replace(" ", "") != "<boolean>"
    return node, cast


#: Members a Promise has. A property read off the result that is none of these is
#: not Promise evidence, it is an OBJECT use: a hook returning `{ status }`.
_PROMISE_MEMBERS = frozenset({"then", "catch", "finally"})

PROMISE_USE = "promise"
OBJECT_USE = "object"

#: A refusal reason that starts with this is about an object-shaped result, not a
#: Promise; :func:`refusal` words its headline from that.
OBJECT_RESULT = "its result is used as an object"


def _use_site_kind(top: Node) -> str | None:
    """How the result is used when that rules a boolean fold out: ``"promise"`` (a
    Promise member, a ``Promise.all`` argument, ``expect(..).resolves``), ``"object"``
    (any other property or index read off it), else ``None``."""
    parent = top.parent
    if parent is None:
        return None
    if parent.type == "member_expression" and parent.child_by_field_name("object") == top:
        prop = parent.child_by_field_name("property")
        return PROMISE_USE if prop is not None and _text(prop) in _PROMISE_MEMBERS else OBJECT_USE
    if parent.type == "subscript_expression" and parent.child_by_field_name("object") == top:
        return OBJECT_USE
    holder = parent.parent if parent.type == "array" else parent
    if holder is not None and holder.type == "arguments" and holder.parent is not None:
        call = holder.parent
        fn = call.child_by_field_name("function")
        if fn is not None:
            text = _text(fn)
            if re.fullmatch(r"Promise\s*\.\s*(all|allSettled|race|any)", text):
                return PROMISE_USE
            outer = call.parent
            if text == "expect" and outer is not None and outer.type == "member_expression":
                prop = outer.child_by_field_name("property")
                if prop is not None and _text(prop) in {"resolves", "rejects"}:
                    return PROMISE_USE
    return None


def _boolean_consumed(node: Node) -> bool:
    """Whether the read's value is only tested: a condition, a ternary condition, an
    operand of ``!``, or an operand of ``&&``/``||``/``??`` that is itself tested.
    A Promise there is always truthy, so there is no type to preserve."""
    while True:
        parent = node.parent
        if parent is None:
            return False
        kind = parent.type
        if kind == "parenthesized_expression":
            node = parent
        elif kind in {"if_statement", "while_statement", "do_statement", "for_statement"}:
            return parent.child_by_field_name("condition") == node
        elif kind == "ternary_expression":
            return parent.child_by_field_name("condition") == node
        elif kind == "unary_expression":
            operator = parent.child_by_field_name("operator")
            return operator is not None and _text(operator) == "!"
        elif kind == "binary_expression" and _text(parent.child_by_field_name("operator")) in {"&&", "||", "??"}:
            node = parent
        else:
            return False


def _bound_read_kind(top: Node) -> str | None:
    """The read is bound (``const p = <read>``) and ``p`` is later used in the same
    scope in a way no boolean survives: ``"promise"`` for ``await``, a Promise member,
    a ``Promise.*`` argument or a return from a function annotated Promise,
    ``"object"`` for a property read, a destructuring, or an index. A Promise use
    wins when both occur."""
    parent = top.parent
    if parent is None or parent.type != "variable_declarator" or parent.child_by_field_name("value") != top:
        return None
    target = parent.child_by_field_name("name")
    if target is None or target.type != "identifier":
        return OBJECT_USE  # a destructured binding of the result
    name = _text(target)
    scope = parent.parent.parent if parent.parent is not None else None
    if scope is None:
        return None
    found = None
    for node in ts_syntax._walk(scope):
        if node.type != "identifier" or _text(node) != name or node == target:
            continue
        kind = _use_site_kind(node)
        if node.parent is not None and node.parent.type == "await_expression":
            kind = PROMISE_USE
        holder = node.parent
        if holder is not None and holder.type == "return_statement":
            function = _enclosing_function(holder)
            if function is not None and declared_return_kind(function) == "promise":
                kind = PROMISE_USE
        if kind == PROMISE_USE:
            return PROMISE_USE
        found = found or kind
    return found


def _returned(top: Node) -> tuple[Node | None, bool]:
    """``(function, composite)``: the function whose result this expression is,
    and whether it is only an arm or operand of what is returned."""
    node, composite = top, False
    while True:
        parent = node.parent
        if parent is None:
            return None, False
        if parent.type in _TRANSPARENT:
            node = parent
        elif parent.type == "ternary_expression" and parent.child_by_field_name("condition") != node:
            composite, node = True, parent
        elif parent.type == "binary_expression" and _text(parent.child_by_field_name("operator")) in {"&&", "||", "??"}:
            composite, node = True, parent
        elif parent.type == "return_statement":
            return _enclosing_function(parent), composite
        elif parent.type == "arrow_function" and parent.child_by_field_name("body") == node:
            return parent, composite
        else:
            return None, False


def _binds(pattern: Node | None, name: str) -> bool:
    return pattern is not None and any(
        n.type in {"identifier", "shorthand_property_identifier_pattern"} and _text(n) == name
        for n in ts_syntax._walk(pattern)
    )


def _rebinds(body: Node, name: str) -> bool:
    """Whether ``name`` is bound, assigned or declared anywhere inside ``body``."""
    for node in ts_syntax._walk(body):
        kind = node.type
        if kind == "variable_declarator" and _binds(node.child_by_field_name("name"), name):
            return True
        if kind in {"required_parameter", "optional_parameter", "rest_parameter"} and _binds(node.child_by_field_name("pattern"), name):
            return True
        if kind == "arrow_function":
            single = node.child_by_field_name("parameter")
            if single is not None and _binds(single, name):
                return True
        if kind == "for_in_statement" and _binds(node.child_by_field_name("left"), name):
            return True
        if kind == "catch_clause" and _binds(node.child_by_field_name("parameter"), name):
            return True
        if kind in {"function_declaration", "function_expression", "function", "class_declaration", "class", "generator_function_declaration"}:
            own = node.child_by_field_name("name")
            if own is not None and _text(own) == name:
                return True
        if kind in {"assignment_expression", "augmented_assignment_expression"} and _binds(node.child_by_field_name("left"), name):
            return True
        if kind == "import_statement" and _binds(node, name):
            return True
    return False


def _type_parameters(node: Node) -> set[str]:
    declared = node.child_by_field_name("type_parameters")
    if declared is None:
        return set()
    return {_text(n) for n in ts_syntax._walk(declared) if n.type == "type_identifier"}


def _parameter_type(call: Node, name: str) -> str | None:
    """The plain type name annotating ``name`` when it is a typed parameter of an
    enclosing function and nothing inside that function rebinds it."""
    found = _parameter_annotation(call, name)
    return found if isinstance(found, str) else None


def _parameter_annotation(call: Node, name: str) -> str | Node | None:
    """What annotates ``name`` when it is a typed parameter of an enclosing
    function and nothing inside that function rebinds it: a plain type name
    that is no type parameter, or an inline object type (``client: { isOn(k:
    string): boolean }``), whose members are the receiver's declared ones."""
    generics: set[str] = set()
    node = call.parent
    while node is not None:
        generics |= _type_parameters(node)
        if node.type in _FUNCTION_NODES:
            params = node.child_by_field_name("parameters")
            single = node.child_by_field_name("parameter")
            candidates = list(params.named_children) if params is not None else []
            if single is not None:
                candidates.append(single)
            for param in candidates:
                pattern = param.child_by_field_name("pattern") if param.type in {"required_parameter", "optional_parameter"} else param
                if pattern is None or not _binds(pattern, name):
                    continue
                if pattern.type != "identifier" or param.type != "required_parameter":
                    return None
                annotation = param.child_by_field_name("type")
                body = node.child_by_field_name("body")
                if annotation is None or (body is not None and _rebinds(body, name)):
                    return None
                named = list(annotation.named_children)
                if len(named) == 1 and named[0].type == "object_type":
                    return named[0]
                if len(named) != 1 or named[0].type != "type_identifier":
                    return None
                type_name = _text(named[0])
                outer = node.parent
                while outer is not None:
                    generics |= _type_parameters(outer)
                    outer = outer.parent
                return None if type_name in generics else type_name
        node = node.parent
    return None


def _first_argument(call: Node, index: int = 0) -> tuple[str | None, bool]:
    """``(the key literal, whether the argument could name some key)``, of the
    argument at ``index`` (the first by default)."""
    args = call.child_by_field_name("arguments")
    named = [a for a in args.named_children if a.type != "comment"] if args is not None else []
    if len(named) <= index:
        return None, False
    first = named[index]
    if first.type == "string":
        if first.child_count == 3 and first.children[1].type == "string_fragment":
            return _text(first.children[1]), False
        return None, False
    return None, first.type in {"identifier", "member_expression", "template_string", "subscript_expression"}


def _property_argument(call: Node, prop: str) -> tuple[str | None, bool]:
    """:func:`_first_argument` for an accessor whose key is the ``prop`` property of its object argument.

    A read whose object the property-key rules decline (a spread, a computed
    name, code that could run) is none of this pass's: it is not a read it can
    fold, so it is left as it always was.
    """
    if ts_syntax.declined_by_object_key_rules(call, prop, awaited=False):
        return None, False
    args = call.child_by_field_name("arguments")
    obj = args.named_children[0] if args is not None and args.named_children else None
    if obj is None or obj.type != "object":
        return None, False
    for pair in obj.named_children:
        key = pair.child_by_field_name("key") if pair.type == "pair" else None
        value = pair.child_by_field_name("value") if pair.type == "pair" else None
        if key is None or value is None or _text(key) != prop:
            continue
        if value.type == "string":
            if value.child_count == 3 and value.children[1].type == "string_fragment":
                return _text(value.children[1]), False
            return None, False
        return None, value.type in {"identifier", "member_expression", "template_string", "subscript_expression"}
    return None, False


#: The read ``rules/ts.toml``'s optional-chain rules match without a configured accessor.
_OPTIONAL_BUILTINS = ("boolVariation",)


def _mentions_optional_builtin(paths: list[str]) -> bool:
    """Whether any of ``paths`` spells ``?.boolVariation``: without one there is
    nothing to plan, and the repository is not read."""
    for path in dict.fromkeys(paths):
        if _EXTENSIONS.get(Path(path).suffix) is None:
            continue
        try:
            source = mock_stubs._read_exact(path)
        except (OSError, UnicodeDecodeError):
            continue
        if any(f"?.{name}" in source for name in _OPTIONAL_BUILTINS):
            return True
    return False

_PURE_RECEIVER = re.compile(r"\A(this\.)?[A-Za-z_$][A-Za-z0-9_$]*(\.[A-Za-z_$][A-Za-z0-9_$]*)*\Z")


def _optional_literal_comparison(call: Node, callee: Node) -> bool:
    """Whether ``call`` is a read the optional-chain rules of ``rules/ts.toml``
    fold: ``recv?.read(…)``, ``recv`` a name chain, as the left of ``===``,
    ``==``, ``!==``, ``!=`` or ``??`` with ``true`` or ``false`` on the right."""
    if callee.type != "member_expression" or any(c.type == "?." for c in call.children):
        return False
    receiver = callee.child_by_field_name("object")
    if callee.child_by_field_name("optional_chain") is None or receiver is None:
        return False
    if not _PURE_RECEIVER.match(_text(receiver)):
        return False
    parent = call.parent
    if parent is None or parent.type != "binary_expression" or parent.child_by_field_name("left") != call:
        return False
    operator = parent.child_by_field_name("operator")
    right = parent.child_by_field_name("right")
    return (
        operator is not None
        and _text(operator) in ("===", "==", "!==", "!=", "??")
        and right is not None
        and right.type in ("true", "false")
    )


def _nullable_parameter_type(call: Node, name: str) -> str | None:
    """The type name annotating ``name`` when it is a parameter of an enclosing
    function annotated ``T``, ``T | undefined`` or ``T | null`` (any mix), and
    nothing in the function rebinds it."""
    node = call.parent
    while node is not None:
        if node.type in _FUNCTION_NODES:
            params = node.child_by_field_name("parameters")
            for param in list(params.named_children) if params is not None else []:
                pattern = param.child_by_field_name("pattern") if param.type in {"required_parameter", "optional_parameter"} else param
                if pattern is None or not _binds(pattern, name):
                    continue
                if pattern.type != "identifier":
                    return None
                annotation = param.child_by_field_name("type")
                body = node.child_by_field_name("body")
                if annotation is None or (body is not None and _rebinds(body, name)):
                    return None
                names: list[str] = []
                stack = list(annotation.named_children)
                while stack:
                    member = stack.pop()
                    if member.type in ("union_type", "parenthesized_type"):
                        stack.extend(member.named_children)
                    elif member.type == "literal_type" and _text(member) in ("undefined", "null"):
                        continue
                    elif member.type == "predefined_type" and _text(member) in ("undefined", "null"):
                        continue
                    elif member.type == "type_identifier":
                        names.append(_text(member))
                    else:
                        return None
                if len(names) != 1:
                    return None
                generics: set[str] = set()
                outer = call.parent
                while outer is not None:
                    generics |= _type_parameters(outer)
                    outer = outer.parent
                return None if names[0] in generics else names[0]
        node = node.parent
    return None


def _package_types_file(repo: _Repo, path: str, specifier: str) -> Path | None:
    """The declaration file an installed package ``specifier`` gives
    TypeScript: its ``package.json`` ``types``/``typings``, else ``index.d.ts``,
    in the nearest ``node_modules`` up to the repository (``@types/`` too)."""
    if specifier.startswith((".", "/")) or not specifier:
        return None
    parts = specifier.split("/")
    package = "/".join(parts[:2]) if specifier.startswith("@") else parts[0]
    if package != specifier:
        return None  # a deep import is not followed
    typings = "@types/" + (package[1:].replace("/", "__") if package.startswith("@") else package)
    root = repo.root if repo.root.is_dir() else repo.root.parent
    directory = Path(path).resolve().parent
    while True:
        for name in (package, typings):
            base = directory / "node_modules" / name
            manifest = base / "package.json"
            entry = None
            if manifest.is_file():
                try:
                    data = json.loads(manifest.read_text(encoding="utf-8"))
                except (OSError, UnicodeDecodeError, ValueError):
                    return None
                if not isinstance(data, dict) or "exports" in data or "typesVersions" in data:
                    return None  # resolved by conditions this does not model
                entry = data.get("types") or data.get("typings")
            candidate = base / entry if isinstance(entry, str) else base / "index.d.ts"
            if candidate.is_file():
                return candidate
        if directory == root or directory.parent == directory:
            return None
        directory = directory.parent


def _package_receiver_kind(repo: _Repo, path: str, call: Node, callee: Node, accessor: str) -> str | None:
    """``promise`` / ``sync`` / ``other`` for ``accessor`` of a receiver parameter
    whose type (``T``, ``T | undefined``) is imported by name from an installed
    package and declared, as a class or interface, in that package's declaration
    file; None when any step is not certain."""
    if callee.type != "member_expression":
        return None
    receiver = callee.child_by_field_name("object")
    if receiver is None or receiver.type != "identifier":
        return None
    type_name = _nullable_parameter_type(call, _text(receiver))
    tree = repo.tree(path)
    if type_name is None or tree is None:
        return None
    specifier = None
    for child in tree.named_children:
        if child.type != "import_statement":
            continue
        for spec in ts_syntax._walk(child):
            if spec.type == "import_specifier" and spec.child_by_field_name("alias") is None:
                imported = spec.child_by_field_name("name")
                source = child.child_by_field_name("source")
                if imported is not None and _text(imported) == type_name and source is not None:
                    specifier = _text(source).strip("'\"")
    if specifier is None:
        return None
    declarations_file = _package_types_file(repo, path, specifier)
    declarations = repo.tree(str(declarations_file)) if declarations_file is not None else None
    if declarations is None:
        return None
    found: list[Node] = []
    for child in declarations.named_children:
        if child.type == "export_statement" and child.child_by_field_name("declaration") is None:
            return None  # `export *`, `export { … }`, `export =`: the name may be another declaration
        if child.type in ("module", "internal_module"):
            return None
        node = child.child_by_field_name("declaration") if child.type == "export_statement" else child
        exported = child.type == "export_statement"
        if node is not None and node.type == "ambient_declaration":
            inner = node.named_children[0] if node.named_children else None
            if inner is None or inner.type not in ("class_declaration", "abstract_class_declaration", "interface_declaration"):
                if _text(node).lstrip().startswith(("declare module", "declare global", "declare namespace")):
                    return None
                continue
            node = inner
        if node is None or node.type not in ("class_declaration", "abstract_class_declaration", "interface_declaration"):
            continue
        if _name_of(node) != type_name:
            continue
        if not exported:
            return None  # a declaration of the name the package does not export as itself
        found.append(node)
    return _declared_member_kind(found, accessor)


def _declared_member_kind(declarations: list[Node], accessor: str) -> str | None:
    """``promise`` / ``sync`` / ``other`` for ``accessor`` across ``declarations``
    (merged interfaces, a class, overloads): None when none declares it."""
    kinds: set[str] = set()
    for node in declarations:
        for member in _Repo._members(node, accessor):
            kind = _member_kind(member)
            if kind is not None:
                kinds.add(kind)
    if not kinds:
        return None
    return kinds.pop() if len(kinds) == 1 else "other"


# --- installed packages and LaunchDarkly's server SDKs -------------------------------------------
#
# A read whose Promise is declared only in an installed package's types, or
# whose client is a LaunchDarkly server SDK's, says nothing in the repository
# itself. What this section adds is EVIDENCE only: it never proves a read
# synchronous for a fold the rules would not already make.
#
# What it reads of the disk (``package.json`` files, installed declaration
# files) is kept for the whole run (:func:`source_index.run_memo`): a run
# edits source files only, never a manifest or ``node_modules``.


#: LaunchDarkly's JavaScript packages whose client reads synchronously
#: (``boolVariation(key, defaultValue): boolean``, ``variation`` from the flag
#: store), or that hold no flag client at all. Read off the published types in
#: 2026-12 (``@launchdarkly/js-client-sdk-common`` 1.35.5 for the client SDKs
#: built on it). Every OTHER ``@launchdarkly/*``, ``launchdarkly-*`` or
#: ``ldclient-node`` package counts as a server SDK, whose
#: ``variation``/``boolVariation``/… return a Promise
#: (``@launchdarkly/js-server-sdk-common`` 2.27.0, which the Node, edge and
#: serverless SDKs re-export): a package that does not exist yet must not be
#: trusted by default.
_LAUNCHDARKLY_SYNC_PACKAGES = frozenset(
    {
        # client SDKs (synchronous reads)
        "@launchdarkly/js-client-sdk", "@launchdarkly/js-client-sdk-common", "@launchdarkly/node-client-sdk",
        "@launchdarkly/react-native-client-sdk", "@launchdarkly/vue-client-sdk",
        "launchdarkly-js-client-sdk", "launchdarkly-js-sdk-common", "launchdarkly-react-client-sdk",
        "launchdarkly-node-client-sdk", "launchdarkly-electron-client-sdk", "launchdarkly-vue-client-sdk",
        # no flag client
        "@launchdarkly/js-sdk-common", "@launchdarkly/observability", "@launchdarkly/observability-next",
        "@launchdarkly/observability-react-native", "@launchdarkly/session-replay", "@launchdarkly/o11y",
        "@launchdarkly/toolbar", "@launchdarkly/eventsource", "launchdarkly-eventsource", "@launchdarkly/sdk-meta",
        "@launchdarkly/ldcli", "@launchdarkly/mcp-server", "launchdarkly-api-typescript", "launchdarkly-typegen",
        "launchdarkly-js-test-helpers", "@launchdarkly/client-testing-plugin",
    }
)
#: ``ldclient-node`` is the Node server SDK's name before it was renamed.
_LAUNCHDARKLY_PACKAGE = re.compile(r"\A(?:@launchdarkly/[^/]+|launchdarkly-[^/]+|ldclient-node)\Z")
#: Text that may name a LaunchDarkly package, for the cheap pre-check.
_LAUNCHDARKLY_TEXT = ("launchdarkly", "ldclient")
#: A LaunchDarkly server client's reads, all of which return a Promise.
_LAUNCHDARKLY_SERVER_READS = frozenset(
    f"{kind}{suffix}"
    for kind in ("variation", "boolVariation", "stringVariation", "numberVariation", "jsonVariation")
    for suffix in ("", "Detail")
)
#: Featureflip's own JavaScript SDKs: ``boolVariation(…): boolean`` in every release.
_FEATUREFLIP_SYNC_PACKAGES = frozenset({"@featureflip/js", "@featureflip/node", "@featureflip/browser", "@featureflip/react"})
#: What of an installed package is read before giving up on it (unknown, never
#: synchronous): its declaration files, in number and in bytes.
_PACKAGE_FILE_LIMIT = 5000
_PACKAGE_BYTE_LIMIT = 32 * 1024 * 1024
#: Depth of type aliases followed inside a package (``type B = A; type A = Promise<…>``).
_ALIAS_DEPTH = 4


def _memo(repo: _Repo, name: str) -> dict:
    """The run's memo ``name`` (:func:`source_index.run_memo`), or the plan's
    own outside a run."""
    memo = source_index.run_memo(f"ts_async_reads.{name}")
    return memo if memo is not None else repo.__dict__.setdefault(f"_{name}", {})


def _package_name(specifier: str) -> str | None:
    """The package a bare module specifier names: ``@scope/pkg/sub`` ->
    ``@scope/pkg``; Deno's ``npm:pkg@1/sub`` and ``jsr:@scope/pkg@1`` -> the
    package, version dropped."""
    if specifier.startswith(("npm:", "jsr:")):
        specifier = specifier[4:].lstrip("/")
        versioned = True
    else:
        versioned = False
    if not specifier or specifier.startswith((".", "/", "node:")) or "\\" in specifier or ":" in specifier:
        return None
    parts = specifier.split("/")
    if specifier.startswith("@"):
        if len(parts) < 2 or not parts[1]:
            return None
        name = parts[1].split("@")[0] if versioned else parts[1]
        return f"{parts[0]}/{name}" if name else None
    name = parts[0].split("@")[0] if versioned else parts[0]
    return name or None


def _launchdarkly_server_package(package: str) -> bool:
    return _LAUNCHDARKLY_PACKAGE.match(package) is not None and package not in _LAUNCHDARKLY_SYNC_PACKAGES


def _string_specifier(node: Node | None) -> str | None:
    if node is None or node.type != "string":
        return None
    fragments = node.named_children
    if len(fragments) != 1 or fragments[0].type != "string_fragment":
        return None
    return _text(fragments[0])


def _import_source(statement: Node) -> str | None:
    """The specifier of an import or re-export, ``import x = require("…")`` included."""
    source = _string_specifier(statement.child_by_field_name("source"))
    if source is None and statement.type == "import_statement":
        for clause in statement.named_children:
            if clause.type == "import_require_clause":
                source = next((_string_specifier(c) for c in clause.named_children if c.type == "string"), None)
    return source


def _imported_packages(repo: _Repo, path: str) -> frozenset[str]:
    """Every package the file loads by a bare specifier: an import or
    re-export (``import x = require(…)`` too), ``require(…)`` or ``import(…)``."""
    cache = repo.__dict__.setdefault("_imported_packages", {})
    found = cache.get(path)
    if found is not None:
        return found
    tree = repo.tree(path)
    names: set[str] = set()
    if tree is not None:
        for node in ts_syntax._walk(tree):
            specifier = None
            if node.type in ("import_statement", "export_statement"):
                specifier = _import_source(node)
            elif node.type == "call_expression":
                function = node.child_by_field_name("function")
                args = node.child_by_field_name("arguments")
                if function is not None and function.type in ("identifier", "import") and _text(function) in ("require", "import"):
                    first = [a for a in args.named_children if a.type != "comment"] if args is not None else []
                    specifier = _string_specifier(first[0]) if first else None
            package = _package_name(specifier) if specifier is not None else None
            if package is not None:
                names.add(package)
    found = cache[path] = frozenset(names)
    return found


def _checkout_top(repo_dir: str | Path) -> Path:
    root = Path(repo_dir)
    return Path(source_index.checkout_root(str(root))).resolve() if root.is_dir() else root.resolve().parent


def _manifest(file: Path) -> dict | None:
    """A ``package.json``, parsed (once per run per version of the file)."""
    try:
        stat = file.stat()
    except OSError:
        return None
    memo = source_index.run_memo("ts_async_reads.manifest")
    key = (str(file), stat.st_mtime_ns, stat.st_size)
    if memo is not None and key in memo:
        return memo[key]
    try:
        data = json.loads(file.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        data = None
    data = data if isinstance(data, dict) else None
    if memo is not None:
        memo[key] = data
    return data


def _declared_dependencies(data: dict | None) -> dict[str, str]:
    found: dict[str, str] = {}
    for field in ("dependencies", "devDependencies", "peerDependencies", "optionalDependencies"):
        value = (data or {}).get(field)
        if isinstance(value, dict):
            found.update((k, v if isinstance(v, str) else "") for k, v in value.items() if isinstance(k, str))
    return found


def _workspace_packages(top: Path) -> dict[str, Path]:
    """Every ``package.json`` of the checkout outside ``node_modules``, by its
    ``name``: the packages a workspace dependency can name. Walked once per run."""
    memo = source_index.run_memo("ts_async_reads.workspace_packages")
    if memo is not None and top in memo:
        return memo[top]
    found: dict[str, Path] = {}
    for current, directories, files in os.walk(top):
        # Not another checkout inside this one (a worktree, a submodule, a
        # nested clone: a directory holding `.git`), nor tool state.
        directories[:] = [
            d for d in directories
            if d not in {"node_modules", ".git", ".worktrees", ".claude"} and not (Path(current) / d / ".git").exists()
        ]
        if "package.json" in files:
            name = (_manifest(Path(current) / "package.json") or {}).get("name")
            if isinstance(name, str):
                found.setdefault(name, Path(current))
    if memo is not None:
        memo[top] = found
    return found


def _dependencies_in_reach(top: Path, path: str) -> frozenset[str]:
    """Every package a ``package.json`` from the file's directory up to the
    checkout's root depends on (any dependency field), and, transitively,
    every package a dependency INSIDE the checkout depends on: one named
    like a ``package.json`` of the checkout (a ``workspace:`` spec or a plain
    version), or a ``file:``/``link:`` path to one. An ``npm:`` alias counts
    as the package it names too."""
    directory = Path(path).resolve().parent
    memo = source_index.run_memo("ts_async_reads.dependencies_in_reach")
    if memo is not None and (top, directory) in memo:
        return memo[(top, directory)]
    queue: list[tuple[str, str, Path]] = []
    current = directory
    while True:
        manifest = current / "package.json"
        if manifest.is_file():
            queue.extend((n, s, current) for n, s in _declared_dependencies(_manifest(manifest)).items())
        if current == top or current.parent == current or top not in current.parents:
            break
        current = current.parent
    workspace: dict[str, Path] | None = None
    names: set[str] = set()
    visited: set[Path] = set()
    while queue:
        name, spec, base = queue.pop()
        names.add(name)
        aliased = _package_name(spec) if spec.startswith("npm:") else None
        if aliased is not None:
            names.add(aliased)
        target: Path | None = None
        if spec.startswith(("file:", "link:")):
            candidate = (base / spec.split(":", 1)[1]).resolve()
            target = candidate if (candidate / "package.json").is_file() else None
        else:
            if workspace is None:
                workspace = _workspace_packages(top)
            target = workspace.get(name)
        if target is None or target in visited:
            continue
        visited.add(target)
        queue.extend((n, s, target) for n, s in _declared_dependencies(_manifest(target / "package.json")).items())
    found = frozenset(names)
    if memo is not None:
        memo[(top, directory)] = found
    return found


def _launchdarkly_server_why(repo: _Repo, path: str) -> str | None:
    """Why a LaunchDarkly server client may be what a read goes through: the
    file loads a LaunchDarkly server SDK, or a ``package.json`` over it (or a
    workspace package it depends on) depends on one."""
    for package in sorted(_imported_packages(repo, path)):
        if _launchdarkly_server_package(package):
            return f"the file loads {package}, a LaunchDarkly server SDK whose reads return a Promise"
    for package in sorted(_dependencies_in_reach(Path(repo.checkout).resolve(), path)):
        if _launchdarkly_server_package(package):
            return f"its package depends on {package}, a LaunchDarkly server SDK whose reads return a Promise"
    return None


def _installed_package_dirs(repo: _Repo, path: str, package: str) -> list[Path]:
    """The nearest installed copy of ``package`` and of its ``@types`` package,
    looked up from the file's directory to the checkout's root."""
    top = Path(repo.checkout).resolve()
    directory = Path(path).resolve().parent
    memo = _memo(repo, "installed_package_dirs")
    key = (top, directory, package)
    if key in memo:
        return memo[key]
    typings = "@types/" + (package[1:].replace("/", "__") if package.startswith("@") else package)
    found: list[Path] = []
    for name in (package, typings):
        current = directory
        while True:
            candidate = current / "node_modules" / name
            if candidate.is_dir():
                found.append(candidate.resolve())
                break
            if current == top or current.parent == current or top not in current.parents:
                break
            current = current.parent
    memo[key] = found
    return found


def _package_declaration_files(repo: _Repo, directory: Path) -> list[Path] | None:
    """The declaration files of an installed package (its own, not its
    dependencies'); None when there are more, in number or bytes, than are read."""
    memo = _memo(repo, "package_declaration_files")
    if directory in memo:
        return memo[directory]
    files: list[Path] | None = []
    size = 0
    for current, directories, names in os.walk(directory):
        directories[:] = [d for d in directories if d != "node_modules"]
        for name in names:
            if name.endswith((".d.ts", ".d.mts", ".d.cts")):
                file = Path(current) / name
                files.append(file)
                try:
                    size += file.stat().st_size
                except OSError:
                    pass
        if len(files) > _PACKAGE_FILE_LIMIT or size > _PACKAGE_BYTE_LIMIT:
            files = None
            break
    memo[directory] = files
    return files


_DECLARED_KINDS = _CALLABLE_KINDS | _VALUE_KINDS
_TYPE_DECLARATIONS = frozenset({"class_declaration", "abstract_class_declaration", "interface_declaration"})
_ALIAS_DECLARATIONS = frozenset({"type_alias_declaration"})


#: Declaration text kept in memory for a run, across packages: past it, a
#: package's files are read again for each name asked of them.
_PACKAGE_TEXT_LIMIT = 128 * 1024 * 1024


def _package_texts(repo: _Repo, directory: Path) -> list[tuple[Path, bytes]] | None:
    """Every declaration file of an installed package with its bytes, read once
    per run while the run's text budget lasts; None when the package is
    unknown (:func:`_package_declaration_files`)."""
    memo = _memo(repo, "package_texts")
    if directory in memo:
        return memo[directory]
    files = _package_declaration_files(repo, directory)
    if files is None:
        memo[directory] = None
        return None
    texts: list[tuple[Path, bytes]] = []
    for file in files:
        try:
            texts.append((file, file.read_bytes()))
        except OSError:
            continue
    size = sum(len(data) for _f, data in texts)
    held = memo.get("__bytes__", 0)
    if held + size <= _PACKAGE_TEXT_LIMIT:
        memo[directory] = texts
        memo["__bytes__"] = held + size
    return texts


def _package_declarations(repo: _Repo, path: str, package: str, name: str, kinds: frozenset[str]) -> list[tuple[Path, Node]] | None:
    """Every declaration of one of ``kinds`` named ``name`` in the installed
    package's declaration files; None when the package is installed but too
    big to read (unknown). Kept per package directory for the run."""
    found: list[tuple[Path, Node]] = []
    needle = name.encode()
    memo = _memo(repo, "package_declarations")
    for directory in _installed_package_dirs(repo, path, package):
        key = (directory, name, kinds)
        if key not in memo:
            texts = _package_texts(repo, directory)
            hits: list[tuple[Path, Node]] | None = None if texts is None else []
            for file, data in texts or []:
                if needle not in data:
                    continue
                tree = ts_syntax._parse(data.decode("utf-8", "replace"), "ts")
                if tree is None:
                    continue
                hits.extend((file, node) for node in ts_syntax._walk(tree) if node.type in kinds and _name_of(node) == name)
            memo[key] = hits
        hits = memo[key]
        if hits is None:
            return None
        found.extend(hits)
    return found


def _type_body(node: Node | None) -> Node | None:
    """The type a ``type_annotation`` (or parenthesized type) holds."""
    while node is not None and node.type in ("type_annotation", "parenthesized_type"):
        inner = [c for c in node.named_children if c.type != "comment"]
        node = inner[0] if inner else None
    return node


def _names_promise(repo: _Repo, path: str, package: str, node: Node | None, depth: int = 0) -> bool:
    """Whether a type of a package's declaration names a Promise, directly
    or through a type alias the package declares."""
    if node is None:
        return False
    if _PROMISE_NAMED.search(_text(node)):
        return True
    if depth >= _ALIAS_DEPTH:
        return False
    for part in ts_syntax._walk(node):
        if part.type != "type_identifier":
            continue
        for _file, alias in _package_declarations(repo, path, package, _text(part), _ALIAS_DECLARATIONS) or []:
            if _names_promise(repo, path, package, alias.child_by_field_name("value"), depth + 1):
                return True
    return False


def _function_return(repo: _Repo, path: str, package: str, node: Node | None, depth: int = 0) -> Node | None:
    """The return type of a function type, through the package's type aliases
    (``isEnabled: Check`` with ``type Check = (k) => Promise<boolean>``)."""
    node = _type_body(node)
    if node is None:
        return None
    if node.type == "function_type":
        return node.child_by_field_name("return_type")
    if node.type == "type_identifier" and depth < _ALIAS_DEPTH:
        for _file, alias in _package_declarations(repo, path, package, _text(node), _ALIAS_DECLARATIONS) or []:
            found = _function_return(repo, path, package, alias.child_by_field_name("value"), depth + 1)
            if found is not None:
                return found
    return None


def _says_promise(repo: _Repo, path: str, package: str, node: Node) -> bool:
    """Whether a package's declaration says its result is a Promise: ``async``,
    or a return type naming one (``boolean | Promise<boolean>``, an alias such
    as ``MaybePromise<boolean>``, a package alias of one), its own or its
    function type's. A Promise named anywhere else in it (a callback
    parameter's type) is not."""
    if _member_kind(node) == "promise":
        return True
    returns: Node | None = None
    if node.type in _CALLABLE_KINDS:
        returns = node.child_by_field_name("return_type")
    elif node.type in _VALUE_KINDS:
        value = node.child_by_field_name("value")
        if value is not None and value.type in _FUNCTION_VALUES:
            if _has_async_token(value):
                return True
            returns = value.child_by_field_name("return_type")
        else:
            returns = _function_return(repo, path, package, node.child_by_field_name("type"))
    return _names_promise(repo, path, package, returns)


def _may_say_promise(repo: _Repo, path: str, package: str, node: Node) -> bool:
    """:func:`_says_promise`, or a return type that may be one (``any``, an
    object, a type this cannot expand: :func:`_may_return_promise`)."""
    return _says_promise(repo, path, package, node) or _may_return_promise(node)


def _shown_package_file(file: Path) -> str:
    parts = file.parts
    return "/".join(parts[parts.index("node_modules"):]) if "node_modules" in parts else file.name


def _type_import(tree: Node, type_name: str) -> tuple[str, bool] | None:
    """``(specifier, by name)`` of the import binding ``type_name``: by name and
    unrenamed (a type-only import too), or as the default or
    ``import x = require(…)`` binding (``by name`` False)."""
    for child in tree.named_children:
        if child.type != "import_statement":
            continue
        source = _import_source(child)
        for spec in ts_syntax._walk(child):
            if spec.type == "import_specifier" and spec.child_by_field_name("alias") is None:
                imported = spec.child_by_field_name("name")
                if imported is not None and _text(imported) == type_name and source is not None:
                    return source, True
            elif spec.type in ("import_clause", "import_require_clause") and source is not None:
                own = next((c for c in spec.named_children if c.type == "identifier"), None)
                if own is not None and _text(own) == type_name:
                    return source, False
    return None


def _featureflip_receiver(repo: _Repo, path: str, call: Node, callee: Node) -> bool:
    """Whether the read's receiver is a Featureflip SDK client: a parameter
    typed with a type imported from one, or the one ``const`` of the file bound
    to ``new C(…)``, ``C.get(…)``/``C.create(…)`` (awaited or not) or ``f(…)``,
    with ``C``/``f`` imported from one."""
    if callee.type != "member_expression":
        return False
    receiver = callee.child_by_field_name("object")
    tree = repo.tree(path)
    if receiver is None or receiver.type != "identifier" or tree is None or b"@featureflip/" not in (tree.text or b""):  # root-text-ok
        return False
    type_name = _nullable_parameter_type(call, _text(receiver))
    if type_name is not None:
        imported = _type_import(tree, type_name)
        return imported is not None and imported[1] and _package_name(imported[0]) in _FEATUREFLIP_SYNC_PACKAGES
    value = _const_value(tree, receiver)
    if value is not None and value.type == "await_expression":
        inner = [c for c in value.named_children if c.type != "comment"]
        value = inner[0] if inner else None
    if value is None or value.type not in ("new_expression", "call_expression"):
        return False
    maker = value.child_by_field_name("constructor" if value.type == "new_expression" else "function")
    if maker is not None and maker.type == "member_expression" and value.type == "call_expression":
        prop = maker.child_by_field_name("property")
        if prop is None or _text(prop) not in ("get", "create"):
            return False
        maker = maker.child_by_field_name("object")
    if maker is None or maker.type != "identifier":
        return False
    imported = _import_of(tree, maker)
    return imported is not None and _package_name(imported[0]) in _FEATUREFLIP_SYNC_PACKAGES


def _receiver_proven_sync(repo: _Repo, path: str, call: Node, callee: Node, accessor: str) -> bool:
    """Whether something already says the read is synchronous: its receiver's
    declared type (the repository's, or the package's own exported one), an
    audited SDK accessor, or a Featureflip client."""
    return (
        repo.receiver_kind(path, call, callee, accessor) == "sync"
        or _package_receiver_kind(repo, path, call, callee, accessor) == "sync"
        or _audited_sync_read(repo, path, call, callee)
        or _featureflip_receiver(repo, path, call, callee)
    )


#: How far the repository modules a file loads are followed, and how many,
#: before the reach is called unknown (:func:`_reachable_packages`).
_REACH_DEPTH = 8
_REACH_FILES = 400


def _module_specifiers(repo: _Repo, path: str) -> tuple[list[str], bool]:
    """Every module specifier the file loads (imports and re-exports, type
    ones and ``import x = require(…)`` included, ``require``/``import()`` of a
    literal), and whether it also loads one no literal names (``import(x)``)."""
    tree = repo.tree(path)
    if tree is None:
        return [], True
    found: list[str] = []
    computed = False
    for node in ts_syntax._walk(tree):
        if node.type in ("import_statement", "export_statement"):
            source = _import_source(node)
            if source is not None:
                found.append(source)
        elif node.type == "call_expression":
            function = node.child_by_field_name("function")
            if function is not None and function.type in ("identifier", "import") and _text(function) in ("require", "import"):
                args = node.child_by_field_name("arguments")
                first = [a for a in args.named_children if a.type != "comment"] if args is not None else []
                specifier = _string_specifier(first[0]) if first else None
                if specifier is None:
                    computed = True
                else:
                    found.append(specifier)
    return found, computed


def _reachable_packages(repo: _Repo, path: str) -> frozenset[str]:
    """Every package the file can load: the packages it and every module of
    the repository it reaches load (relative imports, compiler ``paths``/
    ``baseUrl`` aliases and workspace package sources, through the
    key-constant resolver), followed to :data:`_REACH_DEPTH`; plus every
    dependency the nearest ``package.json`` files (and the workspace
    packages they reach) declare whenever anything on the way cannot be
    resolved; plus the installed dependencies of each of those packages, one
    step (a type a package re-exports from its own dependency)."""
    from flag_cleanup import cross_file_ts, ts_workspace

    memo = repo.__dict__.setdefault("_reachable_packages", {})
    if path in memo:
        return memo[path]
    repo_dir = str(repo.root)
    top = Path(repo.checkout).resolve()
    packages: set[str] = set()
    unresolved = False
    seen: set[str] = {str(Path(path).resolve())}
    queue: list[tuple[str, int]] = [(path, 0)]
    while queue:
        current, depth = queue.pop()
        specifiers, computed = _module_specifiers(repo, current)
        unresolved = unresolved or computed
        in_reach = None
        for specifier in specifiers:
            suffix = Path(specifier.split("?", 1)[0]).suffix
            if specifier.startswith((".", "/")) and suffix and suffix not in _EXTENSIONS and suffix != ".js":
                continue  # a stylesheet, an image, JSON: no client comes from one
            target = None
            try:
                target = cross_file_ts.resolve_specifier(current, specifier, repo_dir, base_url=lambda _r, _s: True)
            except Exception:  # noqa: BLE001 - an unreadable config is an unknown reach, never an error
                target = None
            if target is None and not specifier.startswith((".", "/")):
                target = ts_workspace.entry(specifier, repo_dir)
                package = _package_name(specifier)
                if package is not None:
                    if in_reach is None:
                        in_reach = _dependencies_in_reach(top, current) | frozenset(_workspace_packages(top))
                    if target is not None or package in in_reach or _installed_package_dirs(repo, current, package):
                        packages.add(package)
                    elif target is None:
                        unresolved = True  # an alias nothing resolved (`@/lib/flags`), or an undeclared package
            if target is None:
                if specifier.startswith((".", "/")):
                    unresolved = True
                continue
            resolved = str(Path(target).resolve())
            if resolved in seen or "node_modules" in Path(resolved).parts:
                continue
            seen.add(resolved)
            if depth + 1 > _REACH_DEPTH or len(seen) > _REACH_FILES:
                unresolved = True
                continue
            queue.append((target, depth + 1))
    if unresolved:
        packages |= _dependencies_in_reach(top, path)
    for package in list(packages):
        for directory in _installed_package_dirs(repo, path, package):
            named = set(_declared_dependencies(_manifest(directory / "package.json"))) | _package_type_imports(repo, directory)
            for dependency in named:
                if _installed_package_dirs(repo, str(directory / "index.d.ts"), dependency):
                    packages.add(dependency)
    found = memo[path] = frozenset(packages)
    return found


_TYPE_IMPORT = re.compile(rb"""(?:\bfrom|\bimport|\brequire\(|\bimport\()\s*['"]([^'"./][^'"]*)['"]""")


def _package_type_imports(repo: _Repo, directory: Path) -> set[str]:
    """The packages an installed package's declaration files import (a type it
    re-exports or exposes from another package: ``readonly client: Client``
    with ``Client`` from its dependency), whether it declares them or not."""
    memo = _memo(repo, "package_type_imports")
    if directory in memo:
        return memo[directory]
    found: set[str] = set()
    for _file, data in _package_texts(repo, directory) or []:
        for match in _TYPE_IMPORT.finditer(data):
            package = _package_name(match.group(1).decode("utf-8", "replace"))
            if package is not None:
                found.add(package)
    memo[directory] = found
    return found


def _loaded_package_why(repo: _Repo, path: str, accessor: str, packages: frozenset[str]) -> str | None:
    """An installed package of ``packages`` (every one the file can reach:
    :func:`_reachable_packages`) that declares a member or function named
    ``accessor`` to return a Promise."""
    for package in sorted(packages):
        for file, node in _package_declarations(repo, path, package, accessor, _DECLARED_KINDS) or []:
            if _says_promise(repo, path, package, node):
                return (
                    f"the installed package {package}, which the file can load, declares {accessor} "
                    f"to return a Promise ({_shown_package_file(file)}:{node.start_point[0] + 1})"
                )
    return None


def _package_promise_why(repo: _Repo, path: str, call: Node, callee: Node, accessor: str) -> str | None:
    """Why an un-awaited read may be a Promise that only an installed package
    or a LaunchDarkly server SDK says so, or ``None``.

    - (a) a bare call of a name imported from an installed package that
      declares it async or Promise-returning;
    - (b) a receiver parameter typed with a type an installed package
      declares: :func:`_package_receiver_kind`, or, when the package's entry
      cannot be followed, every class or interface of that name in it. Only a
      ``sync`` answer ends the search; ``other`` (overloads, a union) is
      evidence when any member may return a Promise;
    - (c) a read (a), (b) did not settle: an installed package the file can
      reach (:func:`_reachable_packages`) declares a member or function of the
      accessor's name async or Promise-returning. Where this one value came
      from is not asked: three rounds of review found origins that tracking
      it missed, so any reachable declaration counts;
    - (d) a LaunchDarkly server read (``boolVariation``, ``variation``, …),
      bare or through a receiver, in a file that loads, or a package that
      depends on (directly or through a workspace package), a LaunchDarkly
      server SDK.

    None whenever the receiver is proven synchronous (:func:`_receiver_proven_sync`),
    which is asked only once there is evidence: most reads have none, and
    the proofs read the file's bindings per read."""
    why = _package_evidence(repo, path, call, callee, accessor)
    if why is not None and callee.type == "member_expression" and _receiver_proven_sync(repo, path, call, callee, accessor):
        return None
    return why


def _package_evidence(repo: _Repo, path: str, call: Node, callee: Node, accessor: str) -> str | None:
    """:func:`_package_promise_why` before the receiver's proofs."""
    tree = repo.tree(path)
    if tree is None:
        return None
    if callee.type == "identifier":
        imported = _import_of(tree, callee)
        package = _package_name(imported[0]) if imported is not None else None
        if package is not None:
            for file, node in _package_declarations(repo, path, package, imported[1], _DECLARED_KINDS) or []:
                if _says_promise(repo, path, package, node):
                    return (
                        f"{imported[1]} is declared in the installed package {package} to return a Promise "
                        f"({_shown_package_file(file)}:{node.start_point[0] + 1})"
                    )
        why = _loaded_package_why(repo, path, accessor, _reachable_packages(repo, path))
        if why is not None:
            return why
    elif callee.type == "member_expression":
        settled = False
        receiver = callee.child_by_field_name("object")
        type_name = _nullable_parameter_type(call, _text(receiver)) if receiver is not None and receiver.type == "identifier" else None
        imported_type = _type_import(tree, type_name) if type_name is not None else None
        package = _package_name(imported_type[0]) if imported_type is not None else None
        if package is not None:
            kind = _package_receiver_kind(repo, path, call, callee, accessor) if imported_type[1] else None
            types = [n for _f, n in _package_declarations(repo, path, package, type_name, _TYPE_DECLARATIONS) or []]
            members = [m for t in types for m in _Repo._members(t, accessor)]
            if kind is None:
                kind = _declared_member_kind(types, accessor)
            if kind == "promise" or any(_says_promise(repo, path, package, m) for m in members) or (
                kind == "other" and any(_may_say_promise(repo, path, package, m) for m in members)
            ):
                return f"the receiver's type {type_name}, declared in the installed package {package}, may make it return a Promise"
            settled = kind == "sync"
        if not settled:
            why = _loaded_package_why(repo, path, accessor, _reachable_packages(repo, path))
            if why is not None:
                return why
    else:
        return None
    if accessor in _LAUNCHDARKLY_SERVER_READS:
        return _launchdarkly_server_why(repo, path)
    return None


def _logical_operand(top: Node) -> bool:
    """Whether a returned read is an operand of ``&&``/``||``/``??`` on its way
    to the ``return`` (a ternary ARM hands it on whole; an operand does not:
    ``p || other()`` returns ``p`` itself only while ``p`` is truthy)."""
    node = top
    while True:
        parent = node.parent
        if parent is None:
            return False
        if parent.type in _TRANSPARENT:
            node = parent
        elif parent.type == "ternary_expression" and parent.child_by_field_name("condition") != node:
            node = parent
        elif parent.type == "binary_expression" and _text(parent.child_by_field_name("operator")) in {"&&", "||", "??"}:
            return True
        else:
            return False


def _builtin_read_hazard(repo: _Repo, path: str, call: Node, callee: Node, accessor: str) -> str | None:
    """Why a plain, un-awaited read of the SDK's own ``boolVariation`` (which
    the seed rules fold without a configured accessor) may not become a
    literal: the receiver's declared type says Promise, or
    :func:`_package_promise_why`. A read whose value only an awaiting
    consumer takes is exempt: one returned whole (a ternary arm counts, an
    ``&&``/``||``/``??`` operand does not) from an ``async`` function, or an
    element of a ``Promise.all``/``allSettled``/``race``/``any`` array."""
    top, _cast = _unwrap(call)
    function, _composite = _returned(top)
    if function is not None and _has_async_token(function) and not _logical_operand(top):
        return None
    holder = top.parent
    if holder is not None and holder.type == "array" and holder.parent is not None and holder.parent.type == "arguments":
        combinator = holder.parent.parent.child_by_field_name("function") if holder.parent.parent is not None else None
        if combinator is not None and _text(combinator) in ("Promise.all", "Promise.allSettled", "Promise.race", "Promise.any"):
            return None
    kind = repo.receiver_kind(path, call, callee, accessor)
    if kind == "promise" or (kind == "other" and repo.receiver_may_return_promise(path, call, callee, accessor)):
        return "the receiver's declared type makes it return a Promise, and only an awaited read may fold"
    why = _package_promise_why(repo, path, call, callee, accessor)
    return f"{why}, and only an awaited read may fold" if why is not None else None


def _builtin_hazard_possible(repo_dir: str, paths: list[str]) -> bool:
    """Whether a plain ``boolVariation`` read in ``paths`` could be judged
    unsafe at all: one is spelled, and its file names a LaunchDarkly package,
    a package it depends on (directly or through a workspace package) is one,
    or an installed package is in reach. Cheap, so a run with none of these
    reads no more of the repository than before."""
    top = _checkout_top(repo_dir)
    for path in dict.fromkeys(paths):
        if _EXTENSIONS.get(Path(path).suffix) is None:
            continue
        try:
            source = mock_stubs._read_exact(path)
        except (OSError, UnicodeDecodeError):
            continue
        if _OPTIONAL_BUILTINS[0] not in source:
            continue
        if any(text in source for text in _LAUNCHDARKLY_TEXT):
            return True
        if any(_launchdarkly_server_package(p) for p in _dependencies_in_reach(top, path)):
            return True
        directory = Path(path).resolve().parent
        while True:
            if (directory / "node_modules").is_dir():
                return True
            if directory == top or directory.parent == directory or top not in directory.parents:
                break
            directory = directory.parent
    return False


def _local_receiver_kind(repo: _Repo, path: str, call: Node, callee: Node, accessor: str) -> str | None:
    """The same, for a receiver parameter whose type ``T`` (``T | undefined``) is
    a class, interface or object type of its own file, or an interface or object
    type imported by name from a relative file (:meth:`_Repo.resolve_type`)."""
    if callee.type != "member_expression":
        return None
    receiver = callee.child_by_field_name("object")
    if receiver is None or receiver.type != "identifier":
        return None
    type_name = _nullable_parameter_type(call, _text(receiver))
    tree = repo.tree(path)
    if type_name is None or tree is None:
        return None
    if not any(child.type in ("import_statement", "export_statement") for child in tree.named_children):
        # A script's declarations are global: any `declare global` or other
        # script may merge another member into them.
        return None
    found: list[Node] = []
    for child in tree.named_children:
        node = child.child_by_field_name("declaration") if child.type == "export_statement" else child
        if node is not None and node.type == "ambient_declaration" and node.named_children:
            node = node.named_children[0]
        if node is None or _name_of(node) != type_name:
            continue
        if node.type in ("class_declaration", "abstract_class_declaration", "interface_declaration"):
            found.append(node)
        elif node.type == "type_alias_declaration":
            value = node.child_by_field_name("value")
            if value is None or value.type != "object_type":
                return None  # an alias of another type is not followed
            found.append(node)
    if not found:
        found = repo.resolve_type(path, type_name) or []
    return _declared_member_kind(found, accessor)


def _optional_read_proven_sync(repo: _Repo, path: str, call: Node, callee: Node, accessor: str) -> bool:
    """Whether an optional-chained read is PROVEN to return a boolean: a receiver
    parameter whose declared type gives ``accessor`` an explicit ``boolean``
    return, in a declaration of the repository (its own file, or a relative
    import)."""
    # Only the repository proves: an installed package's declarations can be
    # augmented (`/// <reference>`, a module augmentation, another package) or
    # picked by rules this does not model (`main`'s sibling `.d.ts`, `@types`),
    # and an audited SDK name is no proof of which SDK a `?.` receiver is.
    return _local_receiver_kind(repo, path, call, callee, accessor) == "sync"


def _is_optional(call: Node, callee: Node) -> bool:
    if ts_syntax.chain_is_optional(callee):
        return True
    return any(c.type == "?." for c in call.children)


_OBJECT_ADVICE = (
    ": an accessor or hook that returns an object, such as a tri-state `{ status }`, is not folded "
    "to a boolean because nothing says which of its states the removed flag means"
)


_HOOK_NAME = re.compile(r"\Ause[A-Z]")


def _sync_evidence(repo: _Repo, path: str, call: Node, callee: Node, accessor: str) -> bool:
    """Positive evidence that a property-keyed read returns a boolean: a
    React-hook-shaped callee (``useFlag``), a receiver whose declared type gives
    it an explicit ``boolean`` return, or a read returned from a function
    annotated ``boolean``."""
    name = callee.child_by_field_name("property") if callee.type == "member_expression" else callee
    if name is not None and _HOOK_NAME.match(_text(name)):
        return True
    if repo.receiver_kind(path, call, callee, accessor) == "sync" or _trusted(repo, path, callee, accessor)[0]:
        return True
    top, _cast = _unwrap(call)
    function, _composite = _returned(top)
    return function is not None and declared_return_kind(function) == "sync"


def _function_name(function: Node) -> Node | None:
    """The name node of ``function`` as a caller would spell it, else ``None``."""
    own = function.child_by_field_name("name")
    if own is not None and function.type in {"function_declaration", "generator_function_declaration", "method_definition"}:
        return own
    holder = function.parent
    if holder is not None and holder.type == "variable_declarator" and holder.child_by_field_name("value") == function:
        name = holder.child_by_field_name("name")
        return name if name is not None and name.type == "identifier" else None
    if holder is not None and holder.type == "pair" and holder.child_by_field_name("value") == function:
        key = holder.child_by_field_name("key")
        return key if key is not None and key.type == "property_identifier" else None
    return None


def _returned_function(top: Node) -> Node | None:
    """The function whose result the read is: returned directly, or bound to a
    local that the function returns (``const on = read; return on;``)."""
    function, _composite = _returned(top)
    if function is not None:
        return function
    parent = top.parent
    if parent is None or parent.type != "variable_declarator" or parent.child_by_field_name("value") != top:
        return None
    target = parent.child_by_field_name("name")
    if target is None or target.type != "identifier":
        return None
    function = _enclosing_function(parent)
    if function is None:
        return None
    for node in ts_syntax._walk(function):
        if node.type == "identifier" and _text(node) == _text(target) and node != target:
            returned, _c = _returned(node)
            if returned == function:
                return function
    return None


_RESOLVE_SUFFIXES = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts")


def _module_candidates(importer: str, specifier: str) -> list[Path]:
    base = (Path(importer).parent / specifier).resolve()
    stems = [base]
    if base.suffix in {".js", ".mjs", ".cjs", ".jsx"}:
        stems += [base.with_suffix(suffix) for suffix in _RESOLVE_SUFFIXES]
    options = [*stems, *(Path(f"{base}{suffix}") for suffix in _RESOLVE_SUFFIXES)]
    options += [base / f"index{suffix}" for suffix in _RESOLVE_SUFFIXES]
    return options


def _string_value(node: Node | None) -> str | None:
    if node is None or node.type != "string" or node.child_count != 3:
        return None
    return _text(node.children[1])


_FOREIGN_SUFFIXES = (".vue", ".svelte", ".astro", ".mdx")
_MAX_DEPTH = 4
_COMPARISON = frozenset({"===", "!==", "==", "!="})


def _boolean_only(top: Node) -> bool:
    """Whether the call's value is only tested or discarded: a statement, a
    condition (see :func:`_boolean_consumed`), a comparison with ``true`` or
    ``false``, or the left operand of ``&&`` in a JSX expression."""
    parent = top.parent
    if parent is None:
        return False
    if parent.type == "expression_statement":
        return True
    if _boolean_consumed(top):
        return True
    if parent.type == "binary_expression":
        operator = parent.child_by_field_name("operator")
        op = _text(operator) if operator is not None else ""
        other = parent.child_by_field_name("right") if parent.child_by_field_name("left") == top else parent.child_by_field_name("left")
        if op in _COMPARISON and other is not None and other.type in {"true", "false"}:
            return True
        if op == "&&" and parent.child_by_field_name("left") == top and parent.parent is not None and parent.parent.type == "jsx_expression":
            return True
    return False


def _bound_boolean_only(top: Node) -> bool:
    """``const on = call()`` where every other use of ``on`` in the scope is boolean-only."""
    parent = top.parent
    if parent is None or parent.type != "variable_declarator" or parent.child_by_field_name("value") != top:
        return False
    target = parent.child_by_field_name("name")
    scope = parent.parent.parent if parent.parent is not None else None
    if target is None or target.type != "identifier" or scope is None:
        return False
    for node in ts_syntax._walk(scope):
        if node.type == "identifier" and _text(node) == _text(target) and node != target and not _boolean_only(node):
            return False
    return True


def _module_source(node: Node) -> str | None:
    """The module specifier of the import or export statement ``node`` sits in."""
    current: Node | None = node
    while current is not None and current.type not in {"import_statement", "export_statement"}:
        current = current.parent
    if current is None:
        return None
    return _string_value(current.child_by_field_name("source"))


#: Parents under which an identifier is where a name is bound, not a use of it.
_BINDING_PARENTS = frozenset(
    {
        "variable_declarator", "required_parameter", "optional_parameter", "formal_parameters", "import_specifier",
        "import_clause", "namespace_import", "import_require_clause", "function_declaration",
        "generator_function_declaration", "function_expression", "class_declaration", "catch_clause",
        "pair_pattern", "object_pattern", "array_pattern", "rest_pattern", "assignment_pattern",
    }
)


def _is_binding(node: Node) -> bool:
    """Whether ``node`` is where a name is bound (a declarator, a parameter, an
    import), not a use of it."""
    parent = node.parent
    if parent is None or parent.type not in _BINDING_PARENTS:
        return False
    if parent.type == "variable_declarator":
        return parent.child_by_field_name("name") == node
    if parent.type in {"function_declaration", "generator_function_declaration", "function_expression", "class_declaration"}:
        return parent.child_by_field_name("name") == node
    if parent.type == "pair_pattern":
        return parent.child_by_field_name("value") == node
    if parent.type == "assignment_pattern":
        return parent.child_by_field_name("left") == node
    if parent.type in {"required_parameter", "optional_parameter"}:
        return parent.child_by_field_name("pattern") == node
    return True


def _unwrap_once(node: Node) -> Node | None:
    values = [c for c in node.named_children if c.type != "comment"]
    if not values:
        return None
    return values[-1] if node.type == "type_assertion" else values[0]


#: Wrappers that hand their operand on unchanged.
_SEE_THROUGH = frozenset(
    {"parenthesized_expression", "as_expression", "satisfies_expression", "non_null_expression", "type_assertion"}
)


def _in_type(node: Node) -> bool:
    from flag_cleanup import cross_file_ts

    return cross_file_ts._in_type(node)


def _imported_as(tree: Node, local: str) -> tuple[str, str] | None:
    """``(module specifier, imported name)`` when ``local`` is bound by a named import."""
    for node in ts_syntax._walk(tree):
        if node.type != "import_specifier":
            continue
        imported, alias = node.child_by_field_name("name"), node.child_by_field_name("alias")
        bound = alias or imported
        if bound is not None and imported is not None and _text(bound) == local:
            source = _module_source(node)
            return (source, _text(imported)) if source is not None else None
    return None


def _declared_boolean(repo: _Repo, path: str, call: Node, callee: Node, accessor: str) -> bool:
    """Whether THIS call reaches a declaration annotated ``boolean``. A method call
    needs its receiver to resolve to one (``receiver_kind == "sync"``). A bare call
    needs the callee identifier to resolve to one: a function of that name declared
    in the same file, or a named import through a relative specifier that resolves
    to a file declaring it. A package import, or a name declared elsewhere in the
    repository and not imported, never qualifies."""
    if callee.type == "member_expression":
        return repo.receiver_kind(path, call, callee, accessor) == "sync"
    if callee.type != "identifier":
        return False
    here = str(Path(path).resolve())
    if repo.function_kinds_in.get((here, accessor)) == {"sync"}:
        return True
    tree = repo.trees.get(here)
    imported = _imported_as(tree, accessor) if tree is not None else None
    if imported is None or not imported[0].startswith("."):
        return False
    for candidate in _module_candidates(path, imported[0]):
        if str(candidate) in repo.trees:
            return repo.function_kinds_in.get((str(candidate), imported[1])) == {"sync"}
    return False


def _exact_sync(repo: _Repo, path: str, callee: Node) -> bool:
    """Whether the read is synchronous by proof: its callee is reached
    exactly (:func:`_direct_reach`), every declaration it reaches is proven
    to return no Promise, and no binding or write that could replace it may
    be async (:func:`_async_why` finds nothing). The call then returns what
    those declarations return."""
    exact, why = _direct_reach(repo, path, callee)
    if not exact or why is not None:
        return False
    prop = callee.child_by_field_name("property") if callee.type == "member_expression" else callee
    return prop is not None and _async_why(repo, path, callee, _text(prop)) is None


def _classic_script(repo: _Repo, path: str, function: Node) -> str | None:
    """A reason when ``function`` is a top-level function of a file with no
    import or export that survives compilation (:func:`_module_syntax_survives`),
    no ``require`` or ``module.exports``, or one an HTML ``<script src>`` loads
    under the same stem (:func:`_stem`): a classic script, whose top-level
    functions are properties of the global object, reachable by a computed key."""
    tree = repo.trees.get(str(Path(path).resolve()))
    if tree is None or function.parent is None or function.parent.type not in {"program", "lexical_declaration", "variable_declarator"}:
        return None
    if function.parent.type != "program" and (function.parent.parent is None or function.parent.parent.parent is None or function.parent.parent.parent.type != "program"):
        return None
    if _stem(Path(path).name) in {_stem(n) for n in _html_script_names(repo)}:
        return "its file is loaded by an HTML `<script src>`, which makes its top-level functions globals"
    if _module_syntax_survives(tree):
        return None  # type-only syntax is erased, and may leave a classic script
    text = tree.text.decode("utf-8", "replace")  # root-text-ok: a regex search
    if not re.search(r"\btypeof\s+(?:module|exports|define|require)\b", text) and any(
        _commonjs_statement(child) for child in tree.children
    ):
        return None
    return "it is a top-level function of a classic script (or a UMD one), which is a global reachable by a computed key"


def _commonjs_statement(statement: Node) -> bool:
    """Whether a top-level statement makes its file a CommonJS module whatever
    runs it: an unconditional ``module.exports``/``exports.x`` assignment, or a
    ``require(...)`` call. One under a ``typeof module`` test (UMD) does not
    count, and neither does the file as a whole when it has such a test."""
    for node in ts_syntax._walk(statement):
        if node.type in _FUNCTION_NODES or node.type in {"if_statement", "ternary_expression"}:
            return False
        if node.type == "assignment_expression":
            left = node.child_by_field_name("left")
            if left is not None and re.match(r"(?:module\.exports|exports)\b", _text(left)):
                return True
        if node.type == "call_expression":
            callee = node.child_by_field_name("function")
            if callee is not None and callee.type == "identifier" and _text(callee) == "require":
                return True
    return False


def _html_script_names(repo: _Repo) -> frozenset[str]:
    """The file names every HTML file of the checkout loads with ``<script src>``."""
    cached = getattr(repo, "_html_script_names", None)
    if cached is not None:
        return cached
    names: set[str] = set()
    root = getattr(repo, "checkout", None) or getattr(repo, "root", None)
    if root is not None and Path(root).is_dir():
        for current, directories, files in os.walk(root):
            directories[:] = [d for d in directories if d not in {"node_modules", ".git"}]
            for file in files:
                if not file.endswith((".html", ".htm")):
                    continue
                try:
                    text = (Path(current) / file).read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                for src in re.findall(r"""<script\b[^>]*\bsrc\s*=\s*["']?([^"'\s>]+)""", text, re.IGNORECASE):
                    names.add(src.split("?", 1)[0].split("#", 1)[0].rstrip("/").rsplit("/", 1)[-1])
    facts = frozenset(names)
    repo._html_script_names = facts  # type: ignore[attr-defined]
    return facts


def _plain_function(function: Node) -> str | None:
    """A reason when ``function`` is not a plain named function: a declaration, or
    a ``const`` (or never-reassigned ``let``/``var``) bound function or arrow.
    Methods, object property functions and class fields can be reached by a
    computed key or by dispatch."""
    if function.type in {"function_declaration", "generator_function_declaration"}:
        return None
    holder = function.parent
    if function.type in {"arrow_function", "function_expression", "function"} and holder is not None and holder.type == "variable_declarator":
        declaration = holder.parent
        name = holder.child_by_field_name("name")
        if name is not None and name.type == "identifier" and declaration is not None:
            if declaration.type == "lexical_declaration" and _text(declaration.children[0]) == "const":
                return None
            return None if not _reassigned(function, _text(name)) else "it is returned from a function bound to a variable that is reassigned"
    if function.type in {"method_definition"} or (holder is not None and holder.type in {"pair", "public_field_definition"}):
        return "a method can be reached by a computed key or dispatch that cannot be followed"
    return "it is returned from a function with no name a caller can be found by (anonymous, a default export or a class field)"


def _reassigned(function: Node, name: str) -> bool:
    root = function
    while root.parent is not None:
        root = root.parent
    return any(
        node.type in {"assignment_expression", "augmented_assignment_expression"}
        and node.child_by_field_name("left") is not None
        and _text(node.child_by_field_name("left")) == name
        for node in ts_syntax._walk(root)
    )


def _promise_evidence(repo: _Repo, path: str, call: Node, callee: Node, accessor: str) -> str | None:
    """Why the read may be a Promise, or ``None``: the receiver's declared type
    says so, or a declaration of the accessor in the repository is, or could be, async."""
    kind = repo.receiver_kind(path, call, callee, accessor)
    if kind == "promise":
        return "the receiver's declared type makes it return a Promise"
    if kind == "sync":
        return None
    if kind == "other" and repo.receiver_may_return_promise(path, call, callee, accessor):
        return "the receiver's declared type may return a Promise (a union, an overload or an alias)"
    return _async_why(repo, path, callee, accessor) or _package_promise_why(repo, path, call, callee, accessor)


def _relay_unproven(repo: _Repo, accessor: str) -> tuple[str, int] | None:
    """Where a relay of ``accessor`` (:attr:`_Repo.relays`) may return a
    Promise, or None: one of its inner reads has Promise evidence of its own
    (:func:`_promise_evidence`), judged with every relay taken as
    synchronous (a read of the same name it is evaluating counts nothing)."""
    relays = repo.relays.get(accessor) or []
    if not relays:
        return None
    busy = repo.__dict__.setdefault("_relays_busy", set())
    if accessor in busy:
        return None
    busy.add(accessor)
    try:
        for at, rpath, calls in relays:
            for call in calls:
                callee = call.child_by_field_name("function")
                if callee is not None and _promise_evidence(repo, rpath, call, callee, accessor) is not None:
                    return at
    finally:
        busy.discard(accessor)
    return None


def _trusted(repo: _Repo, path: str, callee: Node, accessor: str) -> tuple[bool, str]:
    """``(trusted, why not)``: whether the read resolves to an accessor the
    customer declares trusted (:mod:`flag_cleanup.ts_trusted_reads`)."""
    from flag_cleanup import ts_trusted_reads

    entries = ts_trusted_reads.declared()
    if not entries:
        return False, ""
    resolver = repo.__dict__.get("_trusted_reads")
    if resolver is None:
        files = repo.scope_files()
        resolver = repo.__dict__["_trusted_reads"] = ts_trusted_reads.Resolver(files.repo_dir, files, entries)
    kept = repo.__dict__.setdefault("_trusted_answers", {})
    key = (str(Path(path).resolve()), callee.start_byte, callee.end_byte)
    if key not in kept:
        kept[key] = resolver.trusted(path, callee, accessor)
    return kept[key]


def _async_why(repo: _Repo, path: str, callee: Node, accessor: str) -> str | None:
    """:func:`_unproven_sync`, unless the customer declares the accessor the
    read resolves to trusted: whether a declaration of the name may be async,
    and whether the export may be replaced, is what they vouch for."""
    trusted, note = _trusted(repo, path, callee, accessor)
    if trusted:
        return None
    why = _unproven_sync(repo, path, callee, accessor)
    return f"{why}; {note}" if why is not None and note else why


def _unproven_sync(repo: _Repo, path: str, callee: Node, accessor: str) -> str | None:
    """Why a declaration the read's callee can call is, or could be, async, or ``None``.

    Which declarations count: a bare call of a name its file declares reaches
    only a binding of the name, unless a ``with`` makes any object's member
    one; a read through a receiver reaches a property, which no unescaped
    local binding can be (:func:`_unescaped_local`); anything else (an
    imported or global name) reaches whatever the module or the global object
    holds.

    A callee reached directly and EXACTLY (:func:`_direct_reach`: the
    declaration it calls is proven, and no other binding in scope can be it)
    is not any unescaped local binding of another function either, so those
    are left out of each set. A bare call of the reader's own declaration
    also leaves out every pair, member and field (none is a binding), and
    every write to ``this`` in the constructor of a class that extends
    nothing (:func:`_fresh_this_write`): that writes the instance ``new``
    made, never a binding or a module. Nothing else is left out: whatever
    runs the code (a CommonJS emit, a bundler, a mock), another module's
    export, a pair, a member or a write can still become what an import or a
    namespace member reads (a copy onto the module's exports object), so
    they all keep counting."""
    exact, direct_why = _direct_reach(repo, path, callee)
    bare = callee.type == "identifier" and not repo.has_with(path) and repo.locally_declared(path, callee)
    if exact and callee.type == "member_expression":
        modules = _reached_modules(repo, path, callee)
        if modules:
            # A namespace or `require` member read (`labs.isSet(…)`): its exact
            # reach's declarations, the writes that name the member, and what
            # provably replaces it (:func:`_exact_member_hazard`).
            replaced = _exact_member_hazard(repo, modules, accessor)
            if replaced is not None:
                return f"{accessor} may be replaced on the module the read reaches by {replaced[2]} ({replaced[0]}:{replaced[1]})"
            at = repo.shared_write_async.get(accessor)
            if at is None:
                return None
            return f"a write of {accessor} in the repository may give it an async function ({at[0]}:{at[1]})"
    if exact:
        modules = _reached_modules(repo, path, callee)
        replaced = _copied_onto(repo, modules, accessor) if modules and not bare else None
        if replaced and _declaring_named_import(repo, path, callee):
            # A call of a plain named import of the declaring module (`isSet(…)`,
            # an ES binding the importer cannot reassign) is as exact as a
            # namespace member read: what that judgement accepts
            # (:func:`_exact_member_hazard`) is accepted here too, and every
            # other check below stays.
            replaced = _exact_member_hazard(repo, modules, accessor)
        if replaced is not None:
            # `flags[k] = async …`, `Object.assign(module.exports, impl)`:
            # a write that names no member may replace the export.
            return f"{accessor} may be replaced on the module the read reaches by {replaced[2]} ({replaced[0]}:{replaced[1]})"
        if bare:
            found = [a for a in (repo.binding_nonlocal_async.get(accessor), repo.shared_write_async.get(accessor)) if a]
            at = min(found) if found else None
        else:
            at = repo.member_async.get(accessor) or _relay_unproven(repo, accessor)
        if at is None:
            return None
        return f"a declaration of {accessor} in the repository is, or could be, async ({at[0]}:{at[1]}){_unblock_sync(repo, path, callee, accessor, at)}"
    if bare:
        at = repo.binding_async.get(accessor)
    elif callee.type == "member_expression":
        at = repo.member_async.get(accessor) or _relay_unproven(repo, accessor)
    else:
        at = repo.async_at.get(accessor) or _relay_unproven(repo, accessor)
    if at is not None:
        return f"a declaration of {accessor} in the repository is, or could be, async ({at[0]}:{at[1]}){_unblock_sync(repo, path, callee, accessor, at)}"
    return direct_why


# --- sync evidence and module-private wrappers --------------------------------------------------
#
# A read returned from a wrapper function folds to a bare literal only when
# the READ is known to be synchronous (an audited SDK accessor, or a declared
# non-Promise type), or when the wrapper is module-private and every caller,
# all of them in its own file, only tests the result. Anything else is left,
# with the advice that unblocks it.


@dataclass(frozen=True)
class _Audit:
    """A published flag SDK whose reads are synchronous, as its own type
    declarations state them. ``calls`` are exports that read a flag when
    called (``useFlag("k")``); ``instances`` are exports that are a client
    (``"default"`` for the default export); ``factories`` are exports that
    return one (``useLDClient()``); ``members`` are the client's reading
    methods. ``minimum`` and ``majors`` bound the releases audited: a
    project's declared or installed version must fall inside them."""

    package: str
    minimum: tuple[int, int, int]
    majors: frozenset[int]
    calls: frozenset[str] = frozenset()
    instances: frozenset[str] = frozenset()
    factories: frozenset[str] = frozenset()
    members: frozenset[str] = frozenset()


#: Synchronous flag accessors of published SDKs. Every entry was read off the
#: package's published ``.d.ts`` (tarballs fetched with ``npm pack``, never
#: run) at the first and last release of each listed major, in 2026-11; each
#: comment gives the declared return types. A Promise-returning lookalike is
#: never listed: LaunchDarkly's server SDK (``@launchdarkly/node-server-sdk``,
#: ``variation``/``boolVariation`` return ``Promise<…>``), ConfigCat's
#: ``getValueAsync`` (``Promise<SettingTypeOf<T>>``), OpenFeature's server
#: client. ``@unleash/react`` is not a published package.
SYNC_AUDITS: tuple[_Audit, ...] = (
    # useFeatureIsOn(id): boolean; useFeatureValue(id, fallback: T): WidenPrimitives<T>
    # (0.17.0 … 2.0.0; 0.10.0 had neither). useGrowthBook(): GrowthBook (| undefined
    # before 1.0), whose isOn/isOff(key): boolean and getFeatureValue(key, d):
    # WidenPrimitives<V> (@growthbook/growthbook 0.17.0 … 2.0.0).
    _Audit(
        "@growthbook/growthbook-react", (0, 17, 0), frozenset({0, 1, 2}),
        calls=frozenset({"useFeatureIsOn", "useFeatureValue"}),
        factories=frozenset({"useGrowthBook"}), members=frozenset({"isOn", "isOff", "getFeatureValue"}),
    ),
    # useFeatureFlagEnabled(flag): boolean | undefined (a `(flag, defaultValue): boolean`
    # overload since 1.4xx); useFeatureFlagVariantKey(flag): string | boolean |
    # undefined; useFeatureFlagPayload(flag): JsonType (1.50.0 … 1.447.15; 1.0.0
    # shipped no types).
    _Audit(
        "posthog-js/react", (1, 50, 0), frozenset({1}),
        calls=frozenset({"useFeatureFlagEnabled", "useFeatureFlagVariantKey", "useFeatureFlagPayload"}),
    ),
    # The `posthog` instance (default and named export): isFeatureEnabled(key, o?):
    # boolean (| undefined since 1.100); getFeatureFlag(key, o?): boolean | string |
    # undefined; getFeatureFlagPayload(key): JsonType (1.50.0 … 1.447.15).
    _Audit(
        "posthog-js", (1, 50, 0), frozenset({1}),
        instances=frozenset({"default", "posthog"}),
        members=frozenset({"isFeatureEnabled", "getFeatureFlag", "getFeatureFlagPayload"}),
    ),
    # useFlag(name): boolean; useVariant(name): any (1.x-3.0) / Partial<IVariant>
    # (3.6 … 6.0.1).
    _Audit(
        "@unleash/proxy-client-react", (1, 0, 0), frozenset({1, 2, 3, 4, 5, 6}),
        calls=frozenset({"useFlag", "useVariant"}),
    ),
    # useFlags<T extends LDFlagSet>(): T (2.29.4 … 3.9.4); useLDClient(): LDClient |
    # undefined, whose variation(key, d?): LDFlagValue and variationDetail(key, d?):
    # LDEvaluationDetail (launchdarkly-js-sdk-common 3.0.0 … 5.8.3, which the
    # client SDK re-exports). The types do not settle `variation`: LDFlagValue is
    # declared `any`. The entry rests on the 5.8.3 SOURCE (src/index.js):
    # variation returns `variationDetailInternal(...).value`, read synchronously
    # from the flag store or the default, never a Promise.
    _Audit(
        "launchdarkly-react-client-sdk", (2, 29, 4), frozenset({2, 3}),
        calls=frozenset({"useFlags"}),
        factories=frozenset({"useLDClient"}), members=frozenset({"variation", "variationDetail"}),
    ),
    # initialize(envKey, context, options?): LDClient (2.10.3 … 3.9.6), whose
    # variation/variationDetail are as above (the source, not the `any` types).
    _Audit(
        "launchdarkly-js-client-sdk", (2, 10, 3), frozenset({2, 3}),
        factories=frozenset({"initialize"}), members=frozenset({"variation", "variationDetail"}),
    ),
    # The default `flagsmith` instance: hasFeature(key, o?): boolean; getValue(key, o?):
    # string | number | boolean (1.7.4-3.0.0) / IFlagsmithValue<T> (3.24.0 … 10.0.0).
    _Audit(
        "flagsmith", (1, 7, 4), frozenset(range(1, 11)),
        instances=frozenset({"default"}), members=frozenset({"hasFeature", "getValue"}),
    ),
    # useFeatureFlag<T>(key, defaultValue: T): T; useFeatureflipClient():
    # FeatureflipClient, whose boolVariation(key, d): boolean, stringVariation: string,
    # numberVariation: number (@featureflip/react and @featureflip/browser 2.19.1,
    # this repository's own SDKs).
    _Audit(
        "@featureflip/react", (2, 19, 1), frozenset({2}),
        calls=frozenset({"useFeatureFlag"}),
        factories=frozenset({"useFeatureflipClient"}),
        members=frozenset({"boolVariation", "stringVariation", "numberVariation"}),
    ),
)
_AUDITS = {audit.package: audit for audit in SYNC_AUDITS}


def _import_of(tree: Node, name: Node) -> tuple[str, str] | None:
    """``(package, imported name)`` when the identifier ``name`` is bound exactly
    once in the file, by a value import (``"default"`` for a default import)."""
    from flag_cleanup import inert_calls, ts_scope

    binders = ts_scope.bindings(tree, _text(name))
    if len(binders) != 1:
        return None
    return inert_calls._imported(binders[0])


def _const_value(tree: Node, name: Node) -> Node | None:
    """The initializer of the one ``const`` binding of the identifier ``name``."""
    from flag_cleanup import ts_scope

    binders = ts_scope.bindings(tree, _text(name))
    if len(binders) != 1:
        return None
    holder = binders[0].parent
    if holder is None or holder.type != "variable_declarator" or holder.child_by_field_name("name") != binders[0]:
        return None
    declaration = holder.parent
    if declaration is None or declaration.type != "lexical_declaration" or _text(declaration.children[0]) != "const":
        return None
    value = holder.child_by_field_name("value")
    while value is not None and value.type in _SEE_THROUGH:
        value = _unwrap_once(value)
    return value


def _factory_package(tree: Node, call: Node | None) -> tuple[_Audit, str] | None:
    """``(audit, export)`` when ``call`` calls one of an audit's ``factories``:
    ``useLDClient()``, or ``LD.initialize(…)`` off a namespace import."""
    if call is None or call.type != "call_expression":
        return None
    callee = call.child_by_field_name("function")
    if callee is not None and callee.type == "identifier":
        imported = _import_of(tree, callee)
        if imported is not None and imported[0] in _AUDITS and imported[1] in _AUDITS[imported[0]].factories:
            return _AUDITS[imported[0]], imported[1]
    if callee is not None and callee.type == "member_expression":
        owner, prop = callee.child_by_field_name("object"), callee.child_by_field_name("property")
        if owner is not None and owner.type == "identifier" and prop is not None:
            imported = _import_of(tree, owner)
            if imported is not None and imported[1] == "*" and imported[0] in _AUDITS and _text(prop) in _AUDITS[imported[0]].factories:
                return _AUDITS[imported[0]], _text(prop)
    return None


def _audited_package(tree: Node, call: Node, callee: Node) -> _Audit | None:
    """The audit that makes this read synchronous, if any: an imported
    ``calls`` export called by its local name, or an audited client's
    ``members`` called on an imported instance, on a factory's result, or on
    a ``const`` bound to that result."""
    if callee.type == "identifier":
        imported = _import_of(tree, callee)
        if imported is not None and imported[0] in _AUDITS and imported[1] in _AUDITS[imported[0]].calls:
            return _AUDITS[imported[0]]
        return None
    if callee.type != "member_expression":
        return None
    prop = callee.child_by_field_name("property")
    receiver = callee.child_by_field_name("object")
    while receiver is not None and receiver.type in _SEE_THROUGH:
        receiver = _unwrap_once(receiver)
    if prop is None or receiver is None:
        return None
    member = _text(prop)
    if receiver.type == "identifier":
        imported = _import_of(tree, receiver)
        if imported is not None:
            audit = _AUDITS.get(imported[0])
            return audit if audit is not None and imported[1] in audit.instances and member in audit.members else None
        receiver = _const_value(tree, receiver)
    made = _factory_package(tree, receiver)
    return made[0] if made is not None and member in made[0].members else None


_SPEC_VERSION = re.compile(r"\A[\^~]?v?(\d+)(?:\.(\d+|x|\*))?(?:\.(\d+|x|\*))?(?:[-+][\w.+-]*)?\Z")


def _spec_floor(spec: str) -> tuple[int, int, int] | None:
    """The lowest release a dependency spec allows, when it is a plain version,
    a ``^``/``~`` range or an ``x`` range (each of which stays within its
    major); None for anything else (``*``, ``>=``, a tag, a path or URL)."""
    match = _SPEC_VERSION.match(spec.strip())
    if match is None:
        return None
    parts = [int(p) if p is not None and p.isdigit() else 0 for p in match.groups()]
    return parts[0], parts[1], parts[2]


#: ``package.json`` fields that can put another module under a package's name.
_REPLACING_FIELDS = ("overrides", "resolutions", "browser")


def _names_package(value: object, package: str) -> bool:
    """Whether a manifest field's keys, at any depth, name ``package`` (an npm
    override nests by parent; a yarn resolution may be ``**/pkg`` or
    ``pkg@1``; a pnpm one ``parent>pkg``). Over-matching only withholds."""
    if isinstance(value, dict):
        return any(package in str(key) or _names_package(v, package) for key, v in value.items())
    if isinstance(value, list):
        return any(_names_package(v, package) for v in value)
    return False


def _version_audited(repo: _Repo, audit: _Audit) -> bool:
    """Whether the checkout resolves ``audit``'s package to a release the audit
    covers, as far as its ``package.json`` files can tell. Read once per run.

    Withheld when any manifest can put another module under the package's
    name: a package NAMED like it (a workspace package, or the root with an
    ``exports`` self-reference), an ``overrides``, ``resolutions`` or
    ``pnpm.overrides`` entry naming it, or a ``browser`` field mapping it; and
    when a manifest does not parse. Otherwise every installed copy, or else
    every declared spec, must fall inside the audited releases; a spec that
    does not bound one (``*``, ``>=2``, a tag, a path, an ``npm:`` alias) is
    not trusted. A package neither installed nor declared is trusted only when
    the checkout has no ``package.json`` at all (a fixture): otherwise a bare
    import may resolve to a hoisted dependency, a workspace package or a
    parent's root."""
    cache: dict[str, bool] = repo.__dict__.setdefault("_audited_versions", {})
    if audit.package in cache:
        return cache[audit.package]
    package = audit.package.split("/react")[0] if audit.package == "posthog-js/react" else audit.package
    installed: list[tuple[int, int, int] | None] = []
    declared: list[tuple[int, int, int] | None] = []
    manifests = 0
    replaced = False
    root = getattr(repo, "root", None)
    if root is not None and Path(root).is_dir():
        for current, directories, files in os.walk(root):
            directories[:] = [d for d in directories if d not in {"node_modules", ".git"}]
            if "pnpm-workspace.yaml" in files:
                try:
                    replaced |= package in (Path(current) / "pnpm-workspace.yaml").read_text(encoding="utf-8")
                except (OSError, UnicodeDecodeError):
                    replaced = True
            if "package.json" not in files:
                continue
            manifests += 1
            try:
                manifest = json.loads((Path(current) / "package.json").read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, ValueError):
                manifest = None
            if not isinstance(manifest, dict):
                replaced = True
                continue
            if manifest.get("name") == package:
                replaced = True
            pnpm = manifest.get("pnpm")
            if any(_names_package(manifest.get(field), package) for field in _REPLACING_FIELDS) or (
                isinstance(pnpm, dict) and _names_package(pnpm.get("overrides"), package)
            ):
                replaced = True
            for field in ("dependencies", "devDependencies", "peerDependencies", "optionalDependencies"):
                deps = manifest.get(field)
                if isinstance(deps, dict) and package in deps:
                    spec = deps[package]
                    declared.append(_spec_floor(spec) if isinstance(spec, str) else None)
            copy = Path(current) / "node_modules" / package / "package.json"
            if copy.is_file():
                try:
                    version = json.loads(copy.read_text(encoding="utf-8")).get("version")
                except (OSError, UnicodeDecodeError, ValueError, AttributeError):
                    version = None
                installed.append(_spec_floor(version) if isinstance(version, str) else None)
    versions = installed or declared
    if replaced or (not versions and manifests):
        answer = False
    else:
        answer = all(v is not None and v >= audit.minimum and v[0] in audit.majors for v in versions)
    cache[audit.package] = answer
    return answer


def _fits(pattern: str, specifier: str) -> bool:
    """Whether a ``paths`` key matches ``specifier`` as the compiler matches one."""
    if "*" not in pattern:
        return pattern == specifier
    prefix, _star, suffix = pattern.partition("*")
    return specifier.startswith(prefix) and specifier.endswith(suffix) and len(specifier) >= len(prefix) + len(suffix)


def _compiler_redirects(repo: _Repo, path: str, package: str, classic: bool = True) -> bool:
    """Whether the compiler may read ``package`` as a file of the checkout: a
    ``paths`` key in any JSON config of the checkout that fits it (every
    ``.json`` file holding ``compilerOptions`` is read, so a config another
    extends counts wherever it lives; one that does not parse counts when it
    spells the package), a file or directory of that name under any
    ``baseUrl``, or, when ``classic``, one beside the reader or above it
    (classic resolution, which only the compiler does). A config inside an
    installed package only maps names into that package."""
    from flag_cleanup import cross_file_ts

    configs = repo.__dict__.get("_compiler_configs")
    if configs is None:
        configs = []
        root = getattr(repo, "root", None)
        if root is not None and Path(root).is_dir():
            for current, directories, files in os.walk(root):
                directories[:] = [d for d in directories if d not in {"node_modules", ".git"}]
                for file in files:
                    if not file.endswith(".json"):
                        continue
                    try:
                        text = (Path(current) / file).read_text(encoding="utf-8")
                    except (OSError, UnicodeDecodeError):
                        continue
                    if "compilerOptions" not in text:
                        continue
                    try:
                        data = json.loads(cross_file_ts._strip_jsonc(text))
                    except ValueError:
                        data = None
                    configs.append((Path(current), text, data))
        repo._compiler_configs = configs  # type: ignore[attr-defined]
    for directory, text, data in configs:
        options = data.get("compilerOptions") if isinstance(data, dict) else None
        if not isinstance(options, dict):
            if package in text:
                return True
            continue
        paths = options.get("paths")
        if isinstance(paths, dict) and any(_fits(key, package) for key in paths):
            return True
        if paths is not None and not isinstance(paths, dict) and package in text:
            return True
        base_url = options.get("baseUrl")
        if isinstance(base_url, str) and _names_a_file(directory / base_url / package):
            return True
    if not classic:
        return False
    reader = Path(path).resolve().parent
    root = Path(getattr(repo, "root", reader)).resolve()
    while True:
        if _names_a_file(reader / package):
            return True
        if reader == root or reader.parent == reader:
            return False
        reader = reader.parent


def _names_a_file(base: Path) -> bool:
    try:
        return base.exists() or any(Path(f"{base}{suffix}").exists() for suffix in (*_RESOLVE_SUFFIXES, ".d.ts"))
    except OSError:
        return True


def _package_redirected(repo: _Repo, path: str, package: str, classic: bool = True) -> bool:
    """Whether a compiler config (:func:`_compiler_redirects`), a bundler, Jest
    or Babel alias in a config file, or a module directory a config adds
    (:func:`_extra_search_paths`) may send the package's name to another module.

    Configs are read from every JavaScript or TypeScript file named like a
    config, ``.babelrc*``, every JSON file named like a Jest config, and the
    ``"jest"`` object of every ``package.json``. A config's own location says
    nothing reliable about the files it governs (``rootDir: '..'``), so an
    added module directory counts wherever it is: it withholds the audit when
    any directory of the checkout whose path ends in it holds a file or
    directory named after the package. ``classic`` as for
    :func:`_compiler_redirects`."""
    from flag_cleanup.ts_constant_params import _alias_keys, _redirects

    if _compiler_redirects(repo, path, package, classic):
        return True
    facts = repo.__dict__.get("_alias_facts")
    if facts is None:
        patterns: list[tuple[str | None, bool]] = []
        entries: list[str | None] = []
        directories_seen: list[Path] = []
        root = getattr(repo, "root", None)
        if root is not None and Path(root).is_dir():
            for current, directories, files in os.walk(root):
                directories[:] = [d for d in directories if d not in {"node_modules", ".git"}]
                directories_seen.append(Path(current))
                for file in files:
                    if file == "package.json" or (file.endswith(".json") and "jest" in file):
                        _json_config(Path(current) / file, file == "package.json", patterns, entries)
                        continue
                    if "config" not in file and not file.startswith(".babelrc"):
                        continue
                    if Path(file).suffix not in _EXTENSIONS and not file.startswith(".babelrc"):
                        continue
                    try:
                        data = (Path(current) / file).read_bytes()
                    except OSError:
                        patterns.append((None, True))
                        continue
                    if file.startswith(".babelrc") and not file.endswith((".js", ".cjs", ".mjs")):
                        data = b"(" + data + b")"
                    grammar = _EXTENSIONS.get(Path(file).suffix, "js")
                    tree = ts_syntax._parse(data.decode("utf-8", "replace"), grammar)
                    patterns.extend(_alias_keys(tree, data))
                    entries.extend(_extra_search_paths(tree))
        facts = (patterns, entries, directories_seen)
        repo._alias_facts = facts  # type: ignore[attr-defined]
    patterns, entries, directories_seen = facts
    if _redirects(patterns, package):
        return True
    for entry in entries:
        if entry is None:
            return True  # computed: may be any directory
        parts = tuple(p for p in entry.replace("<rootDir>", "").split("/") if p not in {"", ".", ".."})
        for directory in directories_seen:
            if (not parts or directory.parts[-len(parts):] == parts) and _names_a_file(directory / package):
                return True
    return False


def _json_config(file: Path, manifest: bool, patterns: list[tuple[str | None, bool]], entries: list[str | None]) -> None:
    """Read a JSON Jest config (``jest.config.json``, or a ``package.json``'s
    ``"jest"`` object) into ``patterns`` (``moduleNameMapper`` keys, as regular
    expressions) and ``entries`` (``moduleDirectories``/``modulePaths``). One
    that does not parse counts as redirecting everything; a manifest that does
    not parse is already withheld (:func:`_version_audited`)."""
    from flag_cleanup import cross_file_ts

    try:
        data = json.loads(cross_file_ts._strip_jsonc(file.read_text(encoding="utf-8")))
    except (OSError, UnicodeDecodeError, ValueError):
        if not manifest:
            patterns.append((None, True))
        return
    config = data.get("jest") if manifest and isinstance(data, dict) else data
    if not isinstance(config, dict):
        if config is not None:
            patterns.append((None, True))
        return
    mapper = config.get("moduleNameMapper")
    if isinstance(mapper, dict):
        patterns.extend((str(key), True) for key in mapper)
    elif mapper is not None:
        patterns.append((None, True))
    for key in ("moduleDirectories", "modulePaths"):
        value = config.get(key)
        if value is None:
            continue
        if not isinstance(value, list):
            entries.append(None)
            continue
        entries.extend(v if isinstance(v, str) else None for v in value if v != "node_modules")


def _extra_search_paths(tree: Node) -> list[str | None]:
    """The directories besides ``node_modules`` a config adds to where bare
    names are looked up: Jest's ``moduleDirectories``/``modulePaths``, or
    webpack's ``resolve.modules``. Each is a plain string, or None for one
    that is not (a computed ``path.resolve(...)``), which may be any directory."""
    found: list[str | None] = []
    for node in ts_syntax._walk(tree):
        if node.type != "pair":
            continue
        key = node.child_by_field_name("key")
        name = _text(key).strip("'\"`") if key is not None else ""
        if name == "modules":
            owner = node.parent.parent if node.parent is not None else None
            owner_key = owner.child_by_field_name("key") if owner is not None and owner.type == "pair" else None
            if owner_key is None or _text(owner_key).strip("'\"`") != "resolve":
                continue
        elif name not in {"moduleDirectories", "modulePaths"}:
            continue
        value = node.child_by_field_name("value")
        items = [c for c in value.named_children if c.type != "comment"] if value is not None and value.type == "array" else None
        if items is None:
            found.append(None)
            continue
        for item in items:
            text = _string_value(item)
            if text != "node_modules":
                found.append(text)
    return found


def _audited_sync_read(repo: _Repo, path: str, call: Node, callee: Node) -> bool:
    """Whether the read is a call of an audited synchronous SDK accessor
    (:data:`SYNC_AUDITS`) imported from its package, at a version inside the
    audit, with nothing redirecting the package's name."""
    tree = repo.tree(path)
    if tree is None:
        return False
    audit = _audited_package(tree, call, callee)
    if audit is None:
        return False
    return _version_audited(repo, audit) and not _package_redirected(repo, path, audit.package)


def _declared_sync(function: Node) -> bool:
    """Whether the wrapper's own declared return type is a primitive or a union of
    primitive and literal types (``boolean``, ``boolean | undefined``,
    ``'on' | 'off'``): never ``any``, ``unknown``, a Promise or an object. Its
    own annotation, or the function type its ``const`` is declared with."""
    if _primitive_return(function.child_by_field_name("return_type")) or _jsdoc_return(function) == "sync":
        return True
    holder = function.parent
    if holder is not None and holder.type == "variable_declarator" and holder.child_by_field_name("value") == function:
        if _sync_function_annotation(holder.child_by_field_name("type")):
            return True
    return False


#: What lets code in a file reach a binding of that file by name without
#: spelling a reference to it.
_FILE_REFLECTION = frozenset({"eval", "Function"})
_GLOBAL_RECEIVERS = frozenset({"this", "globalThis", "window", "self", "global"})
#: The rewire API and package: they read any top-level binding of a module from another file.
_REWIRE = re.compile(rb"__(?:RewireAPI|Rewire|ResetDependency|GetDependency|get|set|with)__|\brewire\b")


def _file_reflects(tree: Node) -> str | None:
    """A reason when code in the file may reach its bindings by a computed name:
    ``eval``, ``Function``, a ``with`` statement, a computed member of
    ``this`` or the global object, or a ``new Proxy(…)``."""
    for node in ts_syntax._walk(tree):
        if node.type == "with_statement":
            return f"line {node.start_point[0] + 1} has a `with` statement"
        if node.type == "identifier" and _text(node) in _FILE_REFLECTION:
            return f"line {node.start_point[0] + 1} uses `{_text(node)}`"
        if node.type == "new_expression":
            ctor = node.child_by_field_name("constructor")
            if ctor is not None and _text(ctor) == "Proxy":
                # A trap answers any property, by name or not, with any value.
                return f"line {node.start_point[0] + 1} makes a `Proxy`"
        if node.type == "subscript_expression":
            owner = node.child_by_field_name("object")
            while owner is not None and owner.type in _SEE_THROUGH:
                owner = _unwrap_once(owner)
            if owner is not None and (owner.type == "this" or (owner.type == "identifier" and _text(owner) in _GLOBAL_RECEIVERS)):
                return f"line {node.start_point[0] + 1} reads a computed member of `{_text(owner)}`"
    return None


def _module_scope_reflection(repo: _Repo) -> bool:
    """Whether anything in the checkout may reach a module's top-level binding
    from another file: the rewire API or package in a source, or ``rewire`` in
    a ``package.json``. Read once per run; an unreadable file answers yes."""
    cached = getattr(repo, "_module_scope_reflection", None)
    if cached is not None:
        return cached
    found = False
    root = getattr(repo, "checkout", None) or getattr(repo, "root", None)
    if root is not None and Path(root).is_dir():
        for current, directories, files in os.walk(root):
            directories[:] = [d for d in directories if d not in {"node_modules", ".git"}]
            for file in files:
                if file != "package.json" and Path(file).suffix not in _EXTENSIONS and not file.endswith(_FOREIGN_SUFFIXES):
                    continue
                try:
                    found = _spells_rewire(Path(current) / file)
                except OSError:
                    found = True
                if found:
                    break
            if found:
                break
    repo._module_scope_reflection = found  # type: ignore[attr-defined]
    return found


def _spells_rewire(file: Path) -> bool:
    """Whether ``file`` spells the rewire API or package outside a comment.

    A TypeScript or JavaScript source is read with its comments blanked
    (:func:`_without_comments`), and only when the raw bytes match: a
    comment (``// keeps the pre-rewire behaviour``) loads nothing. A
    ``package.json``, a component or a file that does not decode is read
    as it is."""
    data = file.read_bytes()
    if not _REWIRE.search(data):
        return False
    grammar = _EXTENSIONS.get(file.suffix)
    if grammar is None:
        return True
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return True
    return _REWIRE.search(_without_comments(text, grammar).encode("utf-8")) is not None


def _exported(function: Node) -> bool:
    """Whether ``function``'s declaration sits in an ``export`` statement."""
    current: Node | None = function
    while current is not None and current.type not in {"program", "statement_block"}:
        if current.type == "export_statement":
            return True
        current = current.parent
    return False


def _private_only_tested(repo: _Repo, path: str, function: Node, depth: int = 0, seen: frozenset[int] = frozenset()) -> str | None:
    """Why a read returned from ``function`` cannot fold without sync evidence,
    or ``None`` when it can: ``function`` is a plain named function private to
    its module (no export of any form, the file a module, not a classic
    script, and nothing that reaches a binding by a computed name in the file
    or by name from another one), and every mention of its name in the file
    is a call whose result is only tested, or returned from another such
    function (to ``_MAX_DEPTH`` levels)."""
    if function.id in seen:
        return None
    if depth > _MAX_DEPTH:
        return "the chain of functions returning the read is too deep to check"
    name_node = _function_name(function)
    if name_node is None:
        return "it is returned from a function with no name"
    plain = _plain_function(function)
    if plain is not None:
        return plain
    if _exported(function):
        return "it is returned from an exported function, whose callers in other files can't all be followed"
    script = _classic_script(repo, path, function)
    if script is not None:
        return script
    tree = repo.tree(path)
    if tree is None:
        return "its file could not be parsed"
    reflects = _file_reflects(tree)
    if reflects is not None:
        return f"its file may reach the function by a computed name ({reflects})"
    if _module_scope_reflection(repo):
        return "the checkout uses rewire, which reaches a module's private functions from other files"
    name = _text(name_node)
    shown = Path(path).name
    for node in ts_syntax._walk(tree):
        if node.type not in {"identifier", "shorthand_property_identifier"} or _text(node) != name or node == name_node:
            continue
        where = f"{shown}:{node.start_point[0] + 1}"
        if node.type == "shorthand_property_identifier":
            return f"it is stored in an object at {where}"
        parent = node.parent
        if parent is None or _in_type(node):
            continue
        if parent.type == "export_specifier":
            return f"it is exported at {where}"
        if _is_binding(node):
            continue  # another binding of the name (a parameter, a nested local)
        call = parent if parent.type == "call_expression" and parent.child_by_field_name("function") == node else None
        if call is None:
            return f"it is used as a value at {where}"
        top, cast = _unwrap(call)
        if cast:
            return f"its result is cast at {where}"
        if _boolean_only(top) or _bound_boolean_only(top):
            continue
        returned = _returned_function(top)
        if returned is not None and _function_name(returned) is not None:
            if _declared_sync(returned) or declared_return_kind(returned) == "sync":
                continue
            reason = _private_only_tested(repo, path, returned, depth + 1, seen | {function.id})
            if reason is not None:
                return reason
            continue
        return f"its result is used other than as a test at {where}"
    return None


#: The end of every reason a returned read is left for, saying how to unblock it.
#: What unblocks a read refused for a declaration that could be async.
_DECLARE_SYNC = "; if that declaration returns a boolean, declare its return type there (`: boolean`)"


#: The part of a refusal that names a ``trusted-accessors`` entry.
_ENTRY_ADVICE = re.compile(r"(?:, or, |; )if it never returns a Promise, name it in `trusted-accessors` as `([^`]+)`")


def _unblock_sync(repo: "_Repo", path: str, callee: Node, accessor: str, at: tuple[str, int]) -> str:
    """What unblocks a read refused for the declaration of ``accessor`` ``at`` a
    file and line. A JavaScript file has no annotations, and a ``@returns
    {boolean}`` comment proves nothing, so there the advice is a comparison in
    the function, or the ``trusted-accessors`` entry the read resolves to."""
    if _EXTENSIONS.get(Path(at[0]).suffix.lower()) != "js":
        return _DECLARE_SYNC
    from flag_cleanup import ts_trusted_reads

    directory = repo.root.is_dir()
    entry = ts_trusted_reads.entry_for(repo.scope_files(), path, callee, accessor) if directory else None
    trust = f"if it never returns a Promise, name it in `trusted-accessors` as `{entry}`" if entry else ""
    tree = repo.tree(str(repo.root / at[0] if directory else repo.root))
    function = next(
        (n for n in ts_syntax._walk(tree) if n.type in _FUNCTION_NODES and _starts_declaration(n, at[1])), None
    ) if tree is not None else None
    if function is None or function.type.startswith("generator") or any(c.type in ("async", "*") for c in function.children):
        # Taken from elsewhere (`const { isOn } = require(…)`), or async: no comparison there helps.
        return f"; {trust}" if trust else ""
    for returned in _returned_expressions(function):
        value = _unwrapped(returned) if returned is not None else None
        if value is not None and value.type in {"object", "array", "class"} | _FUNCTION_VALUES:
            shown = " ".join(ts_new.plain(_text(value)).split())
            return f"; it returns `{shown if len(shown) <= 60 else shown[:57] + '...'}`, which is not a boolean"
    compare = "if that declaration returns a boolean, return a comparison there (`… === true`; await it first if it is a Promise)"
    return f"; {compare}" + (f", or, {trust}" if trust else "")


def _starts_declaration(function: Node, line: int) -> bool:
    """Whether ``function`` is, or is held by, a declaration starting on ``line``."""
    node: Node | None = function
    while node is not None:
        if node.start_point[0] + 1 == line:
            return True
        node = node.parent
        if node is None or node.type not in _DOC_HOLDERS:
            return False
    return False


_UNBLOCK = (
    "; declare the wrapper's return type (`: boolean`), since the accessor is not a known "
    "synchronous SDK accessor"
)


#: Prefix of a LEAVE reason for a read DECLARED to return something other
#: than a boolean (:func:`refusal` words the flag's refusal by it).
NONBOOLEAN_RESULT = "it is declared to return"

#: Generic types whose value is never a boolean.
_NON_BOOLEAN_GENERICS = frozenset(
    {"Array", "ReadonlyArray", "Record", "Map", "Set", "WeakMap", "WeakSet", "ReadonlyMap", "ReadonlySet", "Partial", "Required", "Readonly", "Pick", "Omit"}
)
_NON_BOOLEAN_PREDEFINED = frozenset({"string", "number", "bigint", "symbol", "object", "void", "never"})
#: A JSDoc type naming a value that is never a boolean.
_JSDOC_NON_BOOLEAN = re.compile(r"\b(?:string|number|bigint|symbol|Object|object|Array|String|Number|void)\b|\[\]|\{|'|\"")


def _non_boolean_type(node: Node | None, tree: Node, depth: int = 0) -> bool:
    """Whether a declared type says the value may be something other than a
    boolean (``string``, ``number``, a string or number literal, an object,
    array, tuple, function or template type, an enum or interface of the
    file, an alias of the file to any of those, a union with such a member
    and no boolean one). ``Promise<T>``/``PromiseLike<T>`` are judged by ``T`` (an awaited
    or returned read is the same value). Anything this cannot read (an
    imported or unknown name, a type parameter, ``any``, ``unknown``, a
    conditional or indexed type) says nothing."""
    from flag_cleanup import ts_scope

    bare = _bare_type(node)
    if bare is None or depth > 8:
        return False
    kind = bare.type
    if kind == "predefined_type":
        return _text(bare).strip() in _NON_BOOLEAN_PREDEFINED
    if kind == "literal_type":
        return _text(bare).strip() not in ("true", "false", "undefined", "null")
    if kind in ("object_type", "array_type", "tuple_type", "function_type", "template_literal_type", "constructor_type"):
        return True
    if kind == "union_type":
        # A union with a boolean in it (`boolean | 'on'`) is read as a
        # boolean, as it always was; one without (`'on' | 'off'`) is not.
        members = _union_members(bare)
        if any(_text(m).strip() in ("boolean", "true", "false") for m in members):
            return False
        return any(_non_boolean_type(m, tree, depth + 1) for m in members)
    if kind == "intersection_type":
        return any(_non_boolean_type(m, tree, depth + 1) for m in bare.named_children if m.type != "comment")
    if kind == "generic_type":
        name = bare.child_by_field_name("name")
        args = bare.child_by_field_name("type_arguments")
        text = _text(name) if name is not None else ""
        if text in ("Promise", "PromiseLike"):
            items = [c for c in args.named_children if c.type != "comment"] if args is not None else []
            return len(items) == 1 and _non_boolean_type(items[0], tree, depth + 1)
        return text in _NON_BOOLEAN_GENERICS
    if kind == "type_identifier":
        name = _text(bare)
        ancestor = bare.parent
        while ancestor is not None:
            if name in _type_parameters(ancestor):
                return False  # a type parameter: any type at all
            ancestor = ancestor.parent
        found = [
            d for d in tree.named_children
            for d in ([d.child_by_field_name("declaration") or d] if d.type == "export_statement" else [d])
            if d is not None and d.type in ("type_alias_declaration", "interface_declaration", "enum_declaration")
            and _name_of(d) == name
        ]
        if len(found) != 1 or len(ts_scope.bindings(tree, name)) > 1:
            return False
        declared = found[0]
        if declared.type != "type_alias_declaration":
            return True  # an interface or an enum: an object, a string or a number
        if declared.child_by_field_name("type_parameters") is not None:
            return False
        return _non_boolean_type(declared.child_by_field_name("value"), tree, depth + 1)
    return False


def _nonboolean_declared(node: Node, tree: Node) -> str | None:
    """The declared return type of a declaration of an accessor's name when it
    says the call returns something other than a boolean
    (:func:`_non_boolean_type`): a function's or method's return type, a
    property's or binding's function type, a function value's return type, or
    a JSDoc ``@return {T}`` where there is no annotation. ``None`` otherwise."""
    rtype: Node | None = None
    if node.type in _VALUE_KINDS:
        value = node.child_by_field_name("value")
        annotation = node.child_by_field_name("type")
        ftype = _whole_function_type(annotation)
        named = _named_signatures(annotation, tree)
        if named:
            for signature in named:
                found = signature.child_by_field_name("return_type")
                if found is not None and _non_boolean_type(found, tree):
                    return _text(found).strip().lstrip(":").strip()
            return None
        if ftype is not None:
            rtype = ftype.child_by_field_name("return_type")
        elif value is not None and value.type in _FUNCTION_VALUES:
            rtype = value.child_by_field_name("return_type")
        else:
            return None
    else:
        rtype = node.child_by_field_name("return_type")
    if rtype is not None:
        return _text(rtype).strip().lstrip(":").strip() if _non_boolean_type(rtype, tree) else None
    doc = _jsdoc_type(node)
    return doc if doc is not None and _JSDOC_NON_BOOLEAN.search(doc) else None


def _named_signatures(annotation: Node | None, tree: Node) -> list[Node]:
    """The call signatures a binding's type NAMES (``const variant: VariantFn``):
    a same-file, non-generic ``type VariantFn = (f: string) => string``, or a
    same-file interface's call signatures (``interface VariantFn { (f:
    string): string }``); empty otherwise."""
    from flag_cleanup import ts_scope

    bare = _bare_type(annotation)
    if bare is None or bare.type != "type_identifier":
        return []
    name = _text(bare)
    found = [
        d for child in tree.named_children
        for d in ([child.child_by_field_name("declaration") or child] if child.type == "export_statement" else [child])
        if d is not None and d.type in ("type_alias_declaration", "interface_declaration") and _name_of(d) == name
    ]
    if not found or len(ts_scope.bindings(tree, name)) > 1:
        return []
    signatures: list[Node] = []
    for declared in found:
        if declared.type == "type_alias_declaration":
            if declared.child_by_field_name("type_parameters") is not None:
                return []
            value = _whole_function_type(declared.child_by_field_name("value"))
            if value is not None:
                signatures.append(value)
        else:
            body = declared.child_by_field_name("body")
            signatures += [c for c in (body.named_children if body is not None else []) if c.type == "call_signature"]
    return signatures


def _jsdoc_type(function: Node) -> str | None:
    """The type of the ``@return {T}`` of the doc comment in front of
    ``function`` or of the declaration holding it (:func:`_jsdoc_return`),
    or else the return type of a function type its ``@type`` gives
    (``@type {(f: string) => string}``, ``@type {function(string): string}``)."""
    node: Node | None = function
    while node is not None:
        previous = node.prev_sibling
        if previous is not None and previous.type == "comment":
            tag = _JSDOC_RETURN.search(_text(previous))
            return tag.group(1).strip() if tag is not None else _jsdoc_type_return(_text(previous))
        node = node.parent
        if node is None or node.type not in _DOC_HOLDERS:
            return None
    return None


def _jsdoc_type_return(comment: str) -> str | None:
    """The return type of the function type in a doc comment's ``@type {…}``
    (braces balanced): what follows its last top-level ``=>``, or the ``:``
    after a ``function(…)``'s parameters. None when the tag is missing or is
    not a function type."""
    found = re.search(r"@type\s*\{", comment)
    if found is None:
        return None
    depth, start = 1, found.end()
    end = start
    while end < len(comment) and depth:
        depth += {"{": 1, "}": -1}.get(comment[end], 0)
        end += 1
    if depth:
        return None
    body = comment[start:end - 1].strip()
    level, arrow, closing = 0, None, None
    for index, char in enumerate(body):
        if char in "([{<":
            level += 1
        elif char in ")]}>" and not (char == ">" and index and body[index - 1] == "="):
            level -= 1
            if char == ")" and level == 0 and closing is None:
                closing = index
        elif char == "=" and body[index + 1:index + 2] == ">" and level == 0:
            arrow = index
    if arrow is not None:
        return body[arrow + 2:].strip() or None
    if body.startswith("function") and closing is not None and body[closing + 1:].lstrip().startswith(":"):
        return body[closing + 1:].lstrip()[1:].strip() or None
    return None


# --- P2: JSDoc-typed receivers in plain JavaScript (user ruling, 2026-12-04) -------------------

_JSDOC_PARAM = re.compile(r"@param\s*\{")


def _doc_comment(function: Node) -> str | None:
    """The doc comment in front of ``function`` or of the declaration,
    member or export holding it (:data:`_DOC_HOLDERS`), else None."""
    node: Node | None = function
    while node is not None:
        previous = node.prev_sibling
        if previous is not None and previous.type == "comment":
            text = _text(previous)
            return text if text.startswith("/**") else None
        node = node.parent
        if node is None or node.type not in _DOC_HOLDERS:
            return None
    return None


def _jsdoc_params(comment: str) -> dict[str, str]:
    """``@param {T} name.path`` of a doc comment, by its dotted name (braces
    balanced in ``T``; ``[name]`` and ``[name=default]`` read as ``name``). A
    name given twice is dropped: which one a reader means is unknown."""
    found: dict[str, str] = {}
    twice: set[str] = set()
    for match in _JSDOC_PARAM.finditer(comment):
        depth, end = 1, match.end()
        while end < len(comment) and depth:
            depth += {"{": 1, "}": -1}.get(comment[end], 0)
            end += 1
        if depth:
            break
        kind = comment[match.end():end - 1].strip()
        name = re.match(r"\s*\[?\s*([\w$]+(?:\.[\w$#]+)*)", comment[end:])
        if name is None:
            continue
        key = name.group(1)
        if key in found:
            twice.add(key)
        found[key] = kind
    return {k: v for k, v in found.items() if k not in twice}


def _function_type_kind(kind: str) -> str | None:
    """``sync`` / ``promise`` / ``other`` for a JSDoc function type
    (``(k: string) => boolean``, ``function(string): boolean``), None when
    ``kind`` is not one."""
    body = kind.strip()
    level, arrow, closing = 0, None, None
    for index, char in enumerate(body):
        if char in "([{<":
            level += 1
        elif char in ")]}>" and not (char == ">" and index and body[index - 1] == "="):
            level -= 1
            if char == ")" and level == 0 and closing is None:
                closing = index
        elif char == "=" and body[index + 1:index + 2] == ">" and level == 0:
            arrow = index
    if arrow is not None and body.startswith("("):
        returned = body[arrow + 2:].strip()
    elif body.startswith("function") and closing is not None and body[closing + 1:].lstrip().startswith(":"):
        returned = body[closing + 1:].lstrip()[1:].strip()
    else:
        return None
    if re.match(r"Promise\s*<", returned) and _whole_generic(returned):
        return "promise"
    if returned == "boolean" or _nullable_boolean(returned.replace(" ", "")):
        return "sync"
    return "other"


def _plain_parameters(function: Node) -> list[Node]:
    """A JavaScript function's plain identifier parameters."""
    params = function.child_by_field_name("parameters")
    if params is None:
        single = function.child_by_field_name("parameter")
        return [single] if single is not None and single.type == "identifier" else []
    found = []
    for param in params.named_children:
        if param.type in ("required_parameter", "optional_parameter"):
            if param.child_by_field_name("value") is not None:
                continue  # a default: the doc may describe only what callers pass
            param = param.child_by_field_name("pattern")
        if param is not None and param.type == "identifier":
            found.append(param)
    return found


def _jsdoc_path_kind(function: Node, param: str, path: list[str], accessor: str) -> str | None:
    """What the doc comment of ``function`` says ``param.path…accessor``
    returns, when one ``@param`` types exactly that path with a function
    type; None when it says nothing."""
    comment = _doc_comment(function)
    if comment is None:
        return None
    kind = _jsdoc_params(comment).get(".".join([param, *path, accessor]))
    return _function_type_kind(kind) if kind is not None else None


def _unwrapped(node: Node) -> Node:
    while node.type in _SEE_THROUGH:
        inner = _unwrap_once(node)
        if inner is None:
            break
        node = inner
    return node


def _jsdoc_receiver_kind(repo: "_Repo", path: str, call: Node, callee: Node, accessor: str) -> str | None:
    """P2: ``sync`` / ``promise`` / ``other`` for a read in a JavaScript
    source whose receiver a JSDoc ``@param`` types (user ruling 2026-12-04:
    JSDoc in plain JavaScript is trusted as TypeScript annotations are),
    None when nothing does. The receiver is a parameter ``p`` of the
    enclosing function, which the function never rebinds (nor ``arguments``,
    ``eval`` or ``with`` could), with ``@param {(k: string) => boolean}
    p.isOn`` on it; a read in a closure over an outer function's documented
    parameter only takes a ``promise`` from it. A constructor-set member
    (``this.labs`` typed by the constructor's ``@param``) is a receiver
    only while its class passes :func:`_this_member_kind`'s whitelist."""
    if _typed_source(path) or re.search(r"\.d\.[mc]?ts\Z", path) or callee.type != "member_expression":
        return None
    receiver = callee.child_by_field_name("object")
    while receiver is not None and receiver.type in _SEE_THROUGH:
        receiver = _unwrap_once(receiver)
    if receiver is None:
        return None
    if receiver.type == "member_expression":
        return _this_member_kind(repo, path, receiver, accessor)
    if receiver.type == "identifier":
        name = _text(receiver)
        function = call
        while function is not None:
            function = function.parent
            if function is None or function.type in _FUNCTION_NODES:
                break
        if function is None:
            return None
        if not any(_text(p) == name for p in _plain_parameters(function)):
            # A closure over an outer function's parameter: that function's doc
            # can only add a Promise here (``promise``), never prove a boolean.
            outer = function.parent
            while outer is not None and not (outer.type in _FUNCTION_NODES and any(_text(p) == name for p in _plain_parameters(outer))):
                outer = outer.parent
            return "promise" if outer is not None and _jsdoc_path_kind(outer, name, [], accessor) == "promise" else None
        body = function.child_by_field_name("body")
        if body is None or _rebinds(body, name) or _binding_reassigned(body, name, function):
            return None
        tree = function
        while tree.parent is not None:
            tree = tree.parent
        if _rebinds_by_reflection(tree) or any(
            n.type == "identifier" and _text(n) == "arguments" for n in ts_syntax._walk(body)
        ):
            return None  # `eval`, `with` or `arguments[0] = …` may rebind the parameter unseen
        return _jsdoc_path_kind(function, name, [], accessor)
    return None


# --- P2a: a constructor-set member typed by the constructor's JSDoc (user ruling 2026-12-09) ----
#
# `this.labs.isSet(k)` in a method is typed by the constructor's `@param {…} deps.labs.isSet` when
# `this.labs` there is provably the value the constructor stored. What can make it something else
# is another object running the method (its prototype reached, the method read as a value), the
# member replaced on an instance, or the class extended. Each is closed by a WHITELIST, not by
# listing shapes: the class value is only constructed, compared or read for a static member; the
# methods are only called through a receiver; and no reflective prototype or `this`-binding API, no
# computed member and no copy onto an object that may be an instance appears in a file that can
# reach the class through imports. Files that only receive an instance (dependency injection) are
# not judged (the ruling's residue), but a write of the member's NAME anywhere is.

#: Members of a class value that hand out its prototype or run it on another receiver.
_CLASS_REFLECTIVE_KEYS = frozenset({"prototype", "__proto__", "constructor", "call", "apply", "bind", "caller", "arguments"})
#: Members whose use reaches or replaces an object's prototype, or reads a method's descriptor.
_PROTOTYPE_APIS = frozenset(
    {"getPrototypeOf", "setPrototypeOf", "getOwnPropertyDescriptor", "getOwnPropertyDescriptors", "__proto__",
     "__defineGetter__", "__defineSetter__", "__lookupGetter__", "__lookupSetter__"}
)
#: Calls that run a function on a receiver they are handed.
_RECEIVER_BINDERS = frozenset({"call", "apply", "bind"})
#: Class members that are fields (a declaration with no value only names the slot).
_FIELD_NODES = frozenset({"public_field_definition", "field_definition"})


def _this_member_kind(repo: "_Repo", path: str, receiver: Node, accessor: str) -> str | None:
    """``sync`` / ``promise`` / ``other`` for ``this.X.<accessor>(…)`` in a
    method of a JavaScript class whose constructor stores ``this.X =
    p.a.b`` from a parameter its JSDoc types (``@param {…} p.a.b.<accessor>``),
    None unless every condition holds:

    - the class extends nothing, the read sits in one of its non-static
      methods (arrows looked through), and the file has no ``eval``/``with``;
    - ``this.X = p…`` is a statement of the constructor's own body, the only
      write of a member named ``X`` (by any key, ``delete`` included) in the
      file; the statements before it run no method of the instance
      (:func:`_inert_this_store`) and no instance field initializer mentions
      ``this`` (no method can run before it is set); the parameter is not
      rebound and ``arguments`` is not used there;
    - the class declares no member named ``X`` but a field with no value,
      and no computed member that may be it; nothing writes a member of
      ``this.X`` or copies onto it (:func:`_receiver_member_written`);
    - no other scanned source writes, defines, copies or deletes a member
      named ``X`` (:func:`_member_named_elsewhere`; a private ``#X`` is
      reachable only here);
    - the class passes :func:`_class_whitelisted`."""
    this = receiver.child_by_field_name("object")
    field = receiver.child_by_field_name("property")
    while this is not None and this.type in _SEE_THROUGH:
        this = _unwrap_once(this)
    if this is None or this.type != "this" or field is None or field.type not in ("property_identifier", "private_property_identifier"):
        return None
    method = _enclosing_plain_function(this)
    if (
        method is None
        or method.type != "method_definition"
        or any(c.type == "static" for c in method.children)
        or _name_of(method) == "constructor"
    ):
        return None
    body = method.parent
    cls = body.parent if body is not None and body.type == "class_body" else None
    if cls is None or cls.type not in ("class_declaration", "class") or any(c.type == "class_heritage" for c in cls.children):
        return None
    constructor = next(
        (m for m in body.named_children if m.type == "method_definition" and _name_of(m) == "constructor"
         and not any(c.type == "static" for c in m.children)),
        None,
    )
    ctor_body = constructor.child_by_field_name("body") if constructor is not None else None
    if ctor_body is None:
        return None
    member = _text(field)
    tree = cls
    while tree.parent is not None:
        tree = tree.parent
    if _rebinds_by_reflection(tree) or _class_member_named(body, member):
        return None
    write = _only_member_write(tree, member)
    statement = write.parent.parent if write is not None and write.parent is not None else None
    if (
        write is None
        or write.parent.type != "assignment_expression"
        or write.parent.child_by_field_name("left") != write
        or statement is None
        or statement.type != "expression_statement"
        or statement.parent != ctor_body
    ):
        return None
    target = write.child_by_field_name("object")
    if target is None or target.type != "this":
        return None
    accessors = frozenset(
        n for m in body.named_children
        if m.type == "method_definition" and any(c.type in ("get", "set") for c in m.children) and (n := _name_of(m)) is not None
    )
    for earlier in ctor_body.named_children:
        if earlier == statement:
            break
        if not _inert_this_store(earlier, accessors):
            return None  # a method may run before the member is set
    for child in body.named_children:
        value = child.child_by_field_name("value") if child.type in _FIELD_NODES else None
        if value is not None and not any(c.type == "static" for c in child.children) and any(
            n.type == "this" for n in ts_syntax._walk(value)
        ):
            return None  # an instance field initializer runs before the constructor's body
    value = write.parent.child_by_field_name("right")
    while value is not None and value.type in _SEE_THROUGH:
        value = _unwrap_once(value)
    chain: list[str] = []
    while value is not None and value.type == "member_expression":
        prop = value.child_by_field_name("property")
        if prop is None or prop.type != "property_identifier":
            return None
        chain.insert(0, _text(prop))
        value = value.child_by_field_name("object")
    if value is None or value.type != "identifier":
        return None
    param = _text(value)
    if (
        not any(_text(p) == param for p in _plain_parameters(constructor))
        or _rebinds(ctor_body, param)
        or _binding_reassigned(ctor_body, param, constructor)
        or any(n.type == "identifier" and _text(n) == "arguments" for n in ts_syntax._walk(ctor_body))
    ):
        return None
    kind = _jsdoc_path_kind(constructor, param, chain, accessor)
    if kind is None:
        return None
    if _receiver_member_written(tree, member):
        return None  # `this.flags.isOn = …`, `Object.assign(this.flags, …)`
    if not member.startswith("#") and _member_named_elsewhere(repo, path, member):
        return None
    class_names = {n for m in body.named_children if (n := _name_of(m)) is not None}
    closed = frozenset({*class_names, member, *chain, accessor, *getattr(repo, "accessors", ())})
    if _prototype_defined_anywhere(repo, closed):
        return None  # an accessor an instance may inherit, the registry, or a name no text check reads
    if _classic_script_global(repo, path, tree, cls):
        return None  # another script may reach the class as a global
    if not _class_whitelisted(repo, path, cls):
        return None
    return kind


def _inert_this_store(statement: Node, accessors: frozenset[str]) -> bool:
    """Whether a constructor statement that runs before the member is set
    runs no method of the instance: it mentions neither ``this`` nor
    ``super``, or it is ``this.k = <value>`` with a fixed ``k`` that is no
    accessor of the class and a value that mentions neither (the instance
    is reachable from nothing else yet)."""
    if not any(n.type in ("this", "super") for n in ts_syntax._walk(statement)):
        return True
    if statement.type != "expression_statement":
        return False
    assignment = next((c for c in statement.named_children if c.type != "comment"), None)
    if assignment is None or assignment.type != "assignment_expression":
        return False
    left = assignment.child_by_field_name("left")
    right = assignment.child_by_field_name("right")
    if left is None or right is None or left.type != "member_expression":
        return False
    obj = left.child_by_field_name("object")
    key = _fixed_key(left)
    return (
        obj is not None
        and obj.type == "this"
        and key is not None
        and key not in accessors
        and not any(n.type in ("this", "super") for n in ts_syntax._walk(right))
    )


def _only_member_write(tree: Node, member: str) -> Node | None:
    """The one member expression of the file that writes (or deletes) a
    member named ``member``, None when there is none, more than one, or a
    write whose key cannot be read (``o[k] = v``, a destructuring
    assignment, ``defineProperty``/``Reflect.set`` with that or a computed
    key)."""
    found: list[Node] = []
    for node in ts_syntax._walk(tree):
        if node.type in ("member_expression", "subscript_expression") and (_written_target(node) or _member_written(node)):
            key = _fixed_key(node) if node.type == "member_expression" else _static_key(node.child_by_field_name("index"))
            if key is None or key == member:
                found.append(node)
        elif node.type in _ASSIGNMENTS:
            left = node.child_by_field_name("left")
            if left is not None and left.type in ("object_pattern", "array_pattern"):
                return None  # a destructuring write may set any member
        elif node.type == "call_expression":
            written = _write_of(node, member)
            if written is not None and written[0] == "member":
                return None  # `Object.defineProperty(o, "flags", …)`, `Reflect.set(o, "flags", v)`
            # (A copy onto anything but a fresh object fails `_connected_file_ok` for this file.)
    return found[0] if len(found) == 1 else None


def _class_member_named(body: Node, member: str) -> bool:
    """Whether a class body declares a member (method, accessor, field with a
    value, static or not) named ``member``, or one whose computed name may
    be it. An instance field declared with no value only names the slot the
    constructor fills (``#flags;``)."""
    for child in body.named_children:
        name = child.child_by_field_name("name") or child.child_by_field_name("property")
        if name is None:
            continue
        if name.type == "computed_property_name":
            spelled = _static_key(name)
            if spelled is None or spelled == member:
                return True
        elif _text(name).strip("'\"") == member:
            if child.type in _FIELD_NODES and child.child_by_field_name("value") is None and not any(
                c.type == "static" for c in child.children
            ):
                continue
            return True
    return False


def _receiver_member_written(tree: Node, member: str) -> bool:
    """Whether the file writes a member of ``this.<member>`` (by any key) or
    copies onto it: what a JSDoc type of that member's function cannot see."""

    def on_member(node: Node | None) -> bool:
        node = _unwrapped(node) if node is not None else None
        if node is None or node.type not in ("member_expression", "subscript_expression"):
            return False
        obj = node.child_by_field_name("object")
        key = _fixed_key(node) if node.type == "member_expression" else _static_key(node.child_by_field_name("index"))
        return obj is not None and _unwrapped(obj).type == "this" and key == member

    for node in ts_syntax._walk(tree):
        if node.type in ("member_expression", "subscript_expression") and (_written_target(node) or _member_written(node)):
            if on_member(node.child_by_field_name("object")):
                return True
        if node.type in _COPY_NODES:
            copy = _bulk_copy(node, any_value=True)
            if copy is not None and (copy[0] is None or any(on_member(t) for t in copy[0])):
                return True
    return False


def _member_named_elsewhere(repo: "_Repo", path: str, member: str) -> bool:
    """Whether a scanned source other than ``path`` writes, defines, deletes
    or destructures onto a member named ``member`` (``a.flags = …``,
    ``a["flags"] = …``, ``defineProperty``, ``Reflect.set``, ``delete
    a.flags``), or copies an object naming it onto anything but a fresh
    object (``Object.assign(a, { flags })``): any of them may be an
    instance of a class of ``path``. Not a write onto the fresh ``this`` of
    another class's constructor whose ``this`` is only ever a member's
    object there (:func:`_sealed_fresh_this_write`): that object is that
    class's own instance, which only a reflective API could re-parent.
    Kept per run."""
    cache = repo.__dict__.setdefault("_member_named_elsewhere", {})
    here = str(Path(path).resolve())
    key = (here, member)
    if key in cache:
        return cache[key]
    found = False
    for other, tree in getattr(repo, "sources", ()):
        if str(Path(other).resolve()) == here:
            continue
        if member.encode() not in tree.text:  # root-text-ok: a membership test
            continue
        for node in ts_syntax._walk(tree):
            if node.type == "with_statement" or (node.type in _COPY_NODES and _evaluates_code(node)):
                found = True  # `with (a) { flags = v }`, code from a string that spells the name
                break
            if node.type in _ASSIGNMENTS or node.type in ("call_expression", "for_in_statement"):
                written = _write_of(node, member)
                if written is not None and written[0] == "member" and not _sealed_fresh_this_write(node):
                    found = True
                    break
            if node.type == "unary_expression" and _text(node.child_by_field_name("operator")) == "delete":
                argument = _unwrapped(node.child_by_field_name("argument") or node)
                if argument.type in ("member_expression", "subscript_expression"):
                    key_name = _fixed_key(argument) if argument.type == "member_expression" else _static_key(argument.child_by_field_name("index"))
                    if key_name == member:
                        found = True
                        break
            if node.type in _COPY_NODES:
                copy = _bulk_copy(node, any_value=True)
                fresh = copy is not None and copy[0] is not None and all(_fresh_copy_target(t) for t in copy[0])
                if copy is not None and not fresh and copy[1] is not None and any(_names_member(s, member) for s in copy[1]):
                    found = True
                    break
        if found:
            break
    cache[key] = found
    return found


def _fresh_copy_target(target: Node) -> bool:
    """Whether a copy's target is a new object no class's method can run on
    without a reflective API: a literal (but one spelling ``__proto__``),
    ``new``, a function or class expression."""
    target = _unwrapped(target)
    if target.type not in _FRESH_VALUES:
        return False
    return target.type != "object" or not any(
        _static_key(c.child_by_field_name("key")) == "__proto__" for c in target.named_children if c.type == "pair"
    )


def _sealed_fresh_this_write(node: Node) -> bool:
    """A :func:`_fresh_this_write` in a constructor whose every ``this``
    (arrows looked through) is a member's object, or the one argument of a
    ``.bind(this)``: nothing there hands the instance to code that could
    give it another prototype (``Object.setPrototypeOf(this, proto)``)."""
    if not _fresh_this_write(node):
        return False
    constructor = _enclosing_plain_function(node)
    if constructor is None:
        return False
    for this in ts_syntax._walk(constructor):
        if this.type != "this" or _enclosing_plain_function(this) != constructor:
            continue
        if not _this_handed_on(this):
            continue
        holder = this
        while holder.parent is not None and holder.parent.type in _SEE_THROUGH:
            holder = holder.parent
        arguments = holder.parent
        call = arguments.parent if arguments is not None and arguments.type == "arguments" else None
        callee = call.child_by_field_name("function") if call is not None and call.type == "call_expression" else None
        if not (
            callee is not None
            and callee.type == "member_expression"
            and _fixed_key(callee) == "bind"
            and len(arguments.named_children) == 1
        ):
            return False
    return True


def _this_owner(this: Node) -> tuple[str, Node | None]:
    """Whose ``this`` a ``this`` node is, arrows looked through:
    ``("instance", class)`` in a non-static method or instance field
    initializer, ``("static", class)`` in a static method, field initializer
    or static block, ``("other", None)`` in any other function or at the
    top level."""
    current = this.parent
    previous = this
    while current is not None:
        if current.type in _FIELD_NODES and current.child_by_field_name("value") == previous:
            body = current.parent
            cls = body.parent if body is not None and body.type == "class_body" else None
            if cls is None:
                return "other", None
            return ("static" if any(c.type == "static" for c in current.children) else "instance"), cls
        if current.type == "class_static_block":
            body = current.parent
            return "static", body.parent if body is not None and body.type == "class_body" else None
        if current.type in _FUNCTION_NODES and current.type != "arrow_function":
            if current.type == "method_definition":
                body = current.parent
                cls = body.parent if body is not None and body.type == "class_body" else None
                if cls is not None:
                    return ("static" if any(c.type == "static" for c in current.children) else "instance"), cls
            return "other", None
        previous, current = current, current.parent
    return "other", None


def _class_value_ok(value: Node, own: bool) -> bool:
    """Whether a use of the class value (its name, a module value of its
    file, a ``const`` holding one, ``this`` in a static member) is in the
    whitelist: ``new C(…)``; a member read or plain write by a fixed key
    that is not reflective (:data:`_CLASS_REFLECTIVE_KEYS`; a static member);
    a destructuring of such keys (no rest); ``instanceof``'s right operand,
    ``typeof``, a comparison; a ``const`` that is not exported (whose uses
    are judged in turn); a bare statement; and, in its own file, the right
    side of a top-level ``module.exports = C``."""
    current = value
    while current.parent is not None and current.parent.type in _SEE_THROUGH:
        current = current.parent
    parent = current.parent
    if parent is None:
        return False
    kind = parent.type
    if kind == "new_expression" and parent.child_by_field_name("constructor") == current:
        return True
    if kind in ("member_expression", "subscript_expression") and parent.child_by_field_name("object") == current:
        key = _fixed_key(parent)
        return key is not None and key not in _CLASS_REFLECTIVE_KEYS
    if kind == "binary_expression" and parent.child_by_field_name("right") == current and _text(
        parent.child_by_field_name("operator")
    ) == "instanceof":
        return True
    if _under_typeof(current) or _compared(current) or kind == "expression_statement":
        return True
    if kind == "variable_declarator" and parent.child_by_field_name("value") == current:
        declaration = parent.parent
        if declaration is not None and declaration.parent is not None and declaration.parent.type == "export_statement":
            return False
        name = parent.child_by_field_name("name")
        if name is not None and name.type == "identifier":
            return _const_declarator(parent)
        if name is not None and name.type == "object_pattern":
            for entry in name.named_children:
                if entry.type == "shorthand_property_identifier_pattern":
                    key = _text(entry)
                elif entry.type == "pair_pattern":
                    key_node = entry.child_by_field_name("key")
                    key = _static_key(key_node) if key_node is not None and key_node.type != "computed_property_name" else None
                elif entry.type == "object_assignment_pattern":
                    left = entry.child_by_field_name("left")
                    key = _text(left) if left is not None and left.type == "shorthand_property_identifier_pattern" else None
                else:
                    return False  # a rest element, a comment-free unknown
                if key is None or key in _CLASS_REFLECTIVE_KEYS:
                    return False
            return True
        return False
    if own and kind == "assignment_expression" and parent.child_by_field_name("right") == current:
        left = _unwrapped(parent.child_by_field_name("left") or parent)
        return _text(left).replace(" ", "") == "module.exports" and _top_level_exports_assignment(parent)
    return False


def _class_whitelisted(repo: "_Repo", path: str, cls: Node) -> bool:
    """Whether the class ``cls`` of ``path``, its prototype and its methods
    can only be used as ``new C(…)`` and ``instance.method(…)`` (user
    ruling 2026-12-09), judged over the files that can reach the class
    through imports: its own file and every scanned source holding a module
    value of it (:func:`_module_values`: ``require``, namespace/default
    imports, ``const`` aliases), or importing it by name. Refused: an ES
    export of the class (``export default``/``export class``: what importers
    receive is not followed here), a class value used outside
    :func:`_class_value_ok`, a component file that may load the file, a
    re-export (``export … from``), ``import()`` of it, a named import of a
    reflective key, and in any of those files :func:`_connected_file_ok`
    failing. A loader by a computed name is not followed (the residue the
    exact member rule accepts). Kept per run."""
    here = str(Path(path).resolve())
    cache = repo.__dict__.setdefault("_class_whitelisted", {})
    key = (here, cls.start_byte, cls.end_byte)
    if key not in cache:
        cache[key] = _class_whitelisted_uncached(repo, here, cls)
    return cache[key]


def _class_whitelisted_uncached(repo: "_Repo", here: str, cls: Node) -> bool:
    # Where the class value goes first: a declaration (judged by its name),
    # `module.exports = class …` (judged as the module) or a `const` (judged
    # by that name). Anywhere else it is held by what this does not follow.
    holder = cls.parent
    while holder is not None and holder.type in _SEE_THROUGH:
        holder = holder.parent
    names: list[str] = []
    name_node = cls.child_by_field_name("name")
    if name_node is not None:
        names.append(_text(name_node))
    if cls.type == "class_declaration":
        if holder is not None and holder.type == "export_statement":
            return False  # `export class C`: what importers receive is not followed here
    elif holder is not None and holder.type == "variable_declarator" and _const_declarator(holder) and (
        (bound := holder.child_by_field_name("name")) is not None and bound.type == "identifier"
    ):
        declaration = holder.parent
        if declaration is not None and declaration.parent is not None and declaration.parent.type == "export_statement":
            return False
        names.append(_text(bound))
    elif not (
        holder is not None
        and holder.type == "assignment_expression"
        and _text(_unwrapped(holder.child_by_field_name("left") or holder)).replace(" ", "") == "module.exports"
        and _top_level_exports_assignment(holder)
    ):
        return False
    tree = cls
    while tree.parent is not None:
        tree = tree.parent
    body = cls.child_by_field_name("body")
    methods = frozenset(
        n for m in (body.named_children if body is not None else ())
        if m.type == "method_definition" and (n := _name_of(m)) is not None and n != "constructor"
        and not any(c.type in ("static", "get", "set") for c in m.children)
    )
    # The class's own name and the `const`s holding it, in its own file (by text: a
    # same-named binding elsewhere in the file is judged too, which only refuses more).
    seen: set[str] = set()
    while names:
        name = names.pop()
        if name in seen:
            continue
        seen.add(name)
        for node in ts_syntax._walk(tree):
            if node.type == "shorthand_property_identifier" and _text(node) == name:
                return False  # `{ Api }`: the class handed on in an object
            if node.type == "shorthand_property_identifier_pattern" and _text(node) == name:
                return False  # a binding of the name this does not follow
            if node.type != "identifier" or _text(node) != name or node == name_node or _in_type(node):
                continue
            parent = node.parent
            if parent is not None and parent.type == "variable_declarator" and parent.child_by_field_name("name") == node:
                if not _const_declarator(parent):
                    return False  # a `let`/`var` of the name: what else it holds is not followed
                continue  # a declaration of the name (`const Api = …`): its value is judged where it is used
            if not _class_value_ok(node, own=True):
                return False
            holder = parent
            while holder is not None and holder.type in _SEE_THROUGH:
                holder = holder.parent
            if holder is not None and holder.type == "variable_declarator":
                alias = holder.child_by_field_name("name")
                if alias is not None and alias.type == "identifier":
                    names.append(_text(alias))
    for this in ts_syntax._walk(tree):
        if this.type != "this":
            continue
        owner, of = _this_owner(this)
        if of != cls:
            continue
        if owner == "static":
            if not _class_value_ok(this, own=True):
                return False
        elif not _this_handed_on(this):
            holder = this
            while holder.parent is not None and holder.parent.type in _SEE_THROUGH:
                holder = holder.parent
            key = _fixed_key(holder.parent)
            if key is None or key in ("constructor", "__proto__"):
                return False  # `this[k]`, `this.constructor`
    modules = frozenset({here})
    if _component_escapes(repo, modules):
        return False
    values = _module_values(repo, modules)
    connected: set[str] = {here}
    for where, start, end in sorted(values.spans):
        source = repo.tree(where)
        node = source.descendant_for_byte_range(start, end) if source is not None else None
        if node is None:
            return False
        if (where, start, end) not in values.certain:
            spec = _uncertain_spec(repo, where, source, node)
            if spec is not None and not _loads_module(repo, where, spec, modules):
                continue  # a package of the checkout that cannot hand the class back
        connected.add(where)
        parent = node.parent
        if parent is not None and parent.type == "variable_declarator" and parent.child_by_field_name("name") == node:
            continue  # an alias's name: its uses are spans of their own
        if where == here and _text(node).replace(" ", "") == "module.exports" and parent is not None and (
            parent.type == "assignment_expression" and parent.child_by_field_name("left") == node
        ):
            # Replacing the exports object at the top: with the class, importers'
            # module values are the class; with anything else, the class can only be
            # in it through a use of its name, which the scan above judged.
            if not _top_level_exports_assignment(parent):
                return False
            continue
        if not _class_value_ok(node, own=where == here):
            return False
    stems = _symlink_stems(repo, modules)
    for other, source in getattr(repo, "sources", ()):
        other = str(Path(other).resolve())
        loaded = _loads_by_name(repo, other, source, modules)
        if loaded is None:
            return False
        if loaded or (other not in connected and _spells_a_load(repo, other, source, modules, stems)):
            connected.add(other)  # (a load this does not follow: judged as a file that reaches the class)
    # What an instance can own or inherit: every member the class declares, and every
    # name its own code writes on `this`.
    members = set(methods)
    for child in body.named_children if body is not None else ():
        if (named := _name_of(child)) is not None:
            members.add(named)
    for node in ts_syntax._walk(cls):
        if node.type == "member_expression" and _unwrapped(node.child_by_field_name("object") or node).type == "this":
            if (written := _fixed_key(node)) is not None:
                members.add(written)
    for where in sorted(connected):
        source = repo.tree(where)
        if source is None or not _connected_file_ok(repo, where, source, methods, frozenset(members), (here, cls.start_byte, cls.end_byte)):
            return False
    return True


def _loads_module(repo: "_Repo", here: str, spec: str, modules: frozenset[str]) -> bool:
    """Whether a load of ``spec`` from ``here`` may be one of ``modules``
    (:func:`_names_module`), but a package of the checkout none of whose
    files spells a module's name (:func:`_package_may_load`). A bare
    specifier installed as a link into the checkout (``node_modules/@x/a``
    linked to ``packages/a``) is read as that folder, whatever
    :func:`_names_module` makes of the install."""
    linked = _linked_install(here, spec)
    if linked is not None:
        return _folder_may_load(repo, (linked,), modules)
    if not _names_module(repo, here, spec, modules):
        return False
    package = _package_name(spec) if _foreign_package(repo, spec, modules) else None
    return package is None or _package_may_load(repo, package, modules)


def _package_may_load(repo: "_Repo", package: str, modules: frozenset[str]) -> bool:
    """Whether a package of the checkout that holds none of ``modules`` may
    still hand one back: a file of one of its folders (its sources and its
    ``package.json``) spells a module's stem (:func:`_module_stems`), as a
    specifier loading it must. A load by a computed name is not followed,
    as in the scanned sources. Kept per run."""
    cache = repo.__dict__.setdefault("_package_may_load", {})
    key = (package, modules)
    if key in cache:
        return cache[key]
    cache[key] = _folder_may_load(repo, _package_dirs(_checkout_top(repo.root)).get(package, []), modules)
    return cache[key]


def _linked_install(here: str, spec: str) -> Path | None:
    """The folder a bare specifier's install resolves to when it is a link
    (``node_modules/@x/a`` → ``../../packages/a``), the nearest install
    from ``here`` up; None when the nearest is no link, or there is none."""
    package = _package_name(spec) if not spec.startswith((".", "/", "#", "node:")) else None
    if package is None:
        return None
    return _linked_install_in(str(Path(here).parent), package)


@functools.lru_cache(maxsize=4096)
def _linked_install_in(folder: str, package: str) -> Path | None:
    start = Path(folder)
    for current in (start, *start.parents):
        entry = current / "node_modules" / package
        if entry.is_symlink():
            try:
                return entry.resolve()
            except OSError:
                return None
        if entry.exists():
            return None
    return None


def _folder_may_load(repo: "_Repo", dirs, modules: frozenset[str]) -> bool:
    """Whether a folder of a package may hand back one of ``modules``: none
    given, one holding a module, a link anywhere in it, or a file (its
    sources and ``package.json``) spelling a module's stem."""
    del repo
    stems = [s.encode() for s in _module_stems(modules)]
    found = not dirs
    for directory in dirs:
        if any(Path(m).resolve().is_relative_to(Path(directory).resolve()) for m in modules):
            return True
        for current, directories, files in os.walk(directory):
            directories[:] = [d for d in directories if d not in {"node_modules", ".git", ".worktrees", ".claude"}]
            if any((Path(current) / d).is_symlink() for d in directories):
                found = True  # a linked folder: what it holds is not read here
                break
            for name in files:
                if (Path(current) / name).is_symlink():
                    found = True  # a linked file may be one of the modules, named otherwise
                    break
                if name != "package.json" and not name.endswith(tuple(_EXTENSIONS)):
                    continue
                try:
                    data = (Path(current) / name).read_bytes()
                except OSError:
                    found = True
                    break
                if any(stem in data for stem in stems):
                    found = True
                    break
            if found:
                break
        if found:
            break
    return found


def _uncertain_spec(repo: "_Repo", where: str, tree: Node, node: Node, depth: int = 0) -> str | None:
    """The specifier a module value that only MAY be the module was loaded
    by: the ``require``/``import`` that binds it, through ``const`` aliases;
    None when it cannot be told."""
    node = _unwrapped(node)
    if depth > 8:
        return None
    if node.type == "call_expression":
        return _only_string_argument(node)
    if node.type in ("member_expression", "subscript_expression") and _fixed_key(node) == "default":
        inner = node.child_by_field_name("object")
        return _uncertain_spec(repo, where, tree, inner, depth + 1) if inner is not None else None
    if node.type not in ("identifier", "shorthand_property_identifier"):
        return None
    holding = []
    for binder in _binders_by_name(repo, where, tree).get(_text(node), []):
        scope = _scope_of(binder)
        if binder == node or (scope is not None and scope.start_byte <= node.start_byte and node.end_byte <= scope.end_byte):
            holding.append((scope.end_byte - scope.start_byte if scope is not None else 0, binder))
    holding.sort(key=lambda pair: pair[0])
    if not holding or (len(holding) > 1 and holding[0][0] == holding[1][0]):
        return None  # no binding, or two this cannot order
    holder = holding[0][1].parent
    while holder is not None and holder.type not in ("import_statement", "variable_declarator", "program"):
        holder = holder.parent
    if holder is None or holder.type == "program":
        return None
    if holder.type == "import_statement":
        source = holder.child_by_field_name("source")
        if source is None:
            clause = next((c for c in holder.named_children if c.type == "import_require_clause"), None)
            source = clause.child_by_field_name("source") if clause is not None else None
        return _string_of(source)
    value = holder.child_by_field_name("value")
    return _uncertain_spec(repo, where, tree, value, depth + 1) if value is not None else None


def _loads_by_name(repo: "_Repo", here: str, tree: Node, modules: frozenset[str]) -> bool | None:
    """How ``here`` loads one of ``modules`` beyond what :func:`_module_values`
    follows: True for a named import of keys that are not reflective (the
    file reaches the class), None for a re-export (``export … from``), an
    ``import()`` of it or a named import of a reflective key, False for
    none of those."""
    found = False
    for statement in tree.named_children:
        if statement.type not in ("import_statement", "export_statement"):
            continue
        spec = _string_of(statement.child_by_field_name("source"))
        if spec is None or not _loads_module(repo, here, spec, modules):
            continue
        if statement.type == "export_statement":
            return None
        for clause in statement.named_children:
            if clause.type != "import_clause":
                continue
            for part in clause.named_children:
                if part.type != "named_imports":
                    continue
                for item in part.named_children:
                    imported = item.child_by_field_name("name") if item.type == "import_specifier" else None
                    if imported is None:
                        continue
                    if _text(imported).strip("'\"") in _CLASS_REFLECTIVE_KEYS:
                        return None
                    found = True
    if b"import" in tree.text:  # root-text-ok: a membership test
        for node in ts_syntax._walk(tree):
            if node.type == "call_expression":
                callee = node.child_by_field_name("function")
                if callee is not None and callee.type == "import":
                    spec = _only_string_argument(node)
                    if spec is not None and _loads_module(repo, here, spec, modules):
                        return None
    return found


#: Members (by any key, on any object) that read, replace or define an object's
#: prototype or properties, or reach Node's loader: their PRESENCE refuses a
#: file that can reach the class, whatever they are applied to.
_CLOSED_KEYS = frozenset(
    {"prototype", "__proto__", "getPrototypeOf", "setPrototypeOf", "getOwnPropertyDescriptor",
     "getOwnPropertyDescriptors", "defineProperty", "defineProperties", "__defineGetter__", "__defineSetter__",
     "__lookupGetter__", "__lookupSetter__", "Object", "Reflect", "Proxy", "mainModule", "getBuiltinModule",
     "createRequire", "Module", "_load", "_resolveFilename", "_compile"}
)
#: Names whose mere mention refuses a file that can reach the class.
_CLOSED_NAMES = frozenset({"Reflect", "Proxy", "eval", "Function", "createRequire"})
#: The members of ``Object`` that neither read nor write a prototype or a
#: property definition, nor copy: the only ones a file reaching the class may use.
_OBJECT_SAFE = frozenset(
    {"keys", "values", "entries", "freeze", "isFrozen", "seal", "isSealed", "is", "hasOwn", "fromEntries",
     "getOwnPropertyNames", "getOwnPropertySymbols", "isExtensible", "preventExtensions", "groupBy"}
)
#: What ``import.meta`` may be read for.
_IMPORT_META_SAFE = frozenset({"url", "dirname", "filename"})
_SIMPLE_ESCAPES = {"n": "\n", "t": "\t", "r": "\r", "b": "\b", "f": "\f", "v": "\v"}
_NAME_NODES = frozenset(
    {"identifier", "property_identifier", "private_property_identifier", "shorthand_property_identifier",
     "shorthand_property_identifier_pattern", "type_identifier"}
)


def _decoded_string(node: Node | None) -> str | None:
    """The value of a string literal or a template with no substitution,
    escapes decoded as JavaScript reads them (``'./\\u0061pi'`` is
    ``./api``); None for anything else."""
    if node is None or node.type not in ("string", "template_string"):
        return None
    out: list[str] = []
    for part in node.named_children:
        if part.type == "string_fragment":
            out.append(_text(part))
        elif part.type == "escape_sequence":
            decoded = _decoded_escape(_text(part))
            if decoded is None:
                return None
            out.append(decoded)
        elif part.type == "comment":
            continue
        else:
            return None  # a substitution
    return "".join(out)


def _decoded_escape(raw: str) -> str | None:
    body = raw[1:]
    if not body:
        return None
    head = body[0]
    try:
        if head == "u":
            return chr(int(body[2:-1] if body.startswith("u{") else body[1:5], 16))
        if head == "x":
            return chr(int(body[1:3], 16))
        if head.isdigit():
            return chr(int(body, 8)) if body != "0" else "\0"
    except ValueError:
        return None
    if head in "\r\n\u2028\u2029":
        return ""  # a line continuation
    return _SIMPLE_ESCAPES.get(head, head)


def _escaped_name(node: Node) -> bool:
    """Whether a name or a key is spelled with an escape (``fl\\u0061gs``,
    ``'rend\\u0065r'() {}``): what a check by its text does not read."""
    if node.type in _NAME_NODES:
        return "\\" in _text(node)
    if node.type in ("string", "template_string"):
        parent = node.parent
        keyed = parent is not None and (
            (parent.type in ("pair", "pair_pattern") and parent.child_by_field_name("key") == node)
            or (parent.type in ("method_definition", *_FIELD_NODES) and parent.child_by_field_name("name") == node)
            or (parent.type == "subscript_expression" and parent.child_by_field_name("index") == node)
        )
        return keyed and any(c.type == "escape_sequence" for c in node.named_children)
    return False


def _literal_load(repo: "_Repo", here: str, call: Node) -> bool:
    """Whether a ``require``/``import()`` call loads one string literal (or a
    template with no substitution) that names a package, or a relative file
    that resolves: what is loaded is then read from the text."""
    from flag_cleanup import ts_scope

    arguments = call.child_by_field_name("arguments")
    items = [c for c in arguments.named_children if c.type != "comment"] if arguments is not None else []
    if len(items) != 1:
        return False
    spec = _decoded_string(items[0])
    if spec is None:
        return False
    if spec.startswith((".", "/")):
        return ts_scope.resolve(here, spec, repo.scope_files().repo_dir) is not None
    return True


def _connected_file_ok(
    repo: "_Repo", here: str, tree: Node, methods: frozenset[str], members: frozenset[str], own: tuple[str, int, int]
) -> bool:
    """:func:`_connected_violation` finds nothing."""
    return _connected_violation(repo, here, tree, methods, members, own) is None


def _connected_violation(
    repo: "_Repo", here: str, tree: Node, methods: frozenset[str], members: frozenset[str], own: tuple[str, int, int]
) -> Node | None:
    """The first node of a file that can reach the class that refuses it,
    None when there is none. Closed by construction: what is refused is the
    PRESENCE of a primitive that can read, replace or define a prototype or a
    property, run a method on another receiver, or load a module by a route
    this does not read, whatever it is applied to; nothing is judged by its
    operands. Refused:

    - ``eval``, ``with``, ``Function``, code from a string, ``Reflect``,
      ``Proxy``, ``createRequire``; a name or key spelled with an escape;
    - a member, key or string spelling one of :data:`_CLOSED_KEYS`
      (``prototype``, ``__proto__``, the descriptor and prototype APIs, Node's
      loader internals); ``Object`` but as the object of a member in
      :data:`_OBJECT_SAFE`, compared or ``instanceof``'s right operand;
    - any computed key (``{ [k]: v }``, ``['render']() {}``), any computed
      member (``a[k]``) but by a number or a plain string, which is then read
      as that member;
    - ``extends``; ``new.target`` but compared; ``import.meta`` but its
      ``url``/``dirname``/``filename``;
    - ``require`` but called with one literal specifier that names a package
      or resolves (:func:`_literal_load`), ``import()`` likewise, ``module``
      but as ``module.exports``;
    - a member named like one of the ``methods`` but as a callee (read,
      held, destructured); a field of any other class named like one of the
      ``members``;
    - ``.constructor`` but as ``x.constructor.name`` or compared;
      ``.call``/``.apply``/``.bind`` but on a function written there or a
      member whose fixed name is none of the ``methods``;
    - any copy or path write (:func:`_bulk_copy`), but a path setter called
      as a method (``o.update(…)``) whose name is none of the ``members``: an
      instance has no such function to run."""
    if _rebinds_by_reflection(tree):
        return tree
    bare_members = {m.lstrip("#") for m in members}
    for node in ts_syntax._walk(tree):
        kind = node.type
        if _escaped_name(node):
            return node
        if kind in ("string", "template_string") and _decoded_string(node) in ("prototype", "__proto__"):
            return node
        if kind in ("computed_property_name", "class_heritage"):
            return node
        if kind == "meta_property":
            if _text(node).replace(" ", "") == "new.target":
                if not _compared(node):
                    return node
                continue
            parent = node.parent
            if not (parent is not None and parent.type == "member_expression" and _fixed_key(parent) in _IMPORT_META_SAFE):
                return node
            continue
        if kind == "identifier" and not _in_type(node):
            name = _text(node)
            if name in _CLOSED_NAMES or _evaluates_code(node):
                return node
            holder = node
            while holder.parent is not None and holder.parent.type in _SEE_THROUGH:
                holder = holder.parent
            above = holder.parent
            if name == "Object":
                if above is not None and above.type in ("member_expression", "subscript_expression") and (
                    above.child_by_field_name("object") == holder
                ):
                    if _closed_key(above) not in _OBJECT_SAFE:
                        return node
                elif not (_compared(holder) or (
                    above is not None and above.type == "binary_expression"
                    and _text(above.child_by_field_name("operator")) == "instanceof"
                    and above.child_by_field_name("right") == holder
                )):
                    return node
            elif name == "require":
                if not (above is not None and above.type == "call_expression" and above.child_by_field_name("function") == holder
                        and _literal_load(repo, here, above)):
                    return node
            elif name == "module":
                if not (above is not None and above.type == "member_expression" and above.child_by_field_name("object") == holder
                        and _fixed_key(above) == "exports"):
                    return node
            continue
        if kind == "import" and node.parent is not None and node.parent.type == "call_expression":
            if not _literal_load(repo, here, node.parent):
                return node
            continue
        if kind in ("property_identifier", "shorthand_property_identifier", "shorthand_property_identifier_pattern"):
            name = _text(node)
            if name in _CLOSED_KEYS:
                return node
            if kind == "shorthand_property_identifier_pattern" and name in methods:
                return node  # `const { render } = a`
            continue
        if kind in _FIELD_NODES:
            name_node = node.child_by_field_name("name") or node.child_by_field_name("property")
            if name_node is not None and _text(name_node).lstrip("#").strip("'\"") in bare_members:
                body = node.parent
                # The class's own fields are judged with it (`_class_member_named`).
                cls = body.parent if body is not None else None
                if cls is None or (here, cls.start_byte, cls.end_byte) != own:
                    return node
            continue
        if kind == "pair_pattern":
            key_node = node.child_by_field_name("key")
            key = _static_key(key_node) if key_node is not None and key_node.type != "computed_property_name" else None
            if key is None or key in methods or key in _CLOSED_KEYS:
                return node  # `const { render: r } = a`
            continue
        if kind in ("member_expression", "subscript_expression"):
            key = _closed_key(node)
            if key is None:
                return node  # `a[k]`, read, written, called or deleted
            if key in _CLOSED_KEYS:
                return node
            holder = node
            while holder.parent is not None and holder.parent.type in _SEE_THROUGH:
                holder = holder.parent
            above = holder.parent
            called = above is not None and above.type == "call_expression" and above.child_by_field_name("function") == holder
            if key in methods and not called and not _member_written(node):
                return node  # `a.render` held, handed on or installed elsewhere
            if key == "constructor" and not _member_written(node):
                if not (
                    _compared(holder)
                    or (above is not None and above.type == "member_expression" and above.child_by_field_name("object") == holder
                        and _fixed_key(above) == "name" and not _member_written(above))
                ):
                    return node
            obj = node.child_by_field_name("object")
            if key in _RECEIVER_BINDERS and called:
                function = _unwrapped(obj) if obj is not None else None
                if function is None:
                    return node
                if function.type in ("function_expression", "function", "arrow_function"):
                    continue
                if function.type == "member_expression" and (inner := _fixed_key(function)) is not None and inner not in methods:
                    continue
                return node
            if kind == "member_expression":
                continue
        if kind in _COPY_NODES:
            if _evaluates_code(node):
                return node
            if kind == "call_expression":
                callee = node.child_by_field_name("function")
                receiver = callee.child_by_field_name("object") if callee is not None and callee.type == "member_expression" else None
                name = _fixed_key(callee) if receiver is not None else None
                if name in _PATH_SETTERS and name not in members and _text(receiver) not in _UTILITY_RECEIVERS:
                    continue  # `o.update(…)`: an instance has no such method to run
            if _bulk_copy(node, any_value=True) is not None:
                return node
    return None


def _closed_key(member: Node) -> str | None:
    """The key a member expression reads by: its property, or a subscript's
    number or plain string (escapes refuse elsewhere); None for any other."""
    if member.type == "member_expression":
        prop = member.child_by_field_name("property")
        return _text(prop) if prop is not None and prop.type in ("property_identifier", "private_property_identifier") else None
    index = _unwrapped(member.child_by_field_name("index") or member)
    if index.type == "number":
        return _text(index)
    return _decoded_string(index)


def _prototype_defined_anywhere(repo: "_Repo", names: frozenset[str] = frozenset()) -> bool:
    """Whether any scanned source may install an accessor an instance can
    inherit, reach the module registry, or name a member in a way no text
    check reads (:func:`_repo_wide_violation`). ``names`` are the class's
    members, the member, the names it is read through and the accessors: a
    define by a literal key among them (or :data:`_LITERAL_KEY_CLOSED`) is
    judged like a computed one. Kept per run, with where the first one is
    (``repo._prototype_defined_at[names]``)."""
    cache = repo.__dict__.setdefault("_prototype_defined_anywhere", {})
    if names in cache:
        return cache[names] is not None
    closed = names | _CLOSED_KEYS | _LITERAL_KEY_CLOSED
    found = None
    handed: dict[str, set[tuple[str, int]]] = {}
    for path, tree in getattr(repo, "sources", ()):
        here = str(Path(path).resolve())
        node = _repo_wide_violation(repo, here, tree, closed, handed)
        if node is not None:
            found = (_shown(repo, here), node.start_point[0] + 1, ts_new.plain(_text(node))[:80])
            break
    for key in sorted(handed) if found is None else ():
        found = _handed_key_misuse(repo, key, frozenset(handed[key]))
        if found is not None:
            break
    cache[names] = found
    repo.__dict__.setdefault("_prototype_defined_at", {})[names] = found
    return found is not None


#: The define primitives, judged by their descriptors (:func:`_judged_define`).
_DEFINE_NAMES = frozenset(
    {"defineProperty", "defineProperties", "__defineGetter__", "__defineSetter__", "__lookupGetter__", "__lookupSetter__", "setPrototypeOf"}
)
#: The define primitives no descriptor makes safe.
_NEVER_DEFINES = frozenset({"__defineGetter__", "__defineSetter__", "__lookupGetter__", "__lookupSetter__", "setPrototypeOf"})
#: The names of the global object.
_GLOBAL_NAMES = frozenset({"globalThis", "global", "window", "self"})
#: Members of Node's module system that reach every loaded module's exports.
_REGISTRY_KEYS = {"require": frozenset({"cache", "main"}), "module": frozenset({"children", "parent", "constructor"})}
#: Names of the module system's internals, refused as a member or a
#: destructured key on any object (``_cache`` but as ``this._cache``).
_REGISTRY_NAMES = frozenset({"_load", "_resolveFilename", "_extensions", "mainModule", "moduleLoadList"})
#: The members of ``process`` a scanned source may read, by a fixed name and
#: no other way: none reaches the module registry (``mainModule``), a native
#: binding (``binding``, ``_linkedBinding``, ``dlopen``) or a built-in by name
#: (``getBuiltinModule``).
_PROCESS_MEMBERS = frozenset({
    "env", "argv", "argv0", "execArgv", "execPath", "cwd", "chdir", "exit", "exitCode", "platform", "arch",
    "version", "versions", "release", "pid", "ppid", "title", "uptime", "hrtime", "memoryUsage", "cpuUsage",
    "resourceUsage", "nextTick", "emitWarning", "on", "once", "off", "removeListener", "removeAllListeners",
    "send", "stdout", "stderr", "stdin", "umask", "config", "features", "kill", "abort",
})
#: Members of ``process`` that return ``process`` when called.
_PROCESS_CHAINERS = frozenset({"on", "once", "off", "removeListener", "removeAllListeners"})
_COMPARISONS = frozenset({"===", "!==", "==", "!="})
#: Keys a define by a literal key may never use with an accessor, besides
#: :data:`_CLOSED_KEYS` and the class's own names.
_LITERAL_KEY_CLOSED = frozenset({"__proto__", "prototype", "constructor", "then"})
#: Every own property name of ``Object``, ``Function``, ``Function.prototype``,
#: ``Reflect`` and ``Object.prototype`` (Node 22, ``Object.getOwnPropertyNames``):
#: what ``x.constructor.<name>`` may reach when ``x.constructor`` is one of them.
_BUILTIN_OWN_NAMES = frozenset(
    {"__defineGetter__", "__defineSetter__", "__lookupGetter__", "__lookupSetter__", "__proto__", "apply",
     "arguments", "assign", "bind", "call", "caller", "construct", "constructor", "create", "defineProperties",
     "defineProperty", "deleteProperty", "entries", "freeze", "fromEntries", "get", "getOwnPropertyDescriptor",
     "getOwnPropertyDescriptors", "getOwnPropertyNames", "getOwnPropertySymbols", "getPrototypeOf", "groupBy",
     "has", "hasOwn", "hasOwnProperty", "is", "isExtensible", "isFrozen", "isPrototypeOf", "isSealed", "keys",
     "length", "name", "ownKeys", "preventExtensions", "propertyIsEnumerable", "prototype", "seal", "set",
     "setPrototypeOf", "toLocaleString", "toString", "valueOf", "values"}
)
#: The keys of a descriptor that defines a value, never an accessor.
_DATA_DESCRIPTOR_KEYS = frozenset({"value", "writable", "enumerable", "configurable"})
_UNICODE_NAME_ESCAPE = re.compile(r"\\u\{([0-9a-fA-F]+)\}|\\u([0-9a-fA-F]{4})")
_REPO_WIDE_NAMES = frozenset(
    {"identifier", "property_identifier", "shorthand_property_identifier", "shorthand_property_identifier_pattern", "string", "template_string"}
)


def _decoded_name(node: Node) -> str:
    """A name as JavaScript reads it, ``\\u`` escapes decoded (``Obj\\u0065ct``)."""
    text = _text(node)
    if "\\" not in text:
        return text
    return _UNICODE_NAME_ESCAPE.sub(lambda m: chr(int(m.group(1) or m.group(2), 16)), text)


def _member_key(member: Node) -> str | None:
    """:func:`_closed_key`, a property's escapes decoded."""
    if member.type == "member_expression":
        prop = member.child_by_field_name("property")
        return _decoded_name(prop) if prop is not None and prop.type in ("property_identifier", "private_property_identifier") else None
    return _closed_key(member)


def _class_binding_name(cls: Node) -> str | None:
    """The name a class is bound to in its file: a declaration's, or the
    ``const``/``let``/``var`` holding a class expression."""
    if cls.type == "class_declaration":
        name = cls.child_by_field_name("name")
        return _text(name) if name is not None else None
    parent = cls.parent
    while parent is not None and parent.type in _SEE_THROUGH:
        parent = parent.parent
    if parent is not None and parent.type == "variable_declarator":
        name = parent.child_by_field_name("name")
        return _text(name) if name is not None and name.type == "identifier" else None
    return None


def _exports_target(left: Node | None) -> bool:
    """``module.exports``, ``module.exports.X`` or ``exports.X``."""
    text = _text(left).replace(" ", "") if left is not None else ""
    return text == "module.exports" or text.startswith(("module.exports.", "module.exports[", "exports.", "exports["))


def _class_exported(tree: Node, cls: Node, name: str | None) -> bool:
    """Whether the class leaves its file through a CommonJS or ES export:
    it sits in an ``export`` statement or the value of an assignment to
    ``module.exports``/``exports.X``, or its name is exported (``export {
    Api }``, ``export default Api``) or is in the value of such an
    assignment (``module.exports = { Api }``)."""
    current = cls.parent
    while current is not None:
        if current.type == "export_statement":
            return True
        if current.type == "assignment_expression" and _exports_target(current.child_by_field_name("left")):
            return True
        current = current.parent
    if name is None:
        return False
    for node in ts_syntax._walk(tree):
        if node.type == "export_statement":
            if any(n.type in ("identifier", "shorthand_property_identifier") and _text(n) == name for n in ts_syntax._walk(node)):
                return True
        elif node.type == "assignment_expression" and _exports_target(node.child_by_field_name("left")):
            right = node.child_by_field_name("right")
            if right is not None and any(
                n.type in ("identifier", "shorthand_property_identifier") and _text(n) == name for n in ts_syntax._walk(right)
            ):
                return True
    return False


def _classic_script_global(repo: "_Repo", path: str, tree: Node, cls: Node) -> bool:
    """Whether the class may be reached as a global of a classic script: it
    has no CommonJS or ES export (a top-level class of a script loaded by a
    ``<script>`` tag is a global binding), or its name is a free identifier
    of another scanned source at a mention no binding's scope covers
    (``Api.prototype.render.call(…)`` with no import, a parameter of that
    name elsewhere in the file notwithstanding). Kept per run."""

    name = _class_binding_name(cls)
    if not _class_exported(tree, cls, name):
        return True
    if name is None:
        return False
    cache = repo.__dict__.setdefault("_classic_script_global", {})
    here = str(Path(path).resolve())
    key = (here, name)
    if key in cache:
        return cache[key]
    found = False
    for other, source in getattr(repo, "sources", ()):
        if str(Path(other).resolve()) == here or name.encode() not in source.text:  # root-text-ok: a membership test
            continue
        if any(
            n.type in ("identifier", "shorthand_property_identifier") and _text(n) == name and _free_at(n, name)
            for n in ts_syntax._walk(source)
        ):
            found = True  # a mention no binding around it covers: the global
            break
    cache[key] = found
    return found


def _repo_wide_violation(
    repo: "_Repo", here: str, tree: Node, closed: frozenset[str], handed: dict[str, set[tuple[str, int]]] | None = None
) -> Node | None:
    """The first of :func:`_repo_wide_violations`, or None."""
    return next(_repo_wide_violations(repo, here, tree, closed, handed), None)


def _repo_wide_violations(
    repo: "_Repo", here: str, tree: Node, closed: frozenset[str], handed: dict[str, set[tuple[str, int]]] | None = None
):
    """Every node of a file the this-member rule refuses for, wherever the
    file is. The rule is closed: it lists what may appear, not
    what is harmful.

    - Any define primitive (``defineProperty``, ``defineProperties``,
      ``__defineGetter__``/``__defineSetter__``, ``__lookupGetter__``/
      ``__lookupSetter__``, ``setPrototypeOf``, ``Object.create`` with a
      second argument), its name spelled any way, called or not, on any
      object. Only these pass: a call whose every key is a literal string
      (escapes decoded) outside ``closed``, with any descriptor, or else a
      descriptor that can only define a value (:func:`_value_descriptor`:
      an object literal with an OWN ``value`` makes JavaScript throw when an
      inherited ``get``/``set`` would turn it into an accessor);
      ``setPrototypeOf`` of a function or class declaration
      (:func:`_judged_set_prototype`); the name as a pair's key or a
      method's name in a literal, which defines nothing. The ``__…__`` APIs
      always count.
    - ``Object`` or ``Reflect`` (also as a member of the global object)
      other than as the object of a fixed-name member, called, constructed,
      compared, under ``typeof``, or ``Object`` handed to a function of a
      package from outside the checkout (:func:`_package_callee`); a
      computed member of either, of ``require``, ``module``, ``process`` or
      the global object.
    - ``.constructor`` other than read for its ``.name``, compared, held by
      a ``const`` only read (:func:`constructor_runs`), or followed by a
      fixed name no built-in it may be has (:data:`_BUILTIN_OWN_NAMES`).
    - The module registry: ``require.cache`` (but ``Object.keys(require.cache)``
      and ``delete require.cache[k]``), ``require.main`` (but compared to
      ``module``), ``module.children``, ``module.parent``,
      ``module.constructor``; a member or destructured key named
      ``_load``, ``_resolveFilename``, ``_extensions``, ``mainModule`` or
      ``moduleLoadList`` on any object, or ``_cache`` but as
      ``this._cache``.
    - ``process`` (the global, ``globalThis.process``, a load of the
      built-in) other than as :func:`_process_mention_ok` allows; the
      global object other than as the object of a member or under
      ``typeof`` (:func:`_global_mention_ok`).
    - In a file that is not strict, the ``this`` of a plain function, or a
      name bound to it there, returned, destructured, indexed by anything
      but a number or read for a member a global reaches the loader or code
      by (:func:`_global_this_ok`).
    - A loader handed a relative specifier that resolves to no file of the
      checkout, or to one that is neither JSON nor a source passing these
      checks itself (:func:`_relative_load_ok`).
    - Code run from a string (:func:`_evaluates_code`), and a name or key
      spelled with an escape (:func:`_escaped_name`)."""
    from flag_cleanup import ts_scope

    escapes = b"\\" in tree.text  # root-text-ok: a prefilter
    bindings_of: dict[str, list[Node]] = {}

    def free(mention: Node, name: str) -> bool:
        if name not in bindings_of:
            bindings_of[name] = ts_scope.bindings(tree, name)
        return _free_at(mention, name, bindings_of[name])

    keys_of_cache: Node | None = None
    computed_load = False
    aliases = _object_prototype_aliases(tree)
    sloppy_file = not _strict_program(tree)
    for node in ts_syntax._walk(tree):
        kind = node.type
        if kind == "this" and sloppy_file and (function := _sloppy_function(node)) is not None and not _global_this_ok(node, function):
            yield node  # `(function () { return this; })()`, `const { process: p } = this`
            continue
        if (
            kind in _SPECIFIER_NODES and repo is not None and _relative_specifier(_decoded_string(node))
            and _loader_specifier(node) and not _relative_load_ok(repo, here, node, closed)
        ):
            yield node  # `require('./gen.js')` of a file the checkout does not hold
            continue
        if (
            kind in _SPECIFIER_NODES and repo is not None and (spec := _decoded_string(node))
            and spec.startswith("#") and _loader_specifier(node) and not _imports_load_ok(repo, here, spec, closed)
        ):
            yield node  # `import '#impl'`: the package's `imports` entry, judged by its source
            continue
        if (
            kind in _SPECIFIER_NODES and repo is not None and (spec := _decoded_string(node))
            and not _relative_specifier(spec) and not spec.startswith("#") and _loader_specifier(node)
            and not _bare_load_ok(repo, here, spec)
        ):
            yield node  # `require('own-name/impl')`, a `paths` alias
            continue
        if (
            kind in _SPECIFIER_NODES and repo is not None and (spec := _decoded_string(node))
            and not _relative_specifier(spec) and _loader_specifier(node)
            and not _checkout_package_load_ok(repo, here, spec, closed)
        ):
            yield node  # `require('@acme/pkg')`: a package of the repository, judged by its source
            continue
        if kind == "arguments":
            passed = next((i for i in node.named_children if _is_object_prototype(i, aliases)), None)
            if passed is not None and not _read_only_object_static(node.parent) and not _judged_define_call(node.parent):
                yield passed  # `define(Object.prototype, k, d)`: a dependency may define on it
                continue
        if kind == "call_expression":
            callee = node.child_by_field_name("function")
            if callee is not None and callee.type == "import" and not _plain_import_argument(node):
                yield node  # `import('data:…')`, a template, a concatenation, a name
                continue
            if callee is not None and callee.type == "identifier" and _text(callee) == "require" and not _one_string_argument(node):
                computed_load = True
        if (
            kind in ("string", "template_string")
            and (base := _builtin_base(_decoded_string(node))) is not None
            and _load_position(node)
            and not _builtin_load_ok(repo, here, node, base, closed)
        ):
            yield node  # `require('inspector')`, `require('vm')` run in this context, `import … from 'node:module'`
            continue
        if kind == "identifier" and _text(node) == "require" and _require_made_here(node):
            continue  # `const require = createRequire(import.meta.url)`: each use is judged as `require`'s
        if kind in ("identifier", "shorthand_property_identifier") and _text(node) in ("require", "module") and not _in_type(node):
            key = _handed_require_key(node)
            if (
                key is not None and handed is not None and _handed_into_pattern(repo, here, node, key)
                and (classes := _handed_classes(repo, here, node, key, fields=False)) is not None
            ):
                handed.setdefault(key, set()).update(classes)  # `new M({ loadFrom: require })` into `({ loadFrom })`: judged where the key is read
            elif key is not None or not _loader_use_inert(node):
                yield node
                continue
            if _text(node) == "require" and _registry_keys_use(node):
                keys_of_cache = node
        if kind in ("identifier", "shorthand_property_identifier") and not _in_type(node):
            spelled = _text(node)
            if spelled == "process" and free(node, spelled) and not _process_mention_ok(node):
                yield node  # `const { mainModule } = process`, `process.binding(…)`, `f(process)`
                continue
            if spelled in _GLOBAL_NAMES and free(node, spelled) and not _global_mention_ok(node):
                yield node  # `const { process: p } = globalThis`, `f(globalThis)`
                continue
        if kind == "shorthand_property_identifier_pattern" and _decoded_name(node) in _REGISTRY_PATTERN_NAMES:
            yield node  # `const { mainModule } = …`
            continue
        if kind == "pair_pattern":
            key = node.child_by_field_name("key")
            if key is not None and key.type != "computed_property_name" and (
                _decoded_string(key) if key.type == "string" else _decoded_name(key)
            ) in _REGISTRY_PATTERN_NAMES:
                yield node  # `const { _load: load } = …`
                continue
        if escapes and _escaped_name(node):
            yield node
            continue
        if kind in _COPY_NODES and _evaluates_code(node):
            yield node
            continue
        if kind in _REPO_WIDE_NAMES:
            name = _decoded_string(node) if kind in ("string", "template_string") else _decoded_name(node)
            if name in _DEFINE_NAMES and not _defines_nothing(node) and not _judged_define(node, name, closed):
                yield node
                continue
            if kind == "identifier" and name in ("Object", "Reflect") and not _in_type(node) and not _plain_object_use(repo, here, node):
                yield node
                continue
        if kind in ("member_expression", "subscript_expression"):
            key = _member_key(node)
            obj = node.child_by_field_name("object")
            obj = _unwrapped(obj) if obj is not None else None
            holder = _decoded_name(obj) if obj is not None and obj.type == "identifier" else None
            if holder is not None and holder in _GLOBAL_NAMES and not free(obj, holder):
                holder = None  # a local of that name
            if key is None and holder in ("Object", "Reflect", "require", "module", "process", *_GLOBAL_NAMES):
                yield node
                continue
            if key in ("Object", "Reflect") and holder in _GLOBAL_NAMES and not _plain_object_use(repo, here, node):
                yield node
                continue
            if key == "constructor" and not _constructor_named_or_compared(node):
                yield node
                continue
            if key in _REGISTRY_NAMES or (key == "_cache" and (obj is None or obj.type != "this")) or (
                holder in _REGISTRY_KEYS and key in _REGISTRY_KEYS[holder] and not _registry_inert(node, holder, key)
            ):
                yield node
                continue
            if key == "process" and holder in _GLOBAL_NAMES and not _process_mention_ok(node):
                yield node  # `globalThis.process.binding(…)`
                continue
            if key == "create" and holder == "Object" and not _judged_create(node, closed):
                yield node
                continue
    if keys_of_cache is not None and computed_load:
        yield keys_of_cache  # the keys handed to a loader that takes any name


#: Node's built-in modules loadable without the ``node:`` scheme (Node 22's
#: ``require('module').builtinModules``); with the scheme, any name is one.
_BARE_BUILTINS = frozenset({
    "_http_agent", "_http_client", "_http_common", "_http_incoming", "_http_outgoing", "_http_server",
    "_stream_duplex", "_stream_passthrough", "_stream_readable", "_stream_transform", "_stream_wrap",
    "_stream_writable", "_tls_common", "_tls_wrap", "assert", "assert/strict", "async_hooks", "buffer",
    "child_process", "cluster", "console", "constants", "crypto", "dgram", "diagnostics_channel", "dns",
    "dns/promises", "domain", "events", "fs", "fs/promises", "http", "http2", "https", "inspector",
    "inspector/promises", "module", "net", "os", "path", "path/posix", "path/win32", "perf_hooks", "process",
    "punycode", "querystring", "readline", "readline/promises", "repl", "stream", "stream/consumers",
    "stream/promises", "stream/web", "string_decoder", "sys", "timers", "timers/promises", "tls",
    "trace_events", "tty", "url", "util", "util/types", "v8", "vm", "wasi", "worker_threads", "zlib",
})
#: Built-ins that cannot run text as code in this realm or reach the module
#: registry; their subpaths (``fs/promises``) too. ``vm``, ``module`` and
#: ``v8`` are judged by their own rules; any other built-in refuses
#: (``inspector`` evaluates code, ``repl`` too).
_SAFE_BUILTINS = frozenset({
    "fs", "path", "os", "crypto", "url", "util", "events", "stream", "http", "https", "http2", "net", "tls",
    "dns", "zlib", "buffer", "string_decoder", "querystring", "assert", "timers", "perf_hooks", "child_process",
    "worker_threads", "readline", "async_hooks", "diagnostics_channel", "punycode", "constants", "tty",
    "cluster", "dgram", "process",
})


def _builtin_base(spec: str | None) -> str | None:
    """The built-in a specifier names, without ``node:``; None for any
    other specifier."""
    if spec is None:
        return None
    if spec.startswith("node:"):
        return spec[len("node:"):]
    return spec if spec in _BARE_BUILTINS else None


def _builtin_load_ok(repo: "_Repo", here: str, spec: Node, base: str, closed: frozenset[str]) -> bool:
    """Whether a load of a built-in passes: one of :data:`_SAFE_BUILTINS`
    (or a subpath of one), ``vm`` under :func:`_vm_load_ok`, ``module``
    under :func:`_create_require_only`, ``v8`` without
    ``setFlagsFromString`` (:func:`_module_members_ok`), ``process`` under
    :func:`_process_load_ok`."""
    if base == "vm":
        return _vm_load_ok(repo, here, spec, closed)
    if base == "module":
        return _create_require_only(spec)
    if base == "v8":
        return _module_members_ok(spec, frozenset({"setFlagsFromString"}))
    if base == "process":
        return _process_load_ok(spec)
    return base.split("/")[0] in _SAFE_BUILTINS


def _module_members_ok(spec: Node, denied: frozenset[str]) -> bool:
    """Whether a load only ever takes members of the module by fixed names
    outside ``denied``: bound whole once and every use ``m.name``; a named
    import or a destructuring with no rest; ``require(…).name``; a load for
    its effect alone."""
    from flag_cleanup import ts_scope

    top = _load_top(spec)
    parent = top.parent
    binding = _module_binding(spec)
    if binding is not None:
        root = spec
        while root.parent is not None:
            root = root.parent
        name = _text(binding)
        uses = _references(root, name, binding) if len(ts_scope.bindings(root, name)) == 1 else None
        return uses is not None and all(
            (member := use.parent) is not None and member.type == "member_expression"
            and member.child_by_field_name("object") == use
            and (key := _member_key(member)) is not None and key not in denied
            for use in uses
        )
    if parent is not None and parent.type == "import_statement":
        clause = next((c for c in parent.named_children if c.type == "import_clause"), None)
        if clause is None:
            return True  # `import 'v8'`
        parts = [c for c in clause.named_children if c.type != "comment"]
        return len(parts) == 1 and parts[0].type == "named_imports" and all(
            _text(i.child_by_field_name("name")) not in denied for i in parts[0].named_children if i.type == "import_specifier"
        )
    if parent is None or parent.type != "arguments":
        return False
    call = parent.parent
    above = call.parent if call is not None else None
    if above is None:
        return False
    if above.type == "expression_statement":
        return True
    if above.type == "member_expression" and above.child_by_field_name("object") == call:
        return (key := _member_key(above)) is not None and key not in denied
    pattern = above.child_by_field_name("name") if above.type == "variable_declarator" else None
    if pattern is None or pattern.type != "object_pattern" or above.child_by_field_name("value") != call:
        return False
    for entry in (c for c in pattern.named_children if c.type != "comment"):
        if entry.type == "shorthand_property_identifier_pattern":
            if _text(entry) in denied:
                return False
        elif entry.type == "pair_pattern":
            key = entry.child_by_field_name("key")
            if key is None or key.type == "computed_property_name" or _decoded_name(key) in denied:
                return False
        else:
            return False
    return True


#: ``Object`` statics that only read what they are handed.
_READ_ONLY_OBJECT_STATICS = frozenset(
    {"getOwnPropertyNames", "getOwnPropertySymbols", "getOwnPropertyDescriptor", "getOwnPropertyDescriptors", "keys",
     "values", "entries", "hasOwn", "isFrozen", "isSealed", "isExtensible", "getPrototypeOf"}
)


def _is_object_prototype(node: Node, aliases: set[str]) -> bool:
    """``Object.prototype``, a name a file binds to it, or ``getPrototypeOf``
    of an object literal or of either."""
    node = _unwrapped(node)
    if node.type == "member_expression":
        obj = node.child_by_field_name("object")
        return _member_key(node) == "prototype" and obj is not None and obj.type == "identifier" and _decoded_name(obj) == "Object"
    if node.type == "call_expression":
        callee = node.child_by_field_name("function")
        items = _call_items_of(node)
        return (
            callee is not None
            and callee.type == "member_expression"
            and _member_key(callee) == "getPrototypeOf"
            and len(items) == 1
            and (_unwrapped(items[0]).type == "object" or _is_object_prototype(items[0], aliases))
        )
    return node.type == "identifier" and _text(node) in aliases


def _object_prototype_aliases(tree: Node) -> set[str]:
    """The names a file binds to ``Object.prototype`` (:func:`_is_object_prototype`),
    through any chain of them."""
    text = tree.text  # root-text-ok: a prefilter, no offsets taken
    if b"prototype" not in text and b"getPrototypeOf" not in text:
        return set()
    declarators = [n for n in ts_syntax._walk(tree) if n.type == "variable_declarator"]
    aliases: set[str] = set()
    while True:
        more = {
            _text(name) for d in declarators
            if (name := d.child_by_field_name("name")) is not None and name.type == "identifier"
            and (value := d.child_by_field_name("value")) is not None and _is_object_prototype(value, aliases)
        } - aliases
        if not more:
            return aliases
        aliases |= more


def _read_only_object_static(call: Node | None) -> bool:
    """``Object.getOwnPropertyNames(…)`` and the other statics that read only."""
    callee = call.child_by_field_name("function") if call is not None and call.type == "call_expression" else None
    obj = callee.child_by_field_name("object") if callee is not None and callee.type == "member_expression" else None
    return (
        obj is not None and obj.type == "identifier" and _decoded_name(obj) == "Object"
        and _member_key(callee) in _READ_ONLY_OBJECT_STATICS
    )


def _judged_define_call(call: Node | None) -> bool:
    """``Object.defineProperty``/``defineProperties``/``create`` and
    ``Reflect.defineProperty``: primitives judged by their key and
    descriptor wherever they are called (:func:`_judged_define`)."""
    callee = call.child_by_field_name("function") if call is not None and call.type == "call_expression" else None
    obj = callee.child_by_field_name("object") if callee is not None and callee.type == "member_expression" else None
    if obj is None or obj.type != "identifier":
        return False
    holder, key = _decoded_name(obj), _member_key(callee)
    return (holder == "Object" and key in ("defineProperty", "defineProperties", "create")) or (
        holder == "Reflect" and key == "defineProperty"
    )


def _handed_require_key(name: Node) -> str | None:
    """The key ``require`` is handed under as an object literal's value:
    ``{ loadFrom: require }`` (a plain key) or ``{ require }``, the literal
    itself a call's or ``new``'s argument as written (never bound, spread or
    returned, so nothing reads its values without naming the key); None for
    any other mention."""
    parent = name.parent
    if parent is None or _text(name) != "require":
        return None
    literal = parent if name.type == "shorthand_property_identifier" else parent.parent
    if literal is None or literal.type != "object" or literal.parent is None or literal.parent.type != "arguments":
        return None
    if name.type == "shorthand_property_identifier":
        return "require"
    if parent.type != "pair" or parent.child_by_field_name("value") != name:
        return None
    key = parent.child_by_field_name("key")
    if key is None or key.type == "computed_property_name":
        return None
    return _decoded_string(key) if key.type == "string" else _decoded_name(key)


_REGISTRY_PATTERN_NAMES = _REGISTRY_NAMES | {"_cache"}
#: Members a plain function's ``this`` may not be read for in a file that is
#: not strict, where that ``this`` may be the global object (which has no
#: ``prototype``: a static's ``this.prototype`` reaches nothing of it).
_GLOBAL_THIS_DENIED = frozenset({
    "process", "require", "module", "global", "globalThis", "window", "self", "Function", "constructor", "eval",
    "__proto__",
})
_PLAIN_FUNCTIONS = frozenset(
    {"function_declaration", "function_expression", "function", "generator_function", "generator_function_declaration"}
)


def _use_strict(body: Node) -> bool:
    """Whether a program or function body opens with a ``'use strict'`` directive."""
    for item in body.named_children:
        if item.type == "comment":
            continue
        if item.type != "expression_statement":
            return False
        inner = [c for c in item.named_children if c.type != "comment"]
        if len(inner) != 1 or inner[0].type != "string":
            return False
        if _decoded_string(inner[0]) == "use strict":
            return True
    return False


def _strict_program(tree: Node) -> bool:
    """Whether a file is strict as a whole: a ``'use strict'`` directive, or
    an ES module (an import or export statement)."""
    return _use_strict(tree) or any(c.type in ("import_statement", "export_statement") for c in tree.named_children)


def _sloppy_function(node: Node) -> Node | None:
    """The plain function (declaration or expression, not an arrow, a method
    or anything in a class) whose ``this`` the ``this`` at ``node`` is, when
    no ``'use strict'`` in it or a function around it makes it strict; None
    otherwise. Called plainly, such a function's ``this`` is the global
    object."""
    found = None
    current = node.parent
    while current is not None:
        if current.type in ("class_body", "method_definition"):
            return None
        if current.type in _PLAIN_FUNCTIONS:
            body = current.child_by_field_name("body")
            if body is not None and _use_strict(body):
                return None
            if found is None:
                found = current
        current = current.parent
    return found


def _global_this_ok(mention: Node, function: Node, depth: int = 0) -> bool:
    """Whether a possibly global ``this`` (or a name bound to it in
    ``function``, followed through further such names) is used but to be
    returned (``return this``, ``() => this``), destructured, read for a
    member of :data:`_GLOBAL_THIS_DENIED`, or indexed by anything but a
    number or, when ``function`` is a key's value in an object literal (a
    method by assignment), one of its own parameters. Handed on
    (``helper.call(this, …)``, ``fn(this)``) passes: a template engine's
    context is handed so."""
    node = mention
    parent = node.parent
    while parent is not None and parent.type in _SEE_THROUGH:
        node, parent = parent, parent.parent
    if parent is None:
        return True
    if parent.type == "return_statement" or (parent.type == "arrow_function" and parent.child_by_field_name("body") == node):
        return False
    if parent.type == "member_expression" and parent.child_by_field_name("object") == node:
        return _member_key(parent) not in _GLOBAL_THIS_DENIED
    if parent.type == "subscript_expression" and parent.child_by_field_name("object") == node:
        index = parent.child_by_field_name("index")
        index = _unwrapped(index) if index is not None else None
        if index is None:
            return False
        if index.type == "number":
            return True
        return (
            index.type == "identifier" and function.parent is not None and function.parent.type == "pair"
            and function.parent.child_by_field_name("value") == function
            and function.parent.parent is not None and function.parent.parent.type == "object"
            and _innermost_function(index) == function and _enclosing_parameter(index)
        )  # `extend({ get: function (name) { return this[name]; } })`
    if parent.type == "variable_declarator" and parent.child_by_field_name("value") == node:
        target = parent.child_by_field_name("name")
    elif parent.type == "assignment_expression" and parent.child_by_field_name("right") == node:
        target = parent.child_by_field_name("left")
    else:
        return True
    if target is None or target.type in ("object_pattern", "array_pattern"):
        return False  # `const { process: p } = this`
    if target.type != "identifier":
        return True
    if depth >= 3:
        return False
    name = _text(target)
    return all(
        _global_this_ok(use, function, depth + 1)
        for use in ts_syntax._walk(function)
        if use.type == "identifier" and _text(use) == name and use != target
    )


def _innermost_function(node: Node) -> Node | None:
    current = node.parent
    while current is not None and current.type not in _FUNCTION_NODES:
        current = current.parent
    return current


_SPECIFIER_NODES = frozenset({"string", "template_string"})  # `./x` or `\`./x\``: a loader reads both


def _relative_specifier(spec: str | None) -> bool:
    return spec is not None and (spec.startswith(("./", "../")) or spec in (".", ".."))


def _loader_specifier(string: Node) -> bool:
    """Whether a string is what a loader is handed: an import or re-export
    source (not ``import type``), ``import x = require(…)``, or the first
    argument of ``require(…)``, ``module.require(…)``, ``import(…)`` or a
    name bound to ``createRequire(…)``."""
    top = _load_top(string)
    parent = top.parent
    if parent is None:
        return False
    if parent.type in ("import_statement", "export_statement"):
        return parent.child_by_field_name("source") == top and not _text(parent).startswith(("import type", "export type"))
    if parent.type == "import_require_clause":
        return True
    if parent.type != "arguments":
        return False
    call = parent.parent
    if call is None or call.type != "call_expression" or _call_items_of(call)[:1] != [top]:
        return False
    callee = call.child_by_field_name("function")
    callee = _unwrapped(callee) if callee is not None else None
    if callee is None:
        return False
    if callee.type == "import":
        return True
    if callee.type == "member_expression":
        return _text(callee) == "module.require"
    return callee.type == "identifier" and (_text(callee) == "require" or _holds_created_require(callee))


def _holds_created_require(name: Node) -> bool:
    """Whether a name is bound to ``createRequire(…)``."""
    from flag_cleanup import ts_scope

    root = name
    while root.parent is not None:
        root = root.parent
    for binder in ts_scope.bindings(root, _text(name)):
        above = binder.parent
        value = above.child_by_field_name("value") if above is not None and above.type == "variable_declarator" else None
        value = _unwrapped(value) if value is not None else None
        callee = value.child_by_field_name("function") if value is not None and value.type == "call_expression" else None
        if callee is not None and _text(callee).endswith("createRequire"):
            return True
    return False


_NODE_FILE_SUFFIXES = (".js", ".json", ".node")  # what `require` appends, in its order
_DECLARATION_SUFFIXES = (".d.ts", ".d.mts", ".d.cts")


def _relative_target(repo: "_Repo", here: str, spec: str) -> Path | None:
    """The file a relative specifier loads from ``here``, in Node's order:
    the file itself, then ``.js``, ``.json``, ``.node`` (then the TypeScript
    suffixes a loader hook adds), then the directory's ``package.json``
    ``main`` and its ``index`` the same way. A declaration file is never
    loaded (``./types`` beside ``types.d.ts`` resolves to nothing). None when
    there is none. Kept per run."""
    cache = repo.__dict__.setdefault("_relative_targets", {})
    key = (str(Path(here).parent), spec)
    if key not in cache:
        cache[key] = _node_resolved((Path(here).parent / spec).resolve(), 0)
    return cache[key]


def _node_resolved(base: Path, depth: int) -> Path | None:
    def loadable(candidate: Path) -> bool:
        return candidate.is_file() and not candidate.name.endswith(_DECLARATION_SUFFIXES)

    suffixes = (*_NODE_FILE_SUFFIXES, *(s for s in _RESOLVE_SUFFIXES if s != ".js"))
    stems = [base]
    if base.suffix in {".js", ".mjs", ".cjs", ".jsx"}:
        stems += [base.with_suffix(suffix) for suffix in _RESOLVE_SUFFIXES]  # `./x.js` written for `x.ts`
    found = next((c for c in (*stems, *(Path(f"{base}{s}") for s in suffixes)) if loadable(c)), None)
    if found is not None or not base.is_dir():
        return found
    manifest = base / "package.json"
    if manifest.is_file() and depth < 2:
        try:
            main = json.loads(manifest.read_text(encoding="utf-8")).get("main")
        except (OSError, ValueError, AttributeError):
            return manifest  # unreadable: judged as a file nothing reads
        if isinstance(main, str) and main:
            target = _node_resolved((base / main).resolve(), depth + 1)
            if target is not None:
                return target
    return next((c for c in (base / f"index{s}" for s in suffixes) if loadable(c)), None)


def _bare_load_ok(repo: "_Repo", here: str, spec: str) -> bool:
    """Whether a non-relative loader specifier names a package outside the
    checkout as far as this can tell: not a ``#…`` import alias (the
    ``package.json`` ``imports`` field), an absolute path or ``file:`` URL,
    the name of a ``package.json`` from the file's folder up to the checkout
    (a package loading itself through its own ``exports``), or a name a
    compiler ``paths``, bundler, Jest or Babel alias may send elsewhere
    (:func:`_package_redirected`). Each would load a file of the checkout
    this does not judge."""
    if spec.startswith(("#", "/", "file:")):
        return False
    if spec.startswith("node:"):
        return True
    package = _package_name(spec)
    if package is None or package in _NODE_BUILTINS:
        return True
    cache = repo.__dict__.setdefault("_bare_loads", {})
    key = (str(Path(here).parent), package)
    if key not in cache:
        cache[key] = package not in _own_names(repo, Path(here).resolve().parent) and not _package_redirected(repo, here, package, classic=False)
    return cache[key]


def _imports_load_ok(repo: "_Repo", here: str, spec: str, closed: frozenset[str]) -> bool:
    """Whether a ``#…`` specifier loads only code that passes
    :func:`_checkout_file_ok`. Node resolves it through the ``imports`` field
    of the nearest ``package.json`` above ``here`` (the package scope), by
    the exact key: every target its conditions name (but ``types`` and
    ``typings``) is a ``./`` path of that package, each read as the file
    itself or, for a build output the checkout does not hold, the source
    ``tsc`` alone compiles it from (:func:`_package_target_source`). Refused: a name a
    compiler ``paths``, bundler, Jest or Babel alias may send elsewhere
    anywhere in the checkout (:func:`_package_redirected`), no package
    scope in the checkout, an unreadable manifest, no exact entry (a
    pattern such as ``#lib/*`` may map it), a target that names a package
    or no source, and a target among the scanned sources: what follows a
    scanned module's importers (an instance it exports, a loader handed
    in) reads relative loads only, and would not see this one."""
    cache = repo.__dict__.setdefault("_imports_loads", {})
    folder = Path(here).resolve().parent
    key = (str(folder), spec)
    if key in cache:
        return cache[key]
    cache[key] = False  # a cycle back to this load is judged by the first visit
    found = _imports_sources(repo, folder, spec)
    scanned = _scanned_paths(repo)
    ok = (
        found is not None
        and not any(str(source.resolve()) in scanned for source in found)
        and not _package_redirected(_checkout_wide(repo), here, spec, classic=False)
        and all(_checkout_file_ok(repo, source, closed) for source in found)
    )
    cache[key] = ok
    return ok


def _checkout_wide(repo: "_Repo") -> object:
    """A stand-in for ``repo`` whose root is the whole checkout, for
    :func:`_package_redirected`: a ``#…`` load may be read from a package
    outside the configured directories, and a config anywhere in the
    checkout (a root ``tsconfig.json``'s ``paths``, a Jest
    ``moduleNameMapper``) may send that name elsewhere. Kept per run."""
    from types import SimpleNamespace

    wide = repo.__dict__.get("_checkout_wide")
    if wide is None:
        wide = repo.__dict__["_checkout_wide"] = SimpleNamespace(root=str(_checkout_top(repo.root)))
    return wide


def _imports_sources(repo: "_Repo", folder: Path, spec: str) -> list[Path] | None:
    """The source files the package scope of ``folder`` maps ``#…`` ``spec``
    to (:func:`_imports_load_ok`), None when this cannot name them."""
    top = _checkout_top(repo.root)
    directory = None
    for current in (folder, *folder.parents):
        if not current.is_relative_to(top):
            return None
        if (current / "package.json").is_file():
            directory = current
            break
    if directory is None:
        return None
    manifest = _manifest(directory / "package.json")
    if not isinstance(manifest, dict):
        return None
    imports = manifest.get("imports")
    if not isinstance(imports, dict) or spec not in imports:
        return None
    leaves = _export_leaves(imports[spec])
    if leaves is None:
        return None
    found: list[Path] = []
    for target in leaves:
        if not target.startswith("./"):
            return None  # another package, or no path Node accepts
        source = _package_target_source(directory, target, top)
        if source is None:
            return None
        found.append(source)
    return found


def _checkout_package_load_ok(repo: "_Repo", here: str, spec: str, closed: frozenset[str]) -> bool:
    """Whether a bare specifier that names a package of the checkout (by its
    name, through a ``file:``/``link:``/``workspace:`` dependency, or through
    a ``node_modules`` link into the checkout) loads only code that passes
    :func:`_checkout_file_ok`. A package from outside the checkout counts as
    installed, as before; one whose source for the specifier cannot be found
    (:func:`_checkout_package_sources`) refuses."""
    if spec.startswith(("node:", "#", "/", "file:")):
        return True  # a built-in, or :func:`_bare_load_ok`'s to judge
    package = _package_name(spec)
    if package is None or package in _NODE_BUILTINS:
        return True
    sources = _checkout_package_sources(repo, here, spec, package)
    return sources is not None and all(_checkout_file_ok(repo, source, closed) for source in sources)


def _checkout_package_sources(repo: "_Repo", here: str, spec: str, package: str) -> list[Path] | None:
    """The source files of the checkout bare ``spec`` may load from ``here``:
    ``[]`` when it names no package of the checkout, None when one it names
    has no source this can find.

    The packages are every one :func:`ts_workspace.reach` attributes the
    specifier to (by name, or by a dependency that installs a package of the
    checkout under it), and the target of the nearest ``node_modules/<name>``
    above ``here`` when that is a link into the checkout. Their file is the
    proven entry when the specifier reaches one package and nothing else and
    that package is declared built (``built-workspace-packages``: the entry
    may be a build output read as its source), read as any target is
    (:func:`_package_target_source`), the files a plain subpath
    names, or else what each package's manifest names
    (:func:`_package_subpath_sources`). A name a dependency installs from a
    tarball of the checkout, or a package pnpm may link from its
    ``publishConfig.directory``, has no source this can find."""
    from flag_cleanup import ts_workspace

    cache = repo.__dict__.setdefault("_checkout_package_sources", {})
    key = (str(Path(here).resolve().parent), spec)
    if key in cache:
        return cache[key]
    top = _checkout_top(repo.root)
    reach = ts_workspace.reach(spec, repo.root)
    reached = {d.resolve() for d in reach.directories} if reach is not None else set()
    directories = set(reached)
    folder = Path(here).resolve().parent
    for current in (folder, *folder.parents):
        installed = current / "node_modules" / package
        if installed.is_symlink() or installed.exists():
            try:
                target = installed.resolve()
            except (OSError, RuntimeError):
                cache[key] = None
                return None
            if target.is_relative_to(top) and "node_modules" not in target.relative_to(top).parts:
                directories.add(target)  # `npm link`, a `file:` install: code of the checkout
            break  # Node loads the nearest copy
        if current == top:
            break
    found: list[Path] | None
    linked = any(not isinstance(m, dict) or _linked_elsewhere(m) for m in (_manifest(d / "package.json") for d in directories))
    if ts_workspace.opaque(package, repo.root) or linked:
        found = None  # a tarball of the checkout, or a folder linked in the package's place
    elif not directories:
        found = []
    elif (
        reach is not None
        and directories == reached
        and len(reached) == 1
        and reach.entry is not None
        and (_manifest(next(iter(reached)) / "package.json") or {}).get("name") in ts_workspace._built.get()
    ):
        # every entry field of the one package leads there, a build output
        # read as its source only on the customer's word; what a resolver
        # that ignores `exports` reads is judged as for any package
        directory = next(iter(reached))
        subpath = spec[len(package):].split("?", 1)[0].split("#", 1)[0]
        legacy = _legacy_sources(directory, subpath, top)
        entry = Path(reach.entry).resolve()
        source = (
            _package_target_source(directory, "./" + entry.relative_to(directory.resolve()).as_posix(), top)
            if entry.is_relative_to(directory.resolve())
            else None
        )  # every check a target gets: a committed file, a build of its own, a config emitting beside
        found = None if legacy is None or source is None else [source, *legacy]
    else:
        found = []
        subpath = spec[len(package):].split("?", 1)[0].split("#", 1)[0]
        for directory in sorted(directories):
            files = _package_subpath_sources(directory, subpath, top)
            if files is None:
                found = None
                break
            found += files
    cache[key] = found
    return found


def _package_subpath_sources(directory: Path, subpath: str, stop: Path) -> list[Path] | None:
    """The source files a package of the checkout loads for ``subpath``
    (``""`` or ``/sub``), by every field a tool may read: the ``exports``
    entry for it (every condition but ``types``), and for the package itself
    ``main``, ``module``, ``source``, ``react-native`` and a string
    ``browser``. Each names a source of the checkout or a build output that
    is not there, read as the source ``tsc`` alone compiles it from
    (:func:`_package_target_source`). None when one of them resolves to
    neither, when ``exports`` maps the subpath by a pattern, when ``browser``
    is a map, when the manifest cannot be read, or when it holds a field
    outside :data:`ts_workspace._INERT_FIELDS` (but ``imports``, which only
    the package's own ``#…`` loads read, each judged where it is written)
    that may name another entry some tool reads (``jsnext:main``,
    ``es2015``, ``svelte``: :func:`_names_no_entry`)."""
    from flag_cleanup import ts_workspace

    manifest = _manifest(directory / "package.json")
    if not isinstance(manifest, dict):
        return None
    if _linked_elsewhere(manifest):
        return None
    unknown = set(manifest) - ts_workspace._INERT_FIELDS - {"imports"}
    if unknown and not all(_names_no_entry(directory, manifest, manifest[field], stop) for field in unknown):
        return None
    key = "." + subpath if subpath not in ("", "/") else "."
    required: list[str] = []
    optional: list[str] = []
    exports = manifest.get("exports")
    mapped = False
    if exports is not None:
        entry = _exports_entry(exports, key)
        if entry is _PATTERN_EXPORT:
            return None
        if entry is not None:
            mapped = True
            leaves = _export_leaves(entry)
            if leaves is None:
                return None
            required += leaves
    if isinstance(manifest.get("browser"), dict):
        return None
    if key == ".":
        fields = [manifest.get(f) for f in ("main", "module", "source", "react-native", "browser")]
        required += [f for f in fields if isinstance(f, str) and f]
    elif not mapped:
        required.append(subpath.lstrip("/"))
    found: list[Path] = []
    for target in required:
        source = _package_target_source(directory, target, stop)
        if source is None:
            return None
        found.append(source)
    legacy = _legacy_sources(directory, subpath, stop)
    return None if legacy is None else found + legacy


def _legacy_sources(directory: Path, subpath: str, stop: Path) -> list[Path] | None:
    """What a resolver that ignores ``exports`` (or reads no ``main``) may
    load for ``subpath`` of the package in ``directory``: the path itself
    when ``exports`` maps it, or Node's default ``index`` when there is no
    ``main``. Each is read as :func:`_package_target_source` reads it; one
    that names nothing refuses (whatever a build writes there) unless it is
    never there (:func:`_absent_when_built`). None when one refuses."""
    manifest = _manifest(directory / "package.json")
    if not isinstance(manifest, dict):
        return None
    key = "." + subpath if subpath not in ("", "/") else "."
    targets: list[str] = []
    if key == ".":
        if not isinstance(manifest.get("main"), str):
            targets.append("index")  # Node's default when there is no `main`
    elif manifest.get("exports") is not None and _exports_entry(manifest.get("exports"), key) not in (None, _PATTERN_EXPORT):
        targets.append(subpath.lstrip("/"))  # a resolver that ignores `exports` reads the path itself
    found: list[Path] = []
    for target in targets:
        source = _package_target_source(directory, target, stop)
        if source is None:
            if _absent_when_built(directory, manifest, target, stop):
                continue  # nothing is ever there: a resolver reading it fails loudly
            return None  # whatever a build writes there
        found.append(source)
    return found


#: Suffixes a target names a JavaScript file by.
_JAVASCRIPT_SUFFIXES = frozenset({".js", ".cjs", ".mjs", ".jsx"})


def _own_build_writes(directory: Path, manifest: dict, stop: Path) -> bool:
    """Whether the package in ``directory`` may build or write its own files
    some way a ``built-workspace-packages`` declaration does not cover: a
    package manager config of its own (:data:`_PACKAGE_MANAGER_CONFIGS`), a
    bundler config (:func:`ts_workspace._bundled`), or a script of its
    manifest, judged by its role: one that runs unasked or builds
    (:data:`_UNASKED_SCRIPT`) must be a plain ``tsc`` run
    (:func:`_plain_tsc_script`), any other one must pass
    :func:`_inert_script` (``bundle: esbuild …``, ``pretest: …``). Every
    ``tsc`` run must read only configs of the package folder whose options
    are all on :data:`_TSC_OPTIONS` (:func:`_plain_tsc_words`)."""
    from flag_cleanup import ts_workspace

    scripts = manifest.get("scripts", {})
    if not isinstance(scripts, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in scripts.items()):
        return True
    if any(os.path.lexists(directory / name) for name in _PACKAGE_MANAGER_CONFIGS):
        return True
    if _workspace_tsc_bin(stop):
        return True
    for name in scripts:
        if _UNASKED_SCRIPT.match(name):
            if not _plain_tsc_script(name, scripts, directory, stop, set()):
                return True
        elif not _inert_script(name, scripts, directory, stop, set()):
            return True
    return ts_workspace._bundled(directory, manifest, stop)


#: Files of a package's own folder that make an install run code or set how
#: its scripts run: package manager configs (the shell, Node options, install
#: hooks in ``.pnpmfile.cjs``) and ``binding.gyp``, which npm builds on
#: install with no script naming it.
_PACKAGE_MANAGER_CONFIGS = (".npmrc", ".yarnrc", ".yarnrc.yml", ".pnpmfile.cjs", "binding.gyp")
#: Scripts that run without anyone asking for them (install and publish
#: lifecycle, with their ``pre``/``post`` hooks) and build scripts.
_UNASKED_SCRIPT = re.compile(
    r"^(?:pre|post)?(?:install|dependencies|prepare|prepack|pack|prepublish|publish|build|compile)", re.IGNORECASE
)
#: A word of a plain ``tsc`` run: no quote, expansion, redirection or operator.
_PLAIN_WORD = re.compile(r"[\w@./:+-]+")
#: Package manager commands that are not a run of a script of the package.
_MANAGER_COMMANDS = frozenset(
    {"install", "i", "add", "ci", "exec", "dlx", "x", "link", "rebuild", "pack", "publish", "create", "init", "update", "up", "remove"}
)


def _workspace_tsc_bin(stop: Path) -> bool:
    """Whether a ``package.json`` of the checkout may install a command named
    ``tsc`` (``"bin": {"tsc": …}``, a string ``bin`` of a package named
    ``tsc``, or a ``directories.bin`` folder), which a script's ``tsc`` may
    then run in place of TypeScript's; also when one that names ``tsc``
    does not parse."""
    from flag_cleanup import ts_workspace

    checkout = ts_workspace._checkout(stop)
    for directory, manifest in checkout.manifests.items():
        if not isinstance(manifest, dict):
            if "tsc" in checkout.texts.get(directory, ""):
                return True
            continue
        command = manifest.get("bin")
        name = manifest.get("name")
        if isinstance(command, dict) and any(str(k).strip().lower() == "tsc" for k in command):
            return True
        if command is not None and not isinstance(command, (dict, str)):
            return True
        if isinstance(command, str) and isinstance(name, str) and name.rsplit("/", 1)[-1].strip().lower() == "tsc":
            return True
        directories = manifest.get("directories")
        if isinstance(directories, dict) and "bin" in directories:
            return True
    return False


def _plain_tsc_script(name: str, scripts: dict, directory: Path, stop: Path, seen: set[str]) -> bool:
    """Whether script ``name`` runs only plain ``tsc`` (:func:`_plain_tsc_words`),
    in each part of a ``&&`` chain, or an ``npm``/``pnpm``/``yarn``/``bun``
    run of a script that does the same: no environment variable, no other
    tool (a test or lint tool loads code from its config, ``--require`` or
    plugins), no clean, no shell syntax."""
    if name in seen:
        return True
    seen.add(name)
    command = scripts.get(name)
    if not isinstance(command, str) or re.search(r"[\n\r]", command):
        return False
    for segment in command.split("&&"):
        words = segment.split()
        if not words:
            continue
        if not all(_PLAIN_WORD.fullmatch(w) for w in words):
            return False
        if words[0] == "tsc":
            if not _plain_tsc_words(words[1:], directory, stop):
                return False
            continue
        target = _run_target(words)
        if target is None or not _plain_tsc_script(target, scripts, directory, stop, seen):
            return False
    return True


def _run_target(words: list[str]) -> str | None:
    """The script ``npm run x`` (``pnpm x``, ``yarn x``, ``bun run x``) runs,
    with no option but ``--silent``/``--if-present`` and nothing after the
    name; None for any other command."""
    if not words or words[0] not in ("npm", "pnpm", "yarn", "bun"):
        return None
    rest = words[1:]
    ran = rest[:1] in (["run"], ["run-script"])
    if ran:
        rest = rest[1:]
    while rest and rest[0] in ("-s", "--silent", "--if-present"):
        rest = rest[1:]
    if len(rest) != 1:
        return None  # another option (`--filter x`), or arguments the script runs with
    target = rest[0].strip("'\"")
    if not ran and (target in _MANAGER_COMMANDS or (words[0] == "npm" and target not in ("test", "start", "stop", "restart"))):
        return None
    return target


#: Test, lint and format tools: they write no file of the package a load reads.
_INERT_TOOLS = frozenset({"jest", "vitest", "mocha", "ava", "tap", "eslint", "prettier", "biome"})
#: Coverage tools, which run the command after their own options.
_WRAPPING_TOOLS = frozenset({"c8", "nyc"})
#: ``tsc`` options that change nothing it writes, or where.
_TSC_QUIET = frozenset({"--pretty", "--incremental", "--skipLibCheck", "--watch", "-w", "--preserveWatchOutput", "--listFiles", "--extendedDiagnostics"})


def _inert_script(name: str, scripts: dict, directory: Path, stop: Path, seen: set[str]) -> bool:
    """Whether script ``name`` only runs, in each part of a ``&&``/``;``/``|``/
    ``&``/newline chain (no redirection, no command substitution, no
    ``NODE_OPTIONS`` or ``npm_config_*`` in any case, which load code into
    any Node tool or set the shell scripts run in): a plain ``tsc`` run
    (a config of the package folder, nothing that moves its output), ``tsc
    --noEmit``, a test, lint or format tool (:data:`_INERT_TOOLS`, ``node
    --test``, and ``c8``/``nyc`` around such a command), a clean (``rimraf``, ``rm -rf``
    of a path), or ``npm``/``pnpm``/``yarn``/``bun run`` of scripts that are
    each inert themselves (a pnpm ``/regex/`` included), with no option
    but ``--silent``/``--if-present`` and no argument after the name (which
    the named script would run with). Anything else (``node x``, ``npx``, a
    bundler, a copy, ``--filter`` into another package) may write any file."""
    if name in seen:
        return True
    seen.add(name)
    command = scripts.get(name)
    if not isinstance(command, str) or re.search(r"[<>`]|\$\(|node_options|npm_config_", command, re.IGNORECASE):
        return False
    for segment in re.split(r"&&|\|\||[;|&\n\r]", command):
        if not _inert_command(segment.split(), scripts, directory, stop, seen):
            return False
    return True


def _inert_command(words: list[str], scripts: dict, directory: Path, stop: Path, seen: set[str]) -> bool:
    """:func:`_inert_script` for one command of a chain, as words."""
    while words and (re.fullmatch(r"[A-Za-z_]\w*=\S*", words[0]) or words[0] == "cross-env"):
        words = words[1:]
    if not words:
        return True
    program = words[0]
    if program in ("npm", "pnpm", "yarn", "bun"):
        target = _run_target(words)
        if target is None:
            return False
        if target.startswith("/") and target.endswith("/") and len(target) > 2 and program == "pnpm":
            try:
                pattern = re.compile(target[1:-1])
            except re.error:
                return False
            named = [n for n in scripts if pattern.search(n)]
        else:
            named = [target]
        return bool(named) and all(n in scripts and _inert_script(n, scripts, directory, stop, seen) for n in named)
    if program in _INERT_TOOLS:
        return True
    if program in _WRAPPING_TOOLS:
        rest = words[1:]
        while rest and rest[0].startswith("-"):
            rest = rest[1:]
        return not rest or _inert_command(rest, scripts, directory, stop, seen)
    if program == "rimraf":
        return True
    if program == "node":
        return "--test" in words[1:] and all(w.startswith("--test") or not w.startswith("-") for w in words[1:])
    if program == "rm":
        return all(w.startswith("-") and set(w[1:]) <= set("rf") for w in words[1:] if w.startswith("-"))
    if program == "tsc":
        return _plain_tsc_words(words[1:], directory, stop)
    return False


def _plain_tsc_words(arguments: list[str], directory: Path, stop: Path) -> bool:
    """Whether ``tsc`` with ``arguments`` writes nothing (``--noEmit``) or
    only what :func:`ts_workspace._emits` reads: each config it reads
    (``-p``/``-b`` naming one in the package folder, or the folder's own
    ``tsconfig.json``, which must exist: ``tsc`` would otherwise search the
    folders above) must pass :func:`_plain_tsc_config`."""
    from flag_cleanup import ts_workspace

    if "--noEmit" in arguments and not any(a.lower() == "false" for a in arguments):
        return True
    configs: list[Path] = []
    i = 0
    while i < len(arguments):
        argument = arguments[i]
        if argument in ("-p", "--project", "-b", "--build"):
            values = []
            while i + 1 < len(arguments) and not arguments[i + 1].startswith("-"):
                values.append(arguments[i + 1])
                i += 1
            for value in values:
                place = Path(os.path.normpath(directory / value))
                if place != directory and not (place.parent == directory and ts_workspace._ANY_CONFIG.match(place.name)):
                    return False  # a config elsewhere: its output is not one this reads
                configs.append(place / "tsconfig.json" if place == directory else place)
        elif argument not in _TSC_QUIET:
            return False  # `--outDir`, `--rootDir`, a file: output this does not read
        i += 1
    return all(config.is_file() and _plain_tsc_config(config, stop) for config in configs or [directory / "tsconfig.json"])


def _plain_tsc_config(config: Path, stop: Path) -> bool:
    """Whether every config of ``config``'s ``extends`` chain sets only
    ``compilerOptions`` on :data:`_TSC_OPTIONS`, spelled as listed, and no
    ``references`` (which ``tsc -b`` builds, each into its own output, which
    may be this package's folder)."""
    from flag_cleanup import cross_file_ts as ts, ts_workspace

    try:
        for path, options in ts_workspace._chain(config, stop):
            if not isinstance(options, dict) or not set(options) <= _TSC_OPTIONS:
                return False
            data = json.loads(ts._strip_jsonc(path.read_text(encoding="utf-8")))
            if not isinstance(data, dict) or "references" in data:
                return False
    except (ts_workspace._Unknown, ts._Unknown, OSError, UnicodeDecodeError, ValueError, RuntimeError):
        return False
    return True


#: The ``compilerOptions`` a ``tsc`` run judged plain may set, from the
#: TypeScript reference (https://www.typescriptlang.org/tsconfig): options
#: that check types, resolve modules, choose the language, target and JSX,
#: or shape what is emitted inside the files :func:`ts_workspace._emits`
#: places (``outDir``, ``rootDir``, ``declarationDir``, judged there). Left
#: out on purpose, with every option not listed: ``outFile``/``out`` (one
#: file, anywhere), ``plugins`` (a patched ``tsc`` runs them), ``composite``
#: and ``tsBuildInfoFile`` (project builds and a file at any path),
#: ``generateCpuProfile``/``generateTrace`` (files at any path).
_TSC_OPTIONS = frozenset({
    # type checking
    "allowUnreachableCode", "allowUnusedLabels", "alwaysStrict", "exactOptionalPropertyTypes",
    "noFallthroughCasesInSwitch", "noImplicitAny", "noImplicitOverride", "noImplicitReturns", "noImplicitThis",
    "noPropertyAccessFromIndexSignature", "noUncheckedIndexedAccess", "noUnusedLocals", "noUnusedParameters",
    "strict", "strictBindCallApply", "strictBuiltinIteratorReturn", "strictFunctionTypes", "strictNullChecks",
    "strictPropertyInitialization", "useUnknownInCatchVariables",
    # modules
    "allowArbitraryExtensions", "allowImportingTsExtensions", "allowUmdGlobalAccess", "baseUrl", "customConditions",
    "module", "moduleResolution", "moduleSuffixes", "noResolve", "noUncheckedSideEffectImports", "paths",
    "resolveJsonModule", "resolvePackageJsonExports", "resolvePackageJsonImports", "rewriteRelativeImportExtensions",
    "rootDir", "rootDirs", "typeRoots", "types", "libReplacement",
    # emit, inside the folders `_emits` places
    "declaration", "declarationDir", "declarationMap", "downlevelIteration", "emitBOM", "emitDeclarationOnly",
    "importHelpers", "inlineSourceMap", "inlineSources", "mapRoot", "newLine", "noEmit", "noEmitHelpers",
    "noEmitOnError", "outDir", "preserveConstEnums", "removeComments", "sourceMap", "sourceRoot", "stripInternal",
    # JavaScript support
    "allowJs", "checkJs", "maxNodeModuleJsDepth",
    # interop constraints
    "allowSyntheticDefaultImports", "erasableSyntaxOnly", "esModuleInterop", "forceConsistentCasingInFileNames",
    "isolatedDeclarations", "isolatedModules", "preserveSymlinks", "verbatimModuleSyntax",
    # language and environment
    "emitDecoratorMetadata", "experimentalDecorators", "jsx", "jsxFactory", "jsxFragmentFactory", "jsxImportSource",
    "lib", "moduleDetection", "noLib", "reactNamespace", "target", "useDefineForClassFields",
    # diagnostics, output formatting, completeness
    "diagnostics", "explainFiles", "extendedDiagnostics", "listEmittedFiles", "listFiles", "traceResolution",
    "noErrorTruncation", "preserveWatchOutput", "pretty", "skipDefaultLibCheck", "skipLibCheck", "noCheck",
    # projects, without a build of other projects or a file at a chosen path
    "incremental", "disableReferencedProjectLoad", "disableSolutionSearching", "disableSourceOfProjectReferenceRedirect",
    "disableSizeLimit",
    # backwards compatibility
    "charset", "ignoreDeprecations", "importsNotUsedAsValues", "keyofStringsOnly", "noImplicitUseStrict",
    "noStrictGenericChecks", "preserveValueImports", "suppressExcessPropertyErrors", "suppressImplicitAnyIndexErrors",
})


def _absent_when_built(directory: Path, manifest: dict, target: str, stop: Path) -> bool:
    """Whether ``target`` of a package the ``built-workspace-packages`` input
    names is absent at run time: nothing the checkout holds completes it,
    no bundler may build the package, no script of its own may write a file
    (:func:`_own_build_writes`), no config of it emits beside its sources,
    and it lies outside every folder its ``tsc`` configs write (the input
    says ``tsc`` alone builds it). Never for
    a package not named there: any build may write it."""
    from flag_cleanup import ts_workspace

    if manifest.get("name") not in ts_workspace._built.get():
        return False
    path = Path(os.path.normpath(directory / target))
    if not path.is_relative_to(directory) or path == directory or path.exists():
        return False
    if _node_resolved(path, 0) is not None:
        return False
    try:
        if _own_build_writes(directory, manifest, stop) or ts_workspace._emits_beside(directory, stop):
            return False
        emits = ts_workspace._emits(directory, stop)
    except (ts_workspace._Unknown, OSError, UnicodeDecodeError, ValueError, RuntimeError):
        return False
    resolved = path.resolve()
    return not any(
        resolved.is_relative_to(e.out) or resolved.is_relative_to(e.declarations)
        or e.out.is_relative_to(resolved) or e.declarations.is_relative_to(resolved)
        for e in emits
    )


def _names_no_entry(directory: Path, manifest: dict, value: object, stop: Path) -> bool:
    """Whether a manifest field no resolver this knows reads
    (``"ghostPackage": {"goldenPath": "compliant", "reason": "…"}``) can
    name no file a tool might load as an entry. The package must be built
    by ``tsc`` alone (:func:`ts_workspace._bundled`; a bundler may write any
    file into it), so the files it holds at run time are the checkout's and
    what ``tsc`` writes under its ``outDir``/``declarationDir``. Every
    string in the field (keys included, through objects and lists), read as
    a path in the package's folder, must then name none of them: not a file
    or folder there (with Node's suffixes and ``index`` too), nothing at or
    under an output folder, nothing under ``node_modules``, and nothing
    outside the package."""
    from flag_cleanup import ts_workspace

    words: list[str] = []

    def collect(item: object, depth: int) -> bool:
        if depth > 8:
            return False
        if isinstance(item, str):
            words.append(item)
            return True
        if isinstance(item, list):
            return all(collect(i, depth + 1) for i in item)
        if isinstance(item, dict):
            return all(collect(k, depth + 1) and collect(v, depth + 1) for k, v in item.items())
        return item is None or isinstance(item, (bool, int, float))

    if not collect(value, 0):
        return False
    if not words:
        return True
    try:
        if ts_workspace._bundled(directory, manifest, stop):
            return False
        outs = [e.out for e in ts_workspace._emits(directory, stop)] + [e.declarations for e in ts_workspace._emits(directory, stop)]
    except (ts_workspace._Unknown, OSError, UnicodeDecodeError, ValueError, RuntimeError):
        return False
    home = directory.resolve()
    for word in words:
        if not word.strip() or "\\" in word or "\0" in word:
            return False
        path = Path(os.path.normpath(home / word))
        if not path.is_relative_to(home) or path == home or "node_modules" in path.relative_to(home).parts:
            return False
        if path.exists() or _node_resolved(path, 0) is not None:
            return False
        if any(path == out.resolve() or path.is_relative_to(out.resolve()) or out.resolve().is_relative_to(path) for out in outs):
            return False
    return True


#: :func:`_exports_entry`'s answer for a subpath an ``exports`` pattern may map.
_PATTERN_EXPORT = object()


def _exports_entry(exports: object, key: str) -> object:
    """The ``exports`` value for subpath ``key`` (``.`` or ``./sub``): the
    whole field when it is a string, a list or a conditions object and
    ``key`` is ``.``; the exact entry of a subpath map; None when nothing
    maps it; :data:`_PATTERN_EXPORT` when a pattern (``./*``) or a folder
    (``./dir/``) entry may."""
    if isinstance(exports, (str, list)) or exports is None:
        return exports if key == "." else None
    if not isinstance(exports, dict):
        return _PATTERN_EXPORT
    if not any(isinstance(k, str) and k.startswith(".") for k in exports):
        return exports if key == "." else None  # conditions only
    if key in exports:
        return exports[key]
    if any(isinstance(k, str) and ("*" in k or k.endswith("/")) for k in exports):
        return _PATTERN_EXPORT
    return None


def _export_leaves(value: object, depth: int = 0) -> list[str] | None:
    """Every target string of an ``exports`` value, through conditions and
    fallback lists, but the ``types`` and ``typings`` conditions (they load
    no code). ``null`` loads nothing. None for anything else."""
    if depth > 8:
        return None
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    leaves: list[str] = []
    items = value if isinstance(value, list) else list(value.values()) if isinstance(value, dict) else None
    if items is None:
        return None
    if isinstance(value, dict):
        items = [v for k, v in value.items() if k not in ("types", "typings")]
    for item in items:
        found = _export_leaves(item, depth + 1)
        if found is None:
            return None
        leaves += found
    return leaves


def _package_target_source(directory: Path, target: str, stop: Path) -> Path | None:
    """The source file of the checkout a package's ``target`` names, or None.

    A target Node completes with a suffix or an ``index`` (``main:
    "lib/x"``) is read as the file it completes to, but for a package the
    ``built-workspace-packages`` input does not name, a missing target
    written with a JavaScript suffix refuses (``./lib.js`` is whatever a
    build writes there, not ``lib.ts``); a folder as its own
    ``package.json`` ``main`` (which must exist: Node would otherwise load
    whatever a build writes there) or its ``index``. A file the checkout
    holds is read as itself (a declaration file as the ``.js`` beside it; a
    file under a ``tsc`` output folder refused, the build replaces it; a
    JavaScript file beside the TypeScript source a config with no
    ``outDir`` compiles into it, as that source), and only when it is a
    TypeScript source (``.ts``, ``.tsx``, ``.mts``, ``.cts``) or the package
    is named in the ``built-workspace-packages`` input with no script of its
    own that may write a file (:func:`_own_build_writes`): that nothing builds
    a JavaScript file cannot be read off a checkout (a root ``tsc -b``, a
    Makefile, a CI step or a build script anywhere may write it), so for a
    plain JavaScript package the declaration is the customer's word that it
    runs as committed. A build output the
    checkout does not hold is read as the source the package's own
    ``tsconfig*.json`` compiles it from (:func:`ts_workspace._source_of`)
    only for a package the ``built-workspace-packages`` input names, which
    also takes any file the package holds on the customer's word. None for
    anything else, or a target that leaves the package."""
    from flag_cleanup import ts_workspace

    path = Path(os.path.normpath(directory / target))
    if not path.is_relative_to(directory) or path == directory:
        return None
    manifest = _manifest(directory / "package.json")
    if not isinstance(manifest, dict):
        return None
    declared = manifest.get("name") in ts_workspace._built.get()
    try:
        emits = ts_workspace._emits(directory, stop)
        if path.is_dir():
            nested = path / "package.json"
            main = None
            if nested.is_file():
                data = _manifest(nested)
                if not isinstance(data, dict):
                    return None
                main = data.get("main")
                if main is not None and not isinstance(main, str):
                    return None
            if main:
                completed = _node_resolved(Path(os.path.normpath(path / main)), 2)
            else:
                completed = next((c for c in (Path(f"{path / 'index'}{x}") for x in (*_NODE_FILE_SUFFIXES, *_RESOLVE_SUFFIXES)) if c.is_file()), None)
            if completed is None or not completed.is_relative_to(directory):
                return None
            path = completed
        elif not path.exists():
            if not declared and path.suffix in _JAVASCRIPT_SUFFIXES:
                return None  # `./lib.js` missing: whatever a build writes there, not `lib.ts`
            completed = _node_resolved(path, 0)
            if completed is not None:
                path = completed
        beside = ts_workspace._emits_beside(directory, stop)
        if path.exists():
            source = Path(ts_workspace._source_of(directory, "./" + path.relative_to(directory).as_posix(), emits, True, beside))
            if ts_workspace._typescript_source(str(source)):
                return source
            if declared and not _own_build_writes(directory, manifest, stop):
                return source  # the customer's word: run as committed
            return None  # a committed JavaScript file: any build may write it
        if not declared:
            return None  # a build output nothing here proves the source of
        if any(os.path.lexists(directory / name) for name in _PACKAGE_MANAGER_CONFIGS):
            return None  # it may set the shell or Node options the build runs with
        if _workspace_tsc_bin(stop):
            return None  # the `tsc` the build runs may be a package of the checkout
        bundled = ts_workspace._bundled(directory, manifest, stop)
        return Path(ts_workspace._source_of(directory, "./" + path.relative_to(directory).as_posix(), emits, bundled, beside))
    except (ts_workspace._Unknown, OSError, UnicodeDecodeError, ValueError, RuntimeError):
        return None


def _linked_elsewhere(manifest: dict) -> bool:
    """Whether a package manager may link the package from another folder
    than its own: pnpm's ``publishConfig.directory`` (with ``linkDirectory``
    not set to ``false``) links the folder it names, often the build
    output, in its place."""
    publish = manifest.get("publishConfig")
    if publish is None:
        return False
    if not isinstance(publish, dict):
        return True
    return "directory" in publish and publish.get("linkDirectory") is not False


def _own_names(repo: "_Repo", folder: Path) -> frozenset[str]:
    """The ``name`` of every ``package.json`` from ``folder`` up to the
    checkout's top. Kept per run."""
    cache = repo.__dict__.setdefault("_own_names", {})
    if folder in cache:
        return cache[folder]
    top = repo.__dict__.get("_own_names_top")
    if top is None:
        top = repo.__dict__["_own_names_top"] = _checkout_top(repo.root)
    names: set[str] = set()
    manifest = _manifest(folder / "package.json") if (folder / "package.json").is_file() else None
    if isinstance(manifest, dict) and isinstance(manifest.get("name"), str):
        names.add(manifest["name"])
    if folder != top and folder.parent != folder and top in folder.parents:
        names |= _own_names(repo, folder.parent)
    cache[folder] = frozenset(names)
    return cache[folder]


def _scanned_paths(repo: "_Repo") -> frozenset[str]:
    cache = repo.__dict__.get("_scanned_paths")
    if cache is None:
        cache = frozenset(str(Path(path).resolve()) for path, _tree in getattr(repo, "sources", ()))
        repo.__dict__["_scanned_paths"] = cache
    return cache


def _relative_load_ok(repo: "_Repo", here: str, spec: Node, closed: frozenset[str]) -> bool:
    """Whether a relative load names a file of the checkout that cannot run
    unread code: JSON, a scanned source, or a source
    the scan left out (a test helper) that passes
    :func:`_repo_wide_violations` itself. A load of a file written at run
    time (``fs.writeFileSync('./gen.js', …); require('./gen.js')``)
    resolves to nothing and refuses."""
    target = _relative_target(repo, here, _decoded_string(spec) or "")
    return target is not None and _checkout_file_ok(repo, target, closed)


def _checkout_file_ok(repo: "_Repo", target: Path, closed: frozenset[str]) -> bool:
    """Whether a file of the checkout a load reaches cannot run unread code:
    JSON, a scanned source, or a source the scan left out that passes
    :func:`_repo_wide_violations` itself."""
    if target.suffix == ".json":
        return True
    if target.suffix not in _RESOLVE_SUFFIXES:
        return False  # a native addon, a stylesheet, a text file: nothing this reads
    key = str(target.resolve())
    if key in _scanned_paths(repo):
        return True
    judged = repo.__dict__.setdefault("_unscanned_load_ok", {})
    if key not in judged:
        judged[key] = True  # a cycle back here is judged by the first visit
        tree = repo.tree(key)
        judged[key] = tree is not None and next(_repo_wide_violations(repo, key, tree, closed), None) is None
    return judged[key]


def _loads_of(repo: "_Repo", module: str) -> list[tuple[str, Node]]:
    """Every ``(importer, specifier)`` of the scanned sources whose relative
    load resolves to ``module``: a loader's specifier
    (:func:`_loader_specifier`), or ``require.call(t, './m')`` /
    ``require.apply(t, ['./m'])`` (:func:`_shifted_require_specifier`)."""
    index = repo.__dict__.get("_loads_by_target")
    if index is None:
        index = {}
        for path, tree in getattr(repo, "sources", ()):
            importer = str(Path(path).resolve())
            for node in ts_syntax._walk(tree):
                if node.type not in _SPECIFIER_NODES or not _relative_specifier(spec := _decoded_string(node)) or not (
                    _loader_specifier(node) or _shifted_require_specifier(node)
                ):
                    continue
                target = _relative_target(repo, importer, spec)
                if target is not None:
                    index.setdefault(str(target.resolve()), []).append((importer, node))
        repo.__dict__["_loads_by_target"] = index
    return index.get(module, [])


def _instance_use_ok(repo: "_Repo", here: str, value: Node, key: str, seen: set) -> bool:
    """Whether an instance a loader is stored on (under ``key``) is only
    dropped, bound to a ``const``, exported, or used as ``x.name`` / ``x.name(…)``
    for any fixed name but ``key``: never spread, handed on, indexed,
    returned or iterated, so nothing reads the loader off it without naming
    its key (``Object.values(m)[0]``). An export is followed into every
    importer (:func:`_instance_exported`)."""
    node = value
    parent = node.parent
    while parent is not None and parent.type in _SEE_THROUGH:
        node, parent = parent, parent.parent
    if parent is None:
        return False
    if parent.type == "expression_statement":
        return True  # built and dropped
    if parent.type == "member_expression" and parent.child_by_field_name("object") == node:
        member = _member_key(parent)
        return member is not None and member != key
    if parent.type == "export_statement" and parent.child_by_field_name("value") == node:
        return _instance_exported(repo, here, frozenset({"default"}), key, seen)
    if parent.type == "export_specifier" and parent.child_by_field_name("name") == node:
        statement = parent.parent.parent if parent.parent is not None else None
        if statement is None or statement.child_by_field_name("source") is not None:
            return False
        alias = parent.child_by_field_name("alias")
        return _instance_exported(repo, here, frozenset({_text(alias or node)}), key, seen)
    if parent.type == "assignment_expression" and parent.child_by_field_name("right") == node:
        left = parent.child_by_field_name("left")
        if left is not None and _text(left) == "module.exports":
            return _instance_exported(repo, here, frozenset({"*"}), key, seen)
        if left is not None and left.type == "member_expression" and _text(left.child_by_field_name("object") or left) in (
            "module.exports", "exports"
        ) and (name := _member_key(left)) is not None:
            return _instance_exported(repo, here, frozenset({name}), key, seen)
        return False
    if parent.type == "variable_declarator" and parent.child_by_field_name("value") == node:
        return _const_instance_ok(repo, here, parent, key, seen)
    return False


def _const_instance_ok(repo: "_Repo", here: str, declarator: Node, key: str, seen: set) -> bool:
    """A ``const`` holding the instance, every mention its binding covers
    (:func:`_scoped_references`) judged by :func:`_instance_use_ok`, and,
    when the declaration is exported, every importer
    (:func:`_instance_exported`)."""
    name = declarator.child_by_field_name("name")
    declaration = declarator.parent
    if name is None or name.type != "identifier" or declaration is None or declaration.type != "lexical_declaration":
        return False
    if _text(declaration.children[0]) != "const":
        return False
    exported = declaration.parent is not None and declaration.parent.type == "export_statement"
    if exported and not _instance_exported(repo, here, frozenset({_text(name)}), key, seen):
        return False  # `export const m = new Mgr(…)`: its importers judged too
    uses = _scoped_references(name)
    return uses is not None and all(_instance_use_ok(repo, here, use, key, seen) for use in uses)


def _scoped_references(binder: Node) -> list[Node] | None:
    """Every mention of the name ``binder`` binds that this binding covers:
    inside its scope (:func:`_binding_scope`), past any nested binding of the
    same name. None when its scope cannot be told, another binding shares
    it, or a mention is a shorthand ``{ name }``."""
    from flag_cleanup import ts_scope

    root = binder
    while root.parent is not None:
        root = root.parent
    name = _text(binder)
    scope = _binding_scope(binder, root)
    if scope is None:
        return None
    inner = []
    for other in ts_scope.bindings(root, name):
        if other == binder:
            continue
        other_scope = _binding_scope(other, root)
        if other_scope is None:
            if scope.start_byte <= other.start_byte and other.end_byte <= scope.end_byte:
                return None  # an assignment to it
            continue
        if other_scope == scope:
            return None
        if scope.start_byte <= other_scope.start_byte and other_scope.end_byte <= scope.end_byte:
            inner.append(other_scope)
    found = []
    for node in ts_syntax._walk(scope):
        if node.type == "shorthand_property_identifier" and _text(node) == name:
            if not any(i.start_byte <= node.start_byte and node.end_byte <= i.end_byte for i in inner):
                return None
            continue
        if node.type != "identifier" or _text(node) != name or node == binder:
            continue
        if any(i.start_byte <= node.start_byte and node.end_byte <= i.end_byte for i in inner):
            continue
        found.append(node)
    return found


def _instance_exported(repo: "_Repo", module: str, names: frozenset[str], key: str, seen: set) -> bool:
    """Whether every load of ``module`` (relative, from a scanned source)
    takes the instance exported under ``names`` (``*``: the module itself,
    ``module.exports = m``) only as :func:`_instance_use_ok` allows: a
    default or named import, ``require(…)`` itself or its member, a
    namespace's member, a destructured key; re-exports followed the same
    way. A namespace or module object handed on whole refuses."""
    marker = (module, names)
    if marker in seen:
        return True
    seen.add(marker)
    if "*" in names:
        names = names | {"default"}
    for importer, spec in _loads_of(repo, module):
        top = _load_top(spec)
        parent = top.parent
        if parent.type == "import_statement":
            clause = next((c for c in parent.named_children if c.type == "import_clause"), None)
            for part in (clause.named_children if clause is not None else ()):
                if part.type == "identifier":
                    if "default" in names and not _bound_instance_ok(repo, importer, part, key, seen):
                        return False
                elif part.type == "namespace_import":
                    binder = next((c for c in part.named_children if c.type == "identifier"), None)
                    if binder is None or not _module_object_ok(repo, importer, binder, names, key, seen):
                        return False
                elif part.type == "named_imports":
                    for item in part.named_children:
                        if item.type != "import_specifier":
                            continue
                        imported = _text(item.child_by_field_name("name") or item)
                        local = item.child_by_field_name("alias") or item.child_by_field_name("name")
                        if imported in names and not _bound_instance_ok(repo, importer, local, key, seen):
                            return False
            continue
        if parent.type == "export_statement":
            clause = next((c for c in parent.named_children if c.type == "export_clause"), None)
            if clause is None:
                if any(c.type == "namespace_export" for c in parent.named_children):
                    return False  # `export * as ns from`
                if not _instance_exported(repo, importer, names - {"default", "*"}, key, seen):
                    return False
                continue
            for item in clause.named_children:
                if item.type != "export_specifier":
                    continue
                exported = _text(item.child_by_field_name("name") or item)
                alias = item.child_by_field_name("alias")
                if exported in names and not _instance_exported(repo, importer, frozenset({_text(alias or item)}), key, seen):
                    return False
            continue
        if parent.type != "arguments":
            return False  # `import x = require(…)`, judged no further
        call = parent.parent
        callee = call.child_by_field_name("function") if call is not None else None
        if callee is None or _unwrapped(callee).type == "import":
            return False  # `import('./m')`: the namespace arrives in a Promise
        if not _module_value_ok(repo, importer, call, names, key, seen):
            return False
    return True


def _bound_instance_ok(repo: "_Repo", here: str, binder: Node, key: str, seen: set) -> bool:
    """An import binding of the instance: its every mention judged."""
    uses = _scoped_references(binder)
    return uses is not None and all(_instance_use_ok(repo, here, use, key, seen) for use in uses)


def _module_object_ok(repo: "_Repo", here: str, binder: Node, names: frozenset[str], key: str, seen: set) -> bool:
    """A name holding a whole module (``import * as ns``, ``const m =
    require(…)``): its every mention a member, those under ``names`` judged
    as the instance."""
    uses = _scoped_references(binder)
    return uses is not None and all(_module_value_ok(repo, here, use, names, key, seen) for use in uses)


def _module_value_ok(repo: "_Repo", here: str, value: Node, names: frozenset[str], key: str, seen: set) -> bool:
    """A module's value (``require('./m')`` or a name for it): the instance
    itself when exported as the module (``*``), else read only by member,
    a member under ``names`` judged as the instance; bound to one name or
    destructured by plain keys; or loaded for its effect."""
    if "*" in names and not _instance_use_ok(repo, here, value, key, seen):
        return False
    node = value
    parent = node.parent
    while parent is not None and parent.type in _SEE_THROUGH:
        node, parent = parent, parent.parent
    if parent is None:
        return False
    if parent.type == "expression_statement":
        return True
    if parent.type == "member_expression" and parent.child_by_field_name("object") == node:
        member = _member_key(parent)
        if member is None:
            return False
        return member not in names or _instance_use_ok(repo, here, parent, key, seen)
    if parent.type == "variable_declarator" and parent.child_by_field_name("value") == node:
        target = parent.child_by_field_name("name")
        if target is not None and target.type == "identifier":
            return "*" in names or _module_object_ok(repo, here, target, names, key, seen)
        if target is None or target.type != "object_pattern":
            return False
        for entry in (c for c in target.named_children if c.type != "comment"):
            if entry.type == "shorthand_property_identifier_pattern":
                if _text(entry) in names and not _bound_instance_ok(repo, here, entry, key, seen):
                    return False
            elif entry.type == "pair_pattern":
                entry_key = entry.child_by_field_name("key")
                local = entry.child_by_field_name("value")
                if entry_key is None or entry_key.type == "computed_property_name":
                    return False
                if _decoded_name(entry_key) in names and (
                    local is None or local.type != "identifier" or not _bound_instance_ok(repo, here, local, key, seen)
                ):
                    return False
            else:
                return False  # a rest takes every export
        return True
    return "*" in names  # the instance itself, judged above


def _process_mention_ok(node: Node) -> bool:
    """Whether a mention of ``process`` (the global, ``globalThis.process``,
    a name a load of the built-in is bound to) reads a member by a fixed name
    of :data:`_PROCESS_MEMBERS` and nothing else, or is the operand of
    ``typeof``; a member returning ``process`` again (``process.on(…)``) is
    called for its effect alone or chained the same way. Never
    destructured, aliased, handed on or read by a computed key."""
    parent = node.parent
    while parent is not None and parent.type == "parenthesized_expression":
        node, parent = parent, parent.parent
    if parent is None:
        return False
    if parent.type == "unary_expression" and _text(parent.children[0]) == "typeof":
        return True
    if parent.type != "member_expression" or parent.child_by_field_name("object") != node:
        return False
    key = _member_key(parent)
    if key not in _PROCESS_MEMBERS:
        return False
    if key not in _PROCESS_CHAINERS:
        return True
    call = parent.parent
    if call is None or call.type != "call_expression" or call.child_by_field_name("function") != parent:
        return True  # the function read, not run
    above = call.parent
    return (above is not None and above.type == "expression_statement") or _process_mention_ok(call)


def _global_mention_ok(node: Node) -> bool:
    """Whether a mention of the global object is the object of a member
    (``globalThis.x``, judged by the member's own rules) or the operand of
    ``typeof``: never destructured, aliased or handed on."""
    parent = node.parent
    while parent is not None and parent.type == "parenthesized_expression":
        node, parent = parent, parent.parent
    if parent is None:
        return False
    if parent.type == "unary_expression" and _text(parent.children[0]) == "typeof":
        return True
    return parent.type in ("member_expression", "subscript_expression") and parent.child_by_field_name("object") == node


def _process_load_ok(spec: Node) -> bool:
    """Whether a load of the ``process`` built-in is used as the global may
    be (:func:`_process_mention_ok`): bound whole once, every use judged;
    ``require('process').env``; a load for its effect alone. A
    destructuring or a named import refuses."""
    from flag_cleanup import ts_scope

    binding = _module_binding(spec)
    if binding is not None:
        root = spec
        while root.parent is not None:
            root = root.parent
        name = _text(binding)
        uses = _references(root, name, binding) if len(ts_scope.bindings(root, name)) == 1 else None
        return uses is not None and all(_process_mention_ok(use) for use in uses)
    parent = _load_top(spec).parent
    if parent is not None and parent.type == "import_statement":
        return not any(c.type == "import_clause" for c in parent.named_children)  # `import 'process'`
    if parent is None or parent.type != "arguments":
        return False
    call = parent.parent
    if call is None or call.type != "call_expression":
        return False
    above = call.parent
    return (above is not None and above.type == "expression_statement") or _process_mention_ok(call)


def _this_by_name_only(cls: Node) -> bool:
    """Whether a class extends nothing and every ``this`` in it (nested
    functions included) is the object of a member by a fixed name
    (``this.x``, ``this.x(…)``, ``this.x = …``): never bare (``{ ...this
    }``, ``Object.values(this)``, ``for (k in this)``, ``f(this)``, ``return
    this``) nor indexed (``this[k]``), so nothing reads the instance's
    properties without naming them. A subclass or a method added through
    the prototype mentions the class's name, which
    :func:`_function_name_misused` refuses."""
    heritage = next((c for c in cls.children if c.type == "class_heritage"), None)
    if heritage is not None and any(c.type != "implements_clause" for c in heritage.named_children):
        return False
    for node in ts_syntax._walk(cls):
        if node.type != "this" or _in_type(node):
            continue
        parent = node.parent
        if parent is None or parent.type != "member_expression" or parent.child_by_field_name("object") != node:
            return False
    return True


def _handed_into_pattern(repo: "_Repo", path: str, name: Node, key: str) -> bool:
    """Whether the literal handing ``require`` under ``key`` goes straight
    into a destructuring of exactly that key: it is a positional argument
    (no spread in the list) of ``new C(…)`` or ``f(…)``, the callee one
    class or function declaration of the checkout
    (:func:`_only_declaration`), whose parameter at that index (the class's
    constructor's) is an object pattern naming ``key`` as ``{ key }``, with
    no rest, no computed key and no default; the function mentions no
    ``arguments``; a class's ``this`` is only ever ``this.name``
    (:func:`_this_by_name_only`), and the instance built is only used by
    name, in every file it is exported to (:func:`_instance_use_ok`).
    Nothing can then read the literal's values, or the instance's, without
    naming the key (``Object.values``, ``for…in``, a spread)."""
    literal = name.parent if name.type == "shorthand_property_identifier" else name.parent.parent
    arguments = literal.parent if literal is not None else None
    if arguments is None or arguments.type != "arguments":
        return False
    items = [c for c in arguments.named_children if c.type != "comment"]
    if literal not in items or any(i.type == "spread_element" for i in items):
        return False
    call = arguments.parent
    if call is not None and call.type == "new_expression":
        callee, kind = call.child_by_field_name("constructor"), "class_declaration"
    elif call is not None and call.type == "call_expression":
        callee, kind = call.child_by_field_name("function"), "function_declaration"
    else:
        return False
    if callee is None or callee.type != "identifier":
        return False
    declaration = _only_declaration(repo, path, _text(callee), kind)
    if declaration is not None and kind == "class_declaration":
        if not _this_by_name_only(declaration):
            return False
        body = declaration.child_by_field_name("body")
        constructors = [
            m for m in (body.named_children if body is not None else ())
            if m.type in ("method_definition", "method_signature") and _name_of(m) == "constructor"
        ]
        declaration = constructors[0] if len(constructors) == 1 and constructors[0].type == "method_definition" else None
    if declaration is None or _mentions_arguments(declaration):
        return False
    pattern = _parameter_at(declaration, items.index(literal))
    if pattern is None or pattern.type != "object_pattern":
        return False
    named = False
    for entry in (c for c in pattern.named_children if c.type != "comment"):
        if entry.type == "shorthand_property_identifier_pattern":
            named = named or _text(entry) == key
        elif entry.type == "pair_pattern":
            entry_key = entry.child_by_field_name("key")
            if entry_key is None or entry_key.type == "computed_property_name" or _decoded_name(entry_key) == key:
                return False  # a computed key may name it; a renamed one is not followed
        elif entry.type == "object_assignment_pattern":
            left = entry.child_by_field_name("left")
            if left is None or _text(left) == key:
                return False
        else:
            return False  # a rest element takes the key too
    if named and kind == "class_declaration":
        return _instance_use_ok(repo, str(Path(path).resolve()), call, key, set())
    return named


def _parameter_at(function: Node, index: int) -> Node | None:
    """The pattern of the parameter at ``index`` (a name or a destructuring),
    unwrapped from its TypeScript parameter; None when there is none, when
    it has a default or an accessibility modifier, or when a ``this``
    parameter or a rest comes first."""
    parameters = function.child_by_field_name("parameters")
    items = [c for c in parameters.named_children if c.type != "comment"] if parameters is not None else []
    if index >= len(items):
        return None
    for item in items[: index + 1]:
        pattern = item.child_by_field_name("pattern") if item.type in ("required_parameter", "optional_parameter") else item
        if pattern is None or pattern.type in ("this", "rest_pattern"):
            return None
    item = items[index]
    if item.type in ("identifier", "object_pattern"):
        return item
    if item.type != "required_parameter" or item.child_by_field_name("value") is not None:
        return None
    if any(c.type == "accessibility_modifier" or _text(c) == "readonly" for c in item.children):
        return None
    return item.child_by_field_name("pattern")


def _mentions_arguments(function: Node) -> bool:
    """Whether a function mentions ``arguments`` anywhere in it, nested
    functions included."""
    return any(n.type == "identifier" and _text(n) == "arguments" for n in ts_syntax._walk(function))


def _handed_key_misuse(repo: "_Repo", key: str, classes: frozenset[tuple[str, int]]) -> tuple[str, int, str] | None:
    """Where a property named ``key``, under which ``require`` is handed,
    is used other than :func:`_handed_key_use_ok` allows, anywhere; None
    when every use only calls it. ``classes`` are those it is handed into
    (:func:`_handed_classes`), the only ones that may store it."""
    cache = repo.__dict__.setdefault("_handed_key_misuse", {})
    if (key, classes) in cache:
        return cache[(key, classes)]
    found = None
    for path, tree in getattr(repo, "sources", ()):
        if key.encode() not in tree.text:  # root-text-ok: a membership test
            continue
        for node in ts_syntax._walk(tree):
            spelled = None
            if node.type in ("property_identifier", "shorthand_property_identifier", "shorthand_property_identifier_pattern"):
                spelled = _decoded_name(node)
            elif node.type in ("string", "template_string") and node.parent is not None and node.parent.type in (
                "pair", "pair_pattern", "subscript_expression"
            ):
                spelled = _decoded_string(node)
            if spelled == key and not _handed_key_use_ok(repo, path, tree, node, key, classes):
                found = (_shown(repo, str(Path(path).resolve())), node.start_point[0] + 1, ts_new.plain(_text(node.parent or node))[:80])
                break
        if found is not None:
            break
    cache[(key, classes)] = found
    return found


def _handed_key_use_ok(repo: "_Repo", path: str, tree: Node, node: Node, key: str, classes: frozenset[tuple[str, int]]) -> bool:
    """A use of the property ``key`` that only calls what it holds: a type's
    or a field declaration's name with no value; the pair handing
    ``require``; ``x.key(…)``; ``this.key`` passed positionally to a function
    that only calls it (:func:`_passed_to_only_caller`); ``this.key = key``
    from a parameter in the constructor or a method of one of ``classes``
    (:func:`_in_handed_method`); a parameter's ``{ key }``. The last two
    only when the name they bind is itself only called
    (:func:`_binding_only_called`)."""
    parent = node.parent
    if parent is None:
        return False
    if _in_type(node) or parent.type in ("property_signature", "method_signature"):
        return True
    if parent.type in _FIELD_NODES and node in (parent.child_by_field_name("name"), parent.child_by_field_name("property")):
        return parent.child_by_field_name("value") is None
    if parent.type == "pair" and parent.child_by_field_name("key") == node:
        value = parent.child_by_field_name("value")
        return value is not None and _unwrapped(value).type == "identifier" and _text(_unwrapped(value)) == "require"
    if node.type == "shorthand_property_identifier":
        return key == "require" and _text(node) == "require"
    if node.type == "shorthand_property_identifier_pattern":
        return _in_parameters(node) and _binding_only_called(repo, path, tree, key, classes)
    if parent.type == "member_expression" and parent.child_by_field_name("property") == node:
        above = parent.parent
        if above is not None and above.type == "call_expression" and above.child_by_field_name("function") == parent:
            return True
        obj = parent.child_by_field_name("object")
        if obj is not None and obj.type == "this" and above is not None and above.type == "arguments":
            return _passed_to_only_caller(repo, path, parent)
        if (
            above is not None and above.type == "assignment_expression" and above.child_by_field_name("left") == parent
            and obj is not None and obj.type == "this" and _in_handed_method(above, path, classes)
        ):
            right = above.child_by_field_name("right")
            right = _unwrapped(right) if right is not None else None
            return (
                right is not None and right.type == "identifier" and _text(right) == key
                and _binding_only_called(repo, path, tree, key, classes)
            )
    return False


def _in_parameters(node: Node) -> bool:
    """Whether a pattern sits in a function's parameter list."""
    current = node.parent
    while current is not None and current.type in ("object_pattern", "pair_pattern", "assignment_pattern", "required_parameter", "optional_parameter"):
        current = current.parent
    return current is not None and current.type == "formal_parameters"


def _binding_only_called(repo: "_Repo", path: str, tree: Node, name: str, classes: frozenset[tuple[str, int]]) -> bool:
    """Whether every binding of ``name`` in the file is a parameter (or a
    parameter's pattern) and every other mention only calls it, stores it
    as ``this.name = name`` in one of ``classes`` (:func:`_in_handed_method`)
    or passes it positionally to a function that only calls it
    (:func:`_passed_to_only_caller`)."""
    from flag_cleanup import ts_scope

    bound = ts_scope.bindings(tree, name)
    if not bound or not all(_in_parameters(b) or (b.parent is not None and b.parent.type == "formal_parameters") for b in bound):
        return False
    for node in ts_syntax._walk(tree):
        if node.type == "shorthand_property_identifier" and _text(node) == name:
            return False
        if node.type != "identifier" or _text(node) != name or node in bound:
            continue
        parent = node.parent
        if parent is not None and parent.type == "call_expression" and parent.child_by_field_name("function") == node:
            continue
        if parent is not None and parent.type == "arguments" and _passed_to_only_caller(repo, path, node):
            continue
        if parent is not None and parent.type == "assignment_expression" and parent.child_by_field_name("right") == node:
            left = parent.child_by_field_name("left")
            obj = left.child_by_field_name("object") if left is not None and left.type == "member_expression" else None
            if obj is not None and obj.type == "this" and _member_key(left) == name and _in_handed_method(parent, path, classes):
                continue
        return False
    return True


def _in_handed_method(node: Node, path: str, classes: frozenset[tuple[str, int]]) -> bool:
    """Whether ``this`` at ``node`` is an instance of one of ``classes``
    (``(path, start)``): the nearest enclosing function but arrows is a
    constructor or non-static method of that class's own body. Not a plain
    function's (it may be the global object), a static method's (the class)
    or a nested class's."""
    current = node.parent
    while current is not None:
        if current.type in _FUNCTION_NODES and current.type != "arrow_function":
            body = current.parent if current.type == "method_definition" else None
            if body is None or body.type != "class_body" or body.parent is None or any(_text(c) == "static" for c in current.children):
                return False
            return (str(Path(path).resolve()), body.parent.start_byte) in classes
        current = current.parent
    return False


def _passed_to_only_caller(repo: "_Repo", path: str, argument: Node) -> bool:
    """Whether ``argument`` is a positional argument (no spread anywhere in
    the list) of ``f(…)`` whose callee is exactly one function declaration
    in the checkout (:func:`_only_declaration`) and whose parameter
    at that index only ever calls it (:func:`_parameter_only_called`)."""
    arguments = argument.parent
    if arguments is None or arguments.type != "arguments":
        return False
    items = [c for c in arguments.named_children if c.type != "comment"]
    if argument not in items or any(i.type == "spread_element" for i in items):
        return False
    call = arguments.parent
    callee = call.child_by_field_name("function") if call is not None and call.type == "call_expression" else None
    if callee is None or callee.type != "identifier":
        return False
    declaration = _only_declaration(repo, path, _text(callee), "function_declaration")
    return declaration is not None and _parameter_only_called(declaration, items.index(argument))


def _only_declaration(repo: "_Repo", path: str, name: str, kind: str) -> Node | None:
    """The one ``kind`` declaration (``function_declaration`` or
    ``class_declaration``) ``name`` reaches from ``path``: declared in the
    same file, or imported by name, unaliased, from a relative specifier
    resolving to the file that declares and exports it, through unaliased
    re-exports from relative specifiers (``export { C } from './c'``).
    Never overloaded, and the name is never anything but declared, called or
    constructed, imported or exported unaliased anywhere
    (:func:`_function_name_misused`); None otherwise."""
    from flag_cleanup import ts_scope

    here = str(Path(path).resolve())
    tree = repo.tree(here)
    bound = ts_scope.bindings(tree, name) if tree is not None else []
    if len(bound) != 1 or bound[0].parent is None:
        return None
    holder = bound[0].parent
    if holder.type == "import_specifier" and holder.child_by_field_name("alias") is None:
        source, importer = _module_source(holder), here
        for _hop in range(5):
            if source is None or not source.startswith(("./", "../")):
                return None
            target = next((c for c in _module_candidates(importer, source) if c.is_file()), None)
            tree = repo.tree(str(target)) if target is not None else None
            if tree is None:
                return None
            bound = ts_scope.bindings(tree, name)
            if bound:
                break
            source, importer = _reexport_source(tree, name), str(target)
        else:
            return None
        if len(bound) != 1 or bound[0].parent is None or bound[0].parent.type != kind:
            return None
        holder = bound[0].parent
        if holder.parent is None or holder.parent.type != "export_statement":
            return None
    if holder.type != kind or holder.child_by_field_name("name") != bound[0]:
        return None
    if any(n.type == "function_signature" and _text(n.child_by_field_name("name") or n) == name for n in ts_syntax._walk(tree)):
        return None  # overloaded
    return None if _function_name_misused(repo, name) else holder


def _reexport_source(tree: Node, name: str) -> str | None:
    """The specifier a file re-exports ``name`` from unaliased (``export {
    name } from './x'``); None when it does not, or does so more than once."""
    found = [
        source for statement in tree.named_children if statement.type == "export_statement"
        and (source := _string_value(statement.child_by_field_name("source"))) is not None
        for spec in ts_syntax._walk(statement)
        if spec.type == "export_specifier" and spec.child_by_field_name("alias") is None
        and _text(spec.child_by_field_name("name") or spec) == name
    ]
    return found[0] if len(found) == 1 else None


def _function_name_misused(repo: "_Repo", name: str) -> bool:
    """Whether the name of a function or class a loader is passed to is
    anywhere more than declared, called (``f(…)``, ``ns.f(…)``),
    constructed (``new C(…)``), imported or exported unaliased, or named in
    a type: reassigned, aliased, extended, read as a value, or named by a
    string a call takes past its first argument (``stub(mod, 'f')``)."""
    cache = repo.__dict__.setdefault("_function_name_misused", {})
    if name in cache:
        return cache[name]
    misused = False
    for _path, tree in getattr(repo, "sources", ()):
        if name.encode() not in tree.text:  # root-text-ok: a membership test
            continue
        for node in ts_syntax._walk(tree):
            if node.type in ("string", "template_string"):
                parent = node.parent
                if parent is not None and _decoded_string(node) == name and (
                    parent.type in ("pair", "subscript_expression")
                    or (parent.type == "arguments" and _call_items_of(parent.parent)[:1] != [node])
                ):
                    misused = True  # `stub(mod, 'name')`; a first argument names a test (`describe('C')`)
                    break
                continue
            if node.type not in (
                "identifier", "property_identifier", "shorthand_property_identifier", "shorthand_property_identifier_pattern"
            ) or _decoded_name(node) != name:
                continue
            parent = node.parent
            if parent is None or _in_type(node):
                continue
            if parent.type in ("function_declaration", "class_declaration") and parent.child_by_field_name("name") == node:
                continue
            if parent.type == "new_expression" and parent.child_by_field_name("constructor") == node:
                continue
            if parent.type in ("import_specifier", "export_specifier") and parent.child_by_field_name("alias") is None:
                continue
            if parent.type == "call_expression" and parent.child_by_field_name("function") == node:
                continue
            if (
                parent.type == "member_expression" and parent.child_by_field_name("property") == node
                and parent.parent is not None and parent.parent.type == "call_expression"
                and parent.parent.child_by_field_name("function") == parent
            ):
                continue
            misused = True
            break
        if misused:
            break
    cache[name] = misused
    return misused


def _parameter_only_called(declaration: Node, index: int) -> bool:
    """Whether the parameter at ``index`` is a plain name (no pattern,
    default, rest or ``this`` parameter in the list before it), bound once
    in the function, every other mention of it inside is the callee of a
    direct call, and the function mentions no ``arguments``."""
    from flag_cleanup import ts_scope

    parameters = declaration.child_by_field_name("parameters")
    items = [c for c in parameters.named_children if c.type != "comment"] if parameters is not None else []
    if index >= len(items):
        return False
    for item in items[: index + 1]:
        pattern = item.child_by_field_name("pattern") if item.type in ("required_parameter", "optional_parameter") else item
        if pattern is None or pattern.type in ("this", "rest_pattern"):
            return False  # a `this` parameter shifts the index; a rest swallows it
    parameter = items[index]
    if parameter.type == "identifier":
        binder = parameter
    elif parameter.type == "required_parameter" and parameter.child_by_field_name("value") is None:
        binder = parameter.child_by_field_name("pattern")
    else:
        return False
    name = _text(binder)
    if len(ts_scope.bindings(declaration, name)) != 1 or _mentions_arguments(declaration):
        return False  # `arguments[1]` reads the parameter by position
    for node in ts_syntax._walk(declaration):
        if node.type in ("shorthand_property_identifier", "shorthand_property_identifier_pattern") and _text(node) == name:
            return False
        if node.type != "identifier" or _text(node) != name or node == binder or _in_type(node):
            continue
        parent = node.parent
        if parent is None or parent.type != "call_expression" or parent.child_by_field_name("function") != node:
            return False
    return True


def _module_binding(spec: Node) -> Node | None:
    """The name a module is bound to whole: ``const vm = require('vm')``,
    ``import vm from 'vm'``, ``import * as vm from 'vm'``; None for any
    other load (a destructuring, a named import, a load not bound)."""
    spec = _load_top(spec)
    parent = spec.parent
    if parent is not None and parent.type == "import_statement":
        clause = next((c for c in parent.named_children if c.type == "import_clause"), None)
        parts = [c for c in clause.named_children if c.type != "comment"] if clause is not None else []
        if len(parts) != 1:
            return None
        if parts[0].type == "identifier":
            return parts[0]
        if parts[0].type == "namespace_import":
            return next((c for c in parts[0].named_children if c.type == "identifier"), None)
        return None
    if parent is None or parent.type != "arguments" or [c for c in parent.named_children if c.type != "comment"] != [spec]:
        return None
    call = parent.parent
    callee = call.child_by_field_name("function") if call is not None and call.type == "call_expression" else None
    if callee is None or callee.type != "identifier" or _text(callee) != "require":
        return None
    declarator = call.parent
    name = declarator.child_by_field_name("name") if declarator is not None and declarator.type == "variable_declarator" else None
    return name if name is not None and name.type == "identifier" and declarator.child_by_field_name("value") == call else None


#: ``vm`` members a judged literal may be run through, in a context of its own.
_VM_CODE_MEMBERS = frozenset({"Script", "runInContext", "runInNewContext"})


def _vm_load_ok(repo: "_Repo", here: str, spec: Node, closed: frozenset[str]) -> bool:
    """Whether a load of ``vm`` runs only literal code in contexts of its
    own: the module is bound whole once, and every use of that name is
    ``vm.createContext(…)``, or ``vm.runInContext``/``vm.runInNewContext``/
    ``new vm.Script`` of ONE plain string literal that parses and passes the
    repository-wide checks itself (:func:`_vm_code_ok`), the script held by
    a name only run with ``runInContext``/``runInNewContext``
    (:func:`_script_held_ok`). ``runInThisContext``, ``compileFunction``,
    ``SourceTextModule``, other code and ``vm`` handed on refuse."""
    from flag_cleanup import ts_scope

    binding = _module_binding(spec)
    if binding is None:
        return False
    root = spec
    while root.parent is not None:
        root = root.parent
    name = _text(binding)
    if len(ts_scope.bindings(root, name)) != 1:
        return False
    uses = _references(root, name, binding)
    if uses is None:
        return False
    for use in uses:
        member = use.parent
        if member is None or member.type != "member_expression" or member.child_by_field_name("object") != use:
            return False
        key = _member_key(member)
        outer = member.parent
        if outer is None or not (
            (outer.type == "call_expression" and outer.child_by_field_name("function") == member)
            or (outer.type == "new_expression" and outer.child_by_field_name("constructor") == member and key == "Script")
        ):
            return False
        if key == "createContext":
            if not _sandbox_ok(outer, 0):
                return False
            continue
        if key not in _VM_CODE_MEMBERS or not _vm_code_ok(repo, here, outer, closed):
            return False
        if key == "runInNewContext" and not _sandbox_ok(outer, 1):
            return False
        if key == "runInContext" and not _context_ok(_call_items_of(outer)[1:2], name, root, _call_items_of(outer)[0]):
            return False
        if key == "Script" and not _script_held_ok(outer, name):
            return False
    return True


def _literal_sandbox(node: Node) -> bool:
    """An object literal every value of which is a literal (a string, a
    number, ``true``, ``false``, ``null``, a template with no
    substitution), under plain keys: ``{}``, ``{ n: 1 }``. A host object
    or function in a context is a way back to this realm."""
    node = _unwrapped(node)
    if node.type != "object":
        return False
    for entry in (c for c in node.named_children if c.type != "comment"):
        if entry.type != "pair":
            return False
        key = entry.child_by_field_name("key")
        value = entry.child_by_field_name("value")
        if key is None or key.type == "computed_property_name" or value is None:
            return False
        value = _unwrapped(value)
        if value.type not in ("string", "number", "true", "false", "null") and not (
            value.type == "template_string" and _decoded_string(value) is not None
        ):
            return False
    return True


def _sandbox_ok(call: Node, index: int) -> bool:
    """A ``vm`` call's context object at ``index``: absent, or a
    :func:`_literal_sandbox`."""
    items = _call_items_of(call)
    return len(items) <= index or _literal_sandbox(items[index])


def _context_ok(given: list[Node], vm_name: str, root: Node, code: Node | None = None) -> bool:
    """A context a literal is run in: ``vm.createContext(<sandbox>)`` itself,
    or a name every binding of which is one (``let c; c =
    vm.createContext({})``), the sandbox absent or a
    :func:`_literal_sandbox`, and every other mention of which hands it as
    a context or writes a member of it (:func:`_context_writes`); when
    anything is written, the code run (``code``) must keep to
    :func:`_plain_vm_code`."""
    from flag_cleanup import ts_scope

    if len(given) != 1:
        return False

    def created(value: Node | None) -> bool:
        value = _unwrapped(value) if value is not None else None
        callee = value.child_by_field_name("function") if value is not None and value.type == "call_expression" else None
        obj = callee.child_by_field_name("object") if callee is not None and callee.type == "member_expression" else None
        return (
            obj is not None and obj.type == "identifier" and _text(obj) == vm_name
            and _member_key(callee) == "createContext" and _sandbox_ok(value, 0)
        )

    node = _unwrapped(given[0])
    if created(node):
        return True
    if node.type != "identifier":
        return False
    bound = ts_scope.bindings(root, _text(node))
    if not bound:
        return False
    for binder in bound:
        above = binder.parent
        if above is not None and above.type == "variable_declarator" and above.child_by_field_name("name") == binder:
            value = above.child_by_field_name("value")
            if value is not None and not created(value):
                return False
        elif above is not None and above.type == "assignment_expression" and above.child_by_field_name("left") == binder:
            if not created(above.child_by_field_name("right")):
                return False
        else:
            return False
    written = _context_writes(root, _text(node), vm_name)
    if written is None:
        return False
    return not written or (code is not None and _plain_vm_code(code, written))


def _vm_code_ok(repo: "_Repo", here: str, call: Node, closed: frozenset[str]) -> bool:
    """Whether a ``vm`` call's code is one plain string literal, escapes
    decoded, that parses and that :func:`_repo_wide_violations` passes."""
    arguments = call.child_by_field_name("arguments")
    items = [c for c in arguments.named_children if c.type != "comment"] if arguments is not None else []
    if not items or items[0].type != "string":
        return False
    code = _decoded_string(items[0])
    if code is None:
        return False
    parsed = ts_syntax._parser("js").parse(code.encode()).root_node
    if parsed.has_error or any(
        n.type == "import" or (n.type == "identifier" and _text(n) in _VM_CODE_HOST_NAMES) for n in ts_syntax._walk(parsed)
    ):
        return False
    return next(_repo_wide_violations(repo, here, parsed, closed), None) is None


#: Names literal ``vm`` code may not mention: the ways back to this realm's
#: loader and globals.
_VM_CODE_HOST_NAMES = frozenset({"require", "module", "process", "globalThis"})


def _script_held_ok(new: Node, vm_name: str) -> bool:
    """Whether a ``new vm.Script(…)`` is held by a name whose every write is
    such a script and whose every other mention runs it in a context of its
    own (``s.runInContext(…)``, ``s.runInNewContext(…)``) or only tests it
    (``if (!s)``)."""
    parent = new.parent
    if parent is not None and parent.type == "variable_declarator" and parent.child_by_field_name("value") == new:
        holder = parent.child_by_field_name("name")
    elif parent is not None and parent.type == "assignment_expression" and parent.child_by_field_name("right") == new:
        holder = parent.child_by_field_name("left")
    else:
        return False
    if holder is None or holder.type != "identifier":
        return False
    root = new
    while root.parent is not None:
        root = root.parent
    name = _text(holder)

    if not _holds_scripts(root, name, vm_name):
        return False
    for node in ts_syntax._walk(root):
        if node.type == "shorthand_property_identifier" and _text(node) == name:
            return False
        if node.type != "identifier" or _text(node) != name:
            continue
        above = node.parent
        if above is None or above.type in ("variable_declarator", "assignment_expression") and (
            above.child_by_field_name("name") == node or above.child_by_field_name("left") == node
        ):
            continue  # a binding, judged above
        if above.type == "member_expression" and above.child_by_field_name("object") == node:
            call = above.parent
            if call is None or call.type != "call_expression" or call.child_by_field_name("function") != above:
                return False
            if _member_key(above) == "runInContext" and _context_ok(_call_items_of(call)[:1], vm_name, root, _call_items_of(new)[0]):
                continue
            if _member_key(above) == "runInNewContext" and _sandbox_ok(call, 0):
                continue
            return False
        if above.type == "unary_expression" and _text(above.children[0]) == "!":
            continue
        if above.type == "parenthesized_expression" and above.parent is not None and above.parent.type in (
            "if_statement", "while_statement"
        ):
            continue
        return False
    return True


def _vm_script(value: Node | None, vm_name: str) -> bool:
    """``new vm.Script(…)``, ``vm`` the name the module is bound to."""
    value = _unwrapped(value) if value is not None else None
    ctor = value.child_by_field_name("constructor") if value is not None and value.type == "new_expression" else None
    obj = ctor.child_by_field_name("object") if ctor is not None and ctor.type == "member_expression" else None
    return obj is not None and obj.type == "identifier" and _text(obj) == vm_name and _member_key(ctor) == "Script"


def _holds_scripts(root: Node, name: str, vm_name: str) -> bool:
    """Whether every binding of ``name`` in the file declares it bare or
    with a :func:`_vm_script`, or assigns it one."""
    from flag_cleanup import ts_scope

    bound = ts_scope.bindings(root, name)
    if not bound:
        return False
    for binder in bound:
        above = binder.parent
        if above is not None and above.type == "variable_declarator" and above.child_by_field_name("name") == binder:
            value = above.child_by_field_name("value")
            if value is not None and not _vm_script(value, vm_name):
                return False
        elif above is not None and above.type == "assignment_expression" and above.child_by_field_name("left") == binder:
            if not _vm_script(above.child_by_field_name("right"), vm_name):
                return False
        else:
            return False
    return True


def _context_writes(root: Node, name: str, vm_name: str) -> set[str] | None:
    """The members a name holding a context is written under (``ctx.k =
    v``, ``v`` a literal, ``undefined`` or a parameter of the function
    around: :func:`_context_value_ok`); None when the name appears any other
    way than bound or handed as the context of ``vm.runInContext(code,
    ctx)`` or ``script.runInContext(ctx)``: read, tested, handed on,
    written under a computed key."""
    written: set[str] = set()
    for node in ts_syntax._walk(root):
        if node.type in ("shorthand_property_identifier", "shorthand_property_identifier_pattern") and _text(node) == name:
            return None
        if node.type != "identifier" or _text(node) != name or _in_type(node):
            continue
        above = node.parent
        if above is None:
            return None
        if (above.type == "variable_declarator" and above.child_by_field_name("name") == node) or (
            above.type == "assignment_expression" and above.child_by_field_name("left") == node
        ):
            continue  # a binding, judged by the caller
        if above.type == "arguments" and _context_argument(above, node, vm_name, root):
            continue
        if above.type == "member_expression" and above.child_by_field_name("object") == node:
            key = _member_key(above)
            assignment = above.parent
            if (
                key is not None and assignment is not None and assignment.type == "assignment_expression"
                and assignment.child_by_field_name("left") == above
                and _context_value_ok(assignment.child_by_field_name("right"))
            ):
                written.add(key)
                continue
        return None
    return written


def _context_argument(arguments: Node, node: Node, vm_name: str, root: Node) -> bool:
    """Whether ``node`` is the context ``vm.runInContext(code, ctx)`` (second
    argument) or ``script.runInContext(ctx)`` (first, the receiver a name
    only ever holding scripts: :func:`_holds_scripts`) runs in."""
    call = arguments.parent
    callee = call.child_by_field_name("function") if call is not None and call.type == "call_expression" else None
    if callee is None or callee.type != "member_expression" or _member_key(callee) != "runInContext":
        return False
    receiver = _unwrapped(callee.child_by_field_name("object"))
    if receiver.type != "identifier":
        return False
    items = _call_items_of(call)
    if _text(receiver) == vm_name:
        return items[1:2] == [node]
    return items[:1] == [node] and _holds_scripts(root, _text(receiver), vm_name)


def _context_value_ok(value: Node | None) -> bool:
    """A value a context member may be written: a literal (a string, a
    number, a regular expression, ``true``, ``false``, ``null``, a template
    with no substitution), ``undefined``, or a parameter of the function the
    write is in (:func:`_enclosing_parameter`)."""
    if value is None:
        return False
    value = _unwrapped(value)
    if value.type in ("string", "number", "regex", "true", "false", "null"):
        return True
    if value.type == "template_string":
        return _decoded_string(value) is not None
    if _text(value) == "undefined" and value.type in ("undefined", "identifier"):
        return _free_at(value, "undefined")
    return value.type == "identifier" and _enclosing_parameter(value)


def _enclosing_parameter(mention: Node) -> bool:
    """Whether the only binding covering ``mention`` is a plain parameter of
    the innermost function around it."""
    from flag_cleanup import ts_scope

    function = mention.parent
    while function is not None and function.type not in _FUNCTION_NODES:
        function = function.parent
    if function is None:
        return False
    root = function
    while root.parent is not None:
        root = root.parent
    name = _text(mention)
    covering = [
        binder for binder in ts_scope.bindings(root, name)
        if (scope := _binding_scope(binder, root)) is not None
        and scope.start_byte <= mention.start_byte and mention.end_byte <= scope.end_byte
    ]
    if len(covering) != 1:
        return False
    binder = covering[0]
    holder = binder.parent
    if holder is not None and holder.type in ("required_parameter", "optional_parameter"):
        if holder.child_by_field_name("pattern") != binder or holder.child_by_field_name("value") is not None:
            return False
        holder = holder.parent
    if holder == function and function.type == "arrow_function":
        return function.child_by_field_name("parameter") == binder
    return holder is not None and holder.type == "formal_parameters" and holder.parent == function


#: The members restricted ``vm`` code may read or call on what a context
#: is handed: string, regular-expression and array methods that run no text
#: and reach no constructor.
_PLAIN_VM_MEMBERS = frozenset({
    "match", "matchAll", "replace", "replaceAll", "test", "exec", "split", "slice", "indexOf", "includes",
    "startsWith", "endsWith", "trim", "toLowerCase", "toUpperCase", "length", "map", "filter", "join",
})


def _plain_vm_code(literal: Node, written: set[str]) -> bool:
    """Whether code run in a context the host writes values into stays in a
    grammar that cannot turn them into a way back to this realm: its free
    names are only the members written; literals (regular expressions
    included); members by a fixed name of :data:`_PLAIN_VM_MEMBERS`; an
    index by a number literal; calls; ``Array`` only as ``Array.from(x)`` or
    ``Array.from(x, <arrow>)``; an arrow with plain-name parameters (bound
    in it) and one expression for its body. No function, class, ``new``,
    assignment, ``this``, operator, spread or template tag."""
    code = _decoded_string(_unwrapped(literal))
    if code is None:
        return False
    parsed = ts_syntax._parser("js").parse(code.encode()).root_node
    if parsed.has_error:
        return False

    def ok(node: Node, bound: frozenset[str]) -> bool:
        kind = node.type
        if kind == "comment":
            return True
        if kind in ("program", "expression_statement", "parenthesized_expression"):
            return all(ok(c, bound) for c in node.named_children)
        if kind in ("string", "number", "regex", "true", "false", "null"):
            return True
        if kind == "template_string":
            return _decoded_string(node) is not None
        if kind == "identifier":
            return _text(node) in bound or _text(node) in written
        if kind == "member_expression":
            obj = node.child_by_field_name("object")
            prop = node.child_by_field_name("property")
            return (
                obj is not None and prop is not None and prop.type == "property_identifier"
                and not any(c.type == "optional_chain" for c in node.children)
                and _text(prop) in _PLAIN_VM_MEMBERS and ok(obj, bound)
            )
        if kind == "subscript_expression":
            obj = node.child_by_field_name("object")
            index = node.child_by_field_name("index")
            return (
                obj is not None and index is not None and index.type == "number"
                and not any(c.type == "optional_chain" for c in node.children) and ok(obj, bound)
            )
        if kind == "call_expression":
            callee = node.child_by_field_name("function")
            arguments = node.child_by_field_name("arguments")
            if callee is None or arguments is None or arguments.type != "arguments":
                return False  # a template tag
            if any(c.type == "optional_chain" for c in node.children):
                return False
            items = [c for c in arguments.named_children if c.type != "comment"]
            holder = callee.child_by_field_name("object") if callee.type == "member_expression" else None
            if (
                holder is not None and holder.type == "identifier" and _text(holder) == "Array"
                and "Array" not in bound and "Array" not in written
            ):
                return (
                    _text(callee.child_by_field_name("property") or callee) == "from"
                    and 1 <= len(items) <= 2 and (len(items) == 1 or items[1].type == "arrow_function")
                    and all(ok(i, bound) for i in items)
                )
            return ok(callee, bound) and all(ok(i, bound) for i in items)
        if kind == "arrow_function":
            body = node.child_by_field_name("body")
            if body is None or body.type == "statement_block" or any(_text(c) == "async" for c in node.children):
                return False
            single = node.child_by_field_name("parameter")
            if single is not None:
                names = [single]
            else:
                parameters = node.child_by_field_name("parameters")
                names = [c for c in parameters.named_children if c.type != "comment"] if parameters is not None else []
                names = [
                    n.child_by_field_name("pattern") if n.type == "required_parameter" and n.child_by_field_name("value") is None else n
                    for n in names
                ]
            if any(n is None or n.type != "identifier" for n in names):
                return False  # a default, a pattern, a rest
            return ok(body, bound | {_text(n) for n in names})
        return False

    return ok(parsed, frozenset())


def _create_require_only(spec: Node) -> bool:
    """Whether a load of ``module`` takes exactly ``createRequire``
    (``import { createRequire } from 'node:module'``, ``const {
    createRequire } = require('module')``), bound once, its every call held
    by a name bound once and only called (``req('./x')``): no ``.cache``,
    ``.resolve``, ``.main`` or ``.extensions``, never handed on."""
    from flag_cleanup import ts_scope

    parent = _load_top(spec).parent
    binding = None
    if parent is not None and parent.type == "import_statement":
        clause = next((c for c in parent.named_children if c.type == "import_clause"), None)
        parts = [c for c in clause.named_children if c.type != "comment"] if clause is not None else []
        if len(parts) == 1 and parts[0].type == "named_imports":
            specifiers = [c for c in parts[0].named_children if c.type == "import_specifier"]
            if len(specifiers) == 1 and specifiers[0].child_by_field_name("alias") is None:
                binding = specifiers[0].child_by_field_name("name")
    elif parent is not None and parent.type == "arguments":
        call = parent.parent
        callee = call.child_by_field_name("function") if call is not None and call.type == "call_expression" else None
        declarator = call.parent if call is not None else None
        pattern = declarator.child_by_field_name("name") if declarator is not None and declarator.type == "variable_declarator" else None
        if callee is not None and _text(callee) == "require" and pattern is not None and pattern.type == "object_pattern":
            entries = [c for c in pattern.named_children if c.type != "comment"]
            if len(entries) == 1 and entries[0].type == "shorthand_property_identifier_pattern":
                binding = entries[0]
    if binding is None or _text(binding) != "createRequire":
        return False
    root = spec
    while root.parent is not None:
        root = root.parent
    if len(ts_scope.bindings(root, "createRequire")) != 1:
        return False
    uses = _references(root, "createRequire", binding)
    if uses is None:
        return False
    for use in uses:
        call = use.parent
        if call is None or call.type != "call_expression" or call.child_by_field_name("function") != use:
            return False
        if _resolve_called(call):
            continue  # `createRequire(p).resolve(name)`: a path, nothing loaded
        declarator = call.parent
        made = declarator.child_by_field_name("name") if declarator is not None and declarator.type == "variable_declarator" else None
        if made is None or made.type != "identifier" or declarator.child_by_field_name("value") != call:
            return False
        if len(ts_scope.bindings(root, _text(made))) != 1:
            return False
        calls = _references(root, _text(made), made)
        if calls is None or any(
            not _resolve_called(c)
            and (c.parent is None or c.parent.type != "call_expression" or c.parent.child_by_field_name("function") != c)
            for c in calls
        ):
            return False
    return True


def _resolve_called(made: Node) -> bool:
    """``made.resolve(…)`` called directly: ``.resolve`` only, never
    ``.resolve.paths``, ``.cache``, ``.main`` or ``.extensions``."""
    member = made.parent
    if member is None or member.type != "member_expression" or member.child_by_field_name("object") != made:
        return False
    if member.child_by_field_name("property") is None or _member_key(member) != "resolve":
        return False
    call = member.parent
    return call is not None and call.type == "call_expression" and call.child_by_field_name("function") == member


def _load_position(string: Node) -> bool:
    """Whether a string is where a loader takes its specifier: any call's
    argument (whatever is called: an alias of ``require`` too), an import
    or re-export source, ``import x = require(…)``; parentheses and type
    wrappers around the string are seen through."""
    parent = _load_top(string).parent
    return parent is not None and parent.type in ("arguments", "import_statement", "export_statement", "import_require_clause")


def _one_string_argument(call: Node) -> bool:
    """One argument, a plain string once parentheses and type wrappers are
    unwrapped (``require(('vm'))``)."""
    items = _call_items_of(call)
    return len(items) == 1 and _unwrapped(items[0]).type == "string"


def _shifted_require_specifier(string: Node) -> bool:
    """Whether a string is the specifier of ``require.call(t, s)`` or, in an
    array, of ``require.apply(t, [s])``."""
    top = _load_top(string)
    holder = top.parent
    if holder is not None and holder.type == "array":
        holder = holder.parent
    if holder is None or holder.type != "arguments":
        return False
    call = holder.parent
    callee = call.child_by_field_name("function") if call is not None and call.type == "call_expression" else None
    callee = _unwrapped(callee) if callee is not None else None
    if callee is None or callee.type != "member_expression" or _member_key(callee) not in ("call", "apply"):
        return False
    owner = _unwrapped(callee.child_by_field_name("object"))
    return owner.type == "identifier" and _text(owner) == "require"


def _load_top(node: Node) -> Node:
    """``node`` with the parentheses and type wrappers around it
    (``(('vm'))``, ``'vm' as const``): what a loader actually receives."""
    while node.parent is not None and node.parent.type in _SEE_THROUGH:
        node = node.parent
    return node


def _plain_import_argument(call: Node) -> bool:
    """``import()`` of one plain string literal naming a relative file or a
    bare package (``import('./x.js')``, ``import('pkg/sub')``): not a
    template, a concatenation, a name, or a ``data:``, ``http(s):`` or
    ``blob:`` URL, which may run any text as code."""
    if not _one_string_argument(call):
        return False
    spec = _decoded_string(_unwrapped(_call_items_of(call)[0])) or ""
    if spec.startswith(("./", "../")):
        return True
    return not spec.startswith(("/", "#")) and ":" not in spec.removeprefix("node:") and _package_name(spec) is not None


def _require_made_here(name: Node) -> bool:
    """Whether ``name`` is the binding of ``const require =
    createRequire(import.meta.url)``: Node's own ``createRequire`` (imported
    unaliased from ``module``/``node:module`` or destructured from a load of
    it, the only binding of that name in the file), handed exactly
    ``import.meta.url`` where nothing writes ``import.meta`` or hands it on,
    held by a ``const`` that is not exported and the file's only binding of
    ``require``. That ``require`` resolves every specifier as this file's own
    would, so each of its uses is judged as one of ``require``'s, and the
    load of ``module`` is judged as always (:func:`_create_require_only`).
    A renamed or namespaced ``createRequire``, any other base (``__filename``
    in an ES module is the global object's), a ``let`` or an export is not
    this binding."""
    from flag_cleanup import ts_driven_clients as dc

    declarator = name.parent
    if (
        declarator is None or declarator.type != "variable_declarator"
        or declarator.child_by_field_name("name") != name
    ):
        return False
    declaration = declarator.parent
    if (
        declaration is None or declaration.type != "lexical_declaration"
        or not any(c.type == "const" for c in declaration.children)
        or (declaration.parent is not None and declaration.parent.type == "export_statement")
    ):
        return False
    call = dc._stripped(declarator.child_by_field_name("value"))
    if call is None or call.type != "call_expression":
        return False
    root = name
    while root.parent is not None:
        root = root.parent
    callee = call.child_by_field_name("function")
    if callee is None or callee.type != "identifier" or not dc._create_require_callee(callee, root):
        return False
    if sum(1 for b in ts_syntax.all_binding_nodes(root) if _text(b) == "require") != 1:
        return False
    arguments = mock_stubs.ts_arguments(call)
    if len(arguments) != 1:
        return False
    base = dc._stripped(arguments[0])
    if base is None or base.type != "member_expression":
        return False
    prop = base.child_by_field_name("property")
    return (
        dc._import_meta(dc._stripped(base.child_by_field_name("object")))
        and prop is not None and _text(prop) == "url"
        and dc._meta_untouched(root)
    )


def _loader_use_inert(name: Node) -> bool:
    """Whether a ``require`` or ``module`` mention is one of the uses that
    hand no module and run no text: ``require(…)`` called directly,
    ``module.exports`` (and its members), and the registry's inert forms
    (``Object.keys(require.cache)``, ``delete require.cache[k]``,
    ``require.main === module``). Anything else (``const r = require``,
    ``{ cache } = require``, ``require.extensions``, ``require.resolve``,
    ``module._compile``, ``module.require``, ``typeof module``) is not."""
    parent = name.parent
    if parent is None:
        return False
    if _text(name) == "require":
        if parent.type == "call_expression" and parent.child_by_field_name("function") == name:
            return True
        if parent.type == "member_expression" and parent.child_by_field_name("object") == name:
            key = _member_key(parent)
            return key in ("cache", "main") and _registry_inert(parent, "require", key)
        return False
    if parent.type == "member_expression" and parent.child_by_field_name("object") == name:
        return _member_key(parent) == "exports"
    if parent.type == "binary_expression" and _text(parent.child_by_field_name("operator")) in ("===", "!=="):
        left, right = parent.child_by_field_name("left"), parent.child_by_field_name("right")
        other = right if left == name else left
        return other is not None and other.type == "member_expression" and _text(other).replace(" ", "") == "require.main"
    return False


def _registry_keys_use(name: Node) -> bool:
    """Whether a ``require`` mention is the ``require.cache`` of
    ``Object.keys(require.cache)``."""
    parent = name.parent
    return (
        parent is not None
        and parent.type == "member_expression"
        and _member_key(parent) == "cache"
        and parent.parent is not None
        and parent.parent.type == "arguments"
    )


def _called_member(name: Node) -> Node | None:
    """The member a property name or a subscript's string keys, when that
    member is called (``Object.defineProperty(…)``, ``Reflect["defineProperty"](…)``)."""
    parent = name.parent
    if parent is None:
        return None
    if parent.type == "member_expression" and parent.child_by_field_name("property") == name:
        member = parent
    elif parent.type == "subscript_expression" and parent.child_by_field_name("index") == name:
        member = parent
    else:
        return None
    call = member.parent
    if call is None or call.type != "call_expression" or call.child_by_field_name("function") != member:
        return None
    return member


def _call_items(member: Node) -> list[Node]:
    arguments = member.parent.child_by_field_name("arguments")
    return [c for c in arguments.named_children if c.type != "comment"] if arguments is not None else []


def _defines_nothing(name: Node) -> bool:
    """Whether a define primitive's name is a non-shorthand pair's key or a
    method's name (a Proxy handler's ``defineProperty(t, k) {…}`` trap): it
    names a new member and refers to nothing. Not a pattern's key, a
    shorthand (``{ defineProperty }`` reads a binding) or a computed key."""
    parent = name.parent
    if parent is None:
        return False
    if parent.type == "pair":
        return parent.child_by_field_name("key") == name
    return parent.type == "method_definition" and parent.child_by_field_name("name") == name


def _define_key(node: Node | None) -> str | None:
    """A define's key read as a string literal or a template with no
    substitution, escapes decoded; None for anything else."""
    return _decoded_string(_unwrapped(node)) if node is not None else None


def _judged_define(name: Node, spelled: str, closed: frozenset[str]) -> bool:
    """Whether a mention of a define primitive is a call that cannot install
    an accessor an instance inherits: ``defineProperty(t, k, D)`` with ``k``
    a literal outside ``closed`` and any ``D``, or with ``D`` a
    :func:`_value_descriptor`; ``defineProperties(t, { k: D, … })`` judged
    per entry the same way (:func:`_value_descriptors`); ``setPrototypeOf``
    by :func:`_judged_set_prototype`."""
    if spelled == "setPrototypeOf":
        return _judged_set_prototype(name)
    if spelled in _NEVER_DEFINES:
        return False
    member = _called_member(name)
    if member is None:
        return False
    items = _call_items(member)
    if spelled == "defineProperty":
        if len(items) < 3:
            return False
        key = _define_key(items[1])
        if key is not None:
            return key not in closed or _value_descriptor(items[2])
        return _value_descriptor(items[2]) or _fresh_define_target(items[0])
    if len(items) < 2:
        return False
    return _value_descriptors(items[1], closed) or (
        _fresh_define_target(items[0]) and _computed_descriptors(items[1], closed)
    )


def _fresh_define_target(node: Node) -> bool:
    """Whether a define's target cannot be ``Object.prototype`` or an object
    the read's class reaches when it is built: an object or array literal
    written as the argument, or ``C.prototype`` by a fixed name where ``C``
    is the file's only binding of that name, a class declaration's (not an
    ambient ``declare class``, which emits nothing), never written, in a
    file with no ``with``. A class's ``prototype`` is its own
    new object and cannot be replaced. The read's class extends nothing, so
    its instances inherit from its own prototype and ``Object.prototype``
    alone, and any file that can reach that class is held to the stricter
    list, where a define never passes. Only a define by a computed key (or
    by keys spread in) relies on this: a literal key the read relies on
    still refuses on any target."""
    from flag_cleanup.ts_table_importers import _written

    node = _unwrapped(node)
    if node.type in ("object", "array"):
        return True
    if node.type != "member_expression" or _member_key(node) != "prototype":
        return False
    prop = node.child_by_field_name("property")
    owner = _unwrapped(node.child_by_field_name("object"))
    if prop is None or prop.type != "property_identifier" or owner.type != "identifier":
        return False
    name = _text(owner)
    root = node
    while root.parent is not None:
        root = root.parent
    bound = [b for b in ts_syntax.all_binding_nodes(root) if _text(b) == name]
    if len(bound) != 1:
        return False
    declaration = bound[0].parent
    if declaration is None or declaration.type != "class_declaration" or declaration.child_by_field_name("name") != bound[0]:
        return False
    ancestor = declaration.parent
    while ancestor is not None:
        if ancestor.type == "ambient_declaration":
            return False  # `declare class C {}` emits nothing: `C` is whatever global holds the name
        ancestor = ancestor.parent
    for other in ts_syntax._walk(root):
        if other.type == "with_statement":
            return False
        if other.type in ("identifier", "shorthand_property_identifier_pattern") and _text(other) == name and _written(other):
            return False
    return True


def _computed_descriptors(node: Node, closed: frozenset[str]) -> bool:
    """A ``defineProperties`` map for a :func:`_fresh_define_target`: an
    object literal whose entries are spread in or keyed by a computed name
    (any descriptor), or keyed by a plain name outside ``closed`` (a
    :func:`_value_descriptor` for one inside it), never ``__proto__``."""
    node = _unwrapped(node)
    if node.type != "object":
        return False
    for entry in node.named_children:
        if entry.type in ("comment", "spread_element"):
            continue
        if entry.type == "shorthand_property_identifier":
            if _decoded_name(entry) in closed or _decoded_name(entry) == "__proto__":
                return False
            continue
        if entry.type not in ("pair", "method_definition"):
            return False
        key = entry.child_by_field_name("key" if entry.type == "pair" else "name")
        if key is None:
            return False
        if key.type == "computed_property_name":
            continue
        if key.type in ("string", "template_string"):
            name = _decoded_string(key)
        elif key.type == "property_identifier":
            name = _decoded_name(key)
        else:
            return False
        if name is None or name == "__proto__":
            return False
        value = entry.child_by_field_name("value") if entry.type == "pair" else None
        if name in closed and (value is None or not _value_descriptor(value)):
            return False
    return True


def _judged_set_prototype(name: Node) -> bool:
    """``Object.setPrototypeOf(F, …)`` or ``Reflect.setPrototypeOf(F, …)``
    where ``F`` is the name of a function or class declaration, bound
    nowhere else in the file (no parameter, no reassignment, no shadow), and
    the call lies in the declaration's scope: it re-parents that function,
    never a class's prototype or an instance (``Object.prototype`` cannot be
    re-parented)."""
    from flag_cleanup import ts_scope

    member = _called_member(name)
    if member is None or member.type != "member_expression":
        return False
    obj = member.child_by_field_name("object")
    if obj is None or obj.type != "identifier" or _decoded_name(obj) not in ("Object", "Reflect"):
        return False
    items = _call_items(member)
    target = _unwrapped(items[0]) if items else None
    if target is None or target.type != "identifier":
        return False
    root = member
    while root.parent is not None:
        root = root.parent
    bound = ts_scope.bindings(root, _text(target))
    if len(bound) != 1:
        return False
    declaration = bound[0].parent
    if (
        declaration is None
        or declaration.type not in ("function_declaration", "generator_function_declaration", "class_declaration")
        or declaration.child_by_field_name("name") != bound[0]
    ):
        return False
    scope = declaration.parent
    return scope is not None and scope.start_byte <= member.start_byte and member.end_byte <= scope.end_byte


def _registry_inert(member: Node, holder: str, key: str) -> bool:
    """The registry uses that hand on no module: exactly
    ``Object.keys(require.cache)``, ``delete require.cache[<expr>]`` and
    ``require.main === module`` / ``!==`` (either order)."""
    parent = member.parent
    if parent is None or holder != "require":
        return False
    if key == "cache":
        if parent.type == "arguments":
            items = [c for c in parent.named_children if c.type != "comment"]
            call = parent.parent
            callee = call.child_by_field_name("function") if call is not None and call.type == "call_expression" else None
            if items == [member] and callee is not None and callee.type == "member_expression":
                obj = callee.child_by_field_name("object")
                return (
                    obj is not None and obj.type == "identifier" and _decoded_name(obj) == "Object"
                    and _member_key(callee) == "keys"
                )
            return False
        above = parent.parent
        return (
            parent.type == "subscript_expression"
            and parent.child_by_field_name("object") == member
            and above is not None
            and above.type == "unary_expression"
            and _text(above.children[0]) == "delete"
            and above.child_by_field_name("argument") == parent
        )
    if key == "main" and parent.type == "binary_expression" and _text(parent.child_by_field_name("operator")) in ("===", "!=="):
        left, right = parent.child_by_field_name("left"), parent.child_by_field_name("right")
        other = right if left == member else left
        return other is not None and other.type == "identifier" and _text(other) == "module"
    return False


def _package_callee(repo: "_Repo", here: str, callee: Node) -> bool:
    """Whether a callee is a name bound only by an import (ESM named or
    default, a plain or destructured ``require`` of one literal) of a bare
    specifier that loads no file of the checkout: no package of it, no
    link into it, no alias resolving into it. Such a function is a
    dependency's, which this does not read and which can reach ``Object``
    itself."""
    from flag_cleanup import ts_scope

    if callee.type != "identifier":
        return False
    root = callee
    while root.parent is not None:
        root = root.parent
    bound = ts_scope.bindings(root, _text(callee))
    if len(bound) != 1:
        return False
    spec = _binding_source(bound[0])
    if spec is None or spec.startswith((".", "/", "#")):
        return False
    if spec.startswith("node:"):
        return True
    package = _package_name(spec)
    if package is None or package in _package_dirs(_checkout_top(repo.root)) or _linked_install(here, spec) is not None:
        return False
    resolved = ts_scope.resolve(here, spec, repo.root)
    return resolved is None or "node_modules" in Path(resolved).parts


def _binding_source(binding: Node) -> str | None:
    """The specifier a name is bound from: ``import { s } from "x"``,
    ``import d from "x"``, ``const s = require("x")``, ``const { s } =
    require("x")``; None for anything else (a namespace import included)."""
    parent = binding.parent
    if parent is not None and parent.type == "import_specifier":
        statement = parent.parent.parent.parent if parent.parent is not None and parent.parent.parent is not None else None
    elif parent is not None and parent.type == "import_clause":
        statement = parent.parent
    else:
        statement = None
    if statement is not None:
        if statement.type != "import_statement":
            return None
        return _decoded_string(statement.child_by_field_name("source"))
    holder = binding
    if parent is not None and parent.type == "object_pattern" and binding.type == "shorthand_property_identifier_pattern":
        holder = parent
    elif parent is not None and parent.type == "pair_pattern" and parent.child_by_field_name("value") == binding:
        holder = parent.parent
    declarator = holder.parent
    if declarator is None or declarator.type != "variable_declarator" or declarator.child_by_field_name("name") != holder:
        return None
    value = declarator.child_by_field_name("value")
    value = _unwrapped(value) if value is not None else None
    if value is None or value.type != "call_expression":
        return None
    callee = value.child_by_field_name("function")
    if callee is None or callee.type != "identifier" or _text(callee) != "require":
        return None
    items = _call_items_of(value)
    return _decoded_string(items[0]) if len(items) == 1 else None


def _call_items_of(call: Node) -> list[Node]:
    arguments = call.child_by_field_name("arguments")
    return [c for c in arguments.named_children if c.type != "comment"] if arguments is not None else []


def _judged_create(member: Node, closed: frozenset[str]) -> bool:
    """``Object.create(p)``, or ``Object.create(p, { k: D, … })`` judged per
    entry (:func:`_value_descriptors`)."""
    call = member.parent
    if call is None or call.type != "call_expression" or call.child_by_field_name("function") != member:
        return False
    items = _call_items(member)
    return len(items) < 2 or _value_descriptors(items[1], closed)


def _value_descriptor(node: Node) -> bool:
    """An object literal of ``value``/``writable``/``enumerable``/
    ``configurable`` entries only (plain or string keys, shorthand allowed),
    ``value`` among them: no spread, method, getter, computed key or
    ``__proto__``. Defining it can only install a value, as a computed write
    would: an inherited ``get`` or ``set`` beside an own ``value`` throws."""
    node = _unwrapped(node)
    if node.type != "object":
        return False
    keys = set()
    for entry in node.named_children:
        if entry.type == "comment":
            continue
        if entry.type == "shorthand_property_identifier":
            keys.add(_decoded_name(entry))
            continue
        if entry.type != "pair":
            return False
        key = entry.child_by_field_name("key")
        if key is None or key.type == "computed_property_name":
            return False
        keys.add(_decoded_string(key) if key.type == "string" else _decoded_name(key))
    return "value" in keys and keys <= _DATA_DESCRIPTOR_KEYS


def _value_descriptors(node: Node, closed: frozenset[str]) -> bool:
    """An object literal of pairs (no spread, method, shorthand or
    ``__proto__``) whose every entry has a plain key outside ``closed``, with
    any descriptor, or a :func:`_value_descriptor` literal."""
    node = _unwrapped(node)
    if node.type != "object":
        return False
    for entry in node.named_children:
        if entry.type == "comment":
            continue
        if entry.type != "pair":
            return False
        key = entry.child_by_field_name("key")
        value = entry.child_by_field_name("value")
        if key is None or value is None:
            return False
        name = None
        if key.type in ("string", "template_string"):
            name = _decoded_string(key)
        elif key.type == "property_identifier":
            name = _decoded_name(key)
        if name == "__proto__":
            return False
        if (name is None or name in closed) and not _value_descriptor(value):
            return False
    return True


def _plain_object_use(repo: "_Repo", here: str, node: Node) -> bool:
    """Whether ``Object``/``Reflect`` (or ``globalThis.Object``) is the
    object of a member, called, constructed, compared or under ``typeof``,
    or ``Object`` an argument of a dependency's function
    (:func:`_package_callee`, lodash's ``setWith(o, path, v, Object)``):
    not held, handed on or rebound."""
    parent = node.parent
    while parent is not None and parent.type == "parenthesized_expression":
        node, parent = parent, parent.parent
    if parent is None:
        return False
    if parent.type in ("member_expression", "subscript_expression"):
        return parent.child_by_field_name("object") == node
    if parent.type == "call_expression":
        return parent.child_by_field_name("function") == node
    if parent.type == "new_expression":
        return parent.child_by_field_name("constructor") == node
    if parent.type == "binary_expression":
        operator = _text(parent.child_by_field_name("operator"))
        return operator in _COMPARISONS or (operator == "instanceof" and parent.child_by_field_name("right") == node)
    if parent.type == "arguments" and node.type == "identifier" and _decoded_name(node) == "Object":
        call = parent.parent
        callee = call.child_by_field_name("function") if call is not None and call.type == "call_expression" else None
        return callee is not None and _package_callee(repo, here, callee)
    return parent.type == "unary_expression" and _text(parent.children[0]) == "typeof"


def _constructor_named_or_compared(member: Node) -> bool:
    """``x.constructor.name``; ``x.constructor.X`` with ``X`` a fixed name no
    built-in ``x.constructor`` may be has (:data:`_BUILTIN_OWN_NAMES`), none
    of :data:`_CLOSED_KEYS` (``this.constructor.findMatches(…)``, a static of
    the class); ``x.constructor`` compared; or held by a ``const`` whose
    every use reads a member as a value (:func:`constructor_runs`)."""
    parent = member.parent
    if parent is None:
        return False
    if parent.type == "member_expression" and parent.child_by_field_name("object") == member:
        name = _member_key(parent)
        return name == "name" or (name is not None and name not in _BUILTIN_OWN_NAMES and name not in _CLOSED_KEYS)
    if parent.type == "variable_declarator":
        return not constructor_runs(member)
    if parent.type == "binary_expression":
        operator = _text(parent.child_by_field_name("operator"))
        return operator in _COMPARISONS or operator == "instanceof"
    return False


#: An escape that may spell a character of a name (``\\u0061``, ``\\x61``,
#: ``\\141``, ``\\a``, a line continuation): what can hide a stem from a text
#: search. ``\\n``, ``\\t`` and the other control or quote escapes cannot.
_SPELLING_ESCAPE = re.compile(rb"\\(?:[^ntrbfv0'\"\\`]|0[0-9])")


def _spells_a_load(repo: "_Repo", here: str, tree: Node, modules: frozenset[str], stems: frozenset[bytes]) -> bool:
    """Whether a file calls anything with a string that may load one of
    ``modules`` (:func:`_spelled_loads`): such a file can reach the class by
    a loader :func:`_module_values` does not follow, so it is judged as one
    that does."""
    return next(_spelled_loads(repo, here, tree, modules, stems), None) is not None


def _spelled_loads(repo: "_Repo", here: str, tree: Node, modules: frozenset[str], stems: frozenset[bytes]):
    """Every call of a file handed a string, escapes decoded, that may load
    one of ``modules``, whatever is called: ``require``, an alias of it
    (``const r = require; r('./api')``), ``module.require``,
    ``require.main.require``, ``createRequire(…)(…)``, ``require(`./api`)``,
    ``import(`./api.js`)``, ``require('./\\u0061pi')``. A relative string
    counts when it resolves to one (:func:`_relative_load_reaches`) and the
    file, or the string's own escapes, spell a module's stem; a bare one by
    :func:`_bare_load_reaches`.

    Whatever is called but ``require``/``import`` themselves, never
    resolved: a relative or absolute string spelling a stem; a ``#name``
    matching an ``imports`` key of the nearest ``package.json``
    (:func:`_imports_key_matches`); and, once any file writes the module
    search paths (:func:`_paths_written`), a bare string whose last segment
    spells one."""
    text = tree.text  # root-text-ok: a prefilter, no offsets taken
    spelled = any(stem in text for stem in stems)
    names = frozenset(stem.decode("utf-8", "replace") for stem in stems) - {"index"}
    paths = _paths_written(repo) is not None
    for node in ts_syntax._walk(tree):
        if node.type != "call_expression":
            continue
        arguments = node.child_by_field_name("arguments")
        plain = _plain_loader_call(node)
        for item in arguments.named_children if arguments is not None else ():
            if item.type not in ("string", "template_string"):
                continue
            spec = _decoded_string(item)
            if not spec:
                continue
            if not plain and spec.startswith((".", "/")) and _spells_a_stem(spec, names):
                yield node  # `require.main['require']('./flags')`: whatever is called, never resolved
                break
            if not plain and spec.startswith("#") and _imports_key_matches(here, spec):
                yield node  # `module.require('#flags')`: through the package's `imports`
                break
            if not plain and paths and not spec.startswith((".", "/", "#")) and _spells_a_stem(spec, names):
                yield node  # `module.paths.unshift(dir); module.require('flags')`
                break
            # A specifier reaches a module only by spelling its stem (or a link's), in the
            # text or through an escape of its own string.
            named = spelled or not _plain_loader_call(node) or any(
                c.type == "escape_sequence" and _SPELLING_ESCAPE.match(_text(c).encode()) for c in item.named_children
            )
            if spec.startswith((".", "/")):
                if named and _relative_load_reaches(repo, here, spec, modules):
                    yield node
                    break
            elif _bare_load_reaches(repo, here, spec, modules, named):
                yield node
                break


#: Members that load or resolve a module from a base of their own: `module.require`,
#: `require.main.require`, `process.mainModule.require`, `Module._load`, `_resolveFilename`.
_BASED_LOADER_MEMBERS = frozenset({"require", "_load", "_resolveFilename"})


def _spells_a_stem(spec: str, names: frozenset[str]) -> bool:
    """Whether a specifier's last path segment, before any dot, is one of
    ``names`` (a module's stem, or a link's), or is ``index`` in a folder so
    named."""
    segments = [part for part in spec.replace("\\", "/").split("/") if part not in ("", ".")]
    if not segments:
        return False
    last = segments[-1].split(".", 1)[0]
    if last in names:
        return True
    return last == "index" and len(segments) > 1 and segments[-2].split(".", 1)[0] in names


def _walk_outside_functions(node: Node):
    """``node`` and its descendants, not entering a function or class body
    (what a callee evaluates, not what a callback it is handed holds)."""
    stack = [node]
    while stack:
        current = stack.pop()
        yield current
        stack.extend(c for c in reversed(current.children) if c.type not in _FUNCTION_NODES and c.type not in ("class", "class_body"))


#: What makes a file touch Node's module machinery (:func:`_module_touching`).
_MODULE_TOUCH_MEMBERS = frozenset({"require.main", "process.mainModule", "Function.prototype"})


def _module_touching(tree: Node) -> bool:
    """Whether a file mentions Node's module machinery: the name ``module``
    (but as a declaration), ``require.main``, ``process.mainModule``,
    ``arguments``, ``Reflect``, ``Function.prototype``, or a load of
    ``module``/``node:module``."""
    for node in ts_syntax._walk(tree):
        kind = node.type
        if kind in ("identifier", "shorthand_property_identifier"):
            name = _text(node)
            if name in ("arguments", "Reflect"):
                return True
            if name == "module" and not _declares(node):
                return True
        elif kind == "member_expression" and _text(node) in _MODULE_TOUCH_MEMBERS:
            return True
        elif kind in _SPECIFIER_NODES and _decoded_string(node) in ("module", "node:module") and _loader_specifier(node):
            return True
    return False


def _declares(name: Node) -> bool:
    """Whether an identifier is the name a declaration binds (a declarator,
    a parameter, a function or class name, an import binding)."""
    parent = name.parent
    if parent is None:
        return False
    if parent.type in ("variable_declarator", "function_declaration", "class_declaration", "function_expression", "class"):
        return parent.child_by_field_name("name") == name
    return parent.type in ("formal_parameters", "required_parameter", "optional_parameter", "import_specifier", "import_clause", "namespace_import")


def _computed_require_call(call: Node) -> bool:
    """Whether a call may load by a computed name through anything spelling
    ``require``: its callee (and, through ``.call``/``.apply`` chains, the
    function they are handed) mentions ``require`` as a name, a member, a
    string (``module['require']``, ``Reflect.get(m, 'require')``) or hides a
    key behind a computed subscript (``module['req' + 'uire']``), and an
    argument past those is not a literal. ``require(name)`` itself is the
    ruled computed-name residue."""
    callee = call.child_by_field_name("function")
    callee = _unwrapped(callee) if callee is not None else None
    if callee is None or (callee.type == "identifier" and _text(callee) == "require") or callee.type == "import":
        return False
    items = _call_items_of(call)
    parts = [callee]
    rest = list(items)
    head = callee
    while head.type == "member_expression" and _member_key(head) in ("call", "apply") and rest:
        parts.append(rest.pop(0))  # `f.call(thisArg, …)`: thisArg; `call.call(f, …)`: f too
        head = _unwrapped(head.child_by_field_name("object"))
        if head.type == "member_expression" and _member_key(head) in ("call", "apply") and rest:
            continue
        break
    if not any(_spells_require(part) for part in parts):
        return False
    return any(_decoded_string(_unwrapped(item)) is None and _unwrapped(item).type not in ("number", "true", "false", "null", "undefined") for item in rest)


def _spells_require(node: Node) -> bool:
    for inner in _walk_outside_functions(node):
        kind = inner.type
        if kind in ("identifier", "property_identifier") and _text(inner) == "require":
            above = inner.parent
            if (
                kind == "identifier" and above is not None and above.type == "call_expression"
                and above.child_by_field_name("function") == inner and not _module_rooted(above, frozenset())
            ):
                continue  # `require('./x').init(o)`: a module value's method; `require('module')` is the machinery
            return True
        if kind in _SPECIFIER_NODES and _decoded_string(inner) == "require":
            return True
        if kind == "subscript_expression":
            index = inner.child_by_field_name("index")
            index = _unwrapped(index) if index is not None else None
            owner = inner.child_by_field_name("object")
            if index is None or index.type == "number" or _decoded_string(index) is not None or owner is None:
                continue
            owner = _unwrapped(owner)
            if _module_rooted(owner, frozenset()) or _text(owner) in ("arguments", "Reflect"):
                return True  # `module['req' + 'uire']`: a key that may spell it, on the module machinery
    return False


#: Names that are Node's module machinery wherever they are free (``arguments`` only outside
#: any function of its own: the module wrapper's).
_MACHINERY_NAMES = frozenset({"module", "require", "Reflect", "arguments"})
#: Operators a machinery value may be an operand of without leaving the expression.
_MACHINERY_COMPARISONS = frozenset({"===", "!==", "==", "!=", "instanceof"})
#: Calls handed a machinery value that yield only strings or booleans from it.
_MACHINERY_INERT_CALLS = frozenset({"Object.keys", "Object.getOwnPropertyNames", "Boolean"})
#: Calls on the machinery whose result is a loader again: ``createRequire(x)``, ``require.bind(m)``.
_MACHINERY_LOADER_MAKERS = frozenset({"createRequire", "bind"})


def _machinery_names(tree: Node) -> tuple[frozenset[str], list[Node]]:
    """Names a file binds to the module machinery, and the binders: an
    import of ``module``/``node:module`` (default, namespace or named), or a
    declarator (any pattern, of a name the file never assigns) whose value
    is a machinery expression. Followed through each other."""
    names: set[str] = set()
    binders: list[Node] = []
    declarators = []
    assigned: set[str] = set()
    for node in ts_syntax._walk(tree):
        if node.type == "import_statement":
            source = node.child_by_field_name("source")
            if source is not None and _decoded_string(source) in ("module", "node:module"):
                for inner in ts_syntax._walk(node):
                    if inner.type == "identifier" and inner.parent is not None and inner.parent.type in (
                        "import_clause", "namespace_import", "import_specifier"
                    ):
                        if inner.parent.type == "import_specifier" and inner.parent.child_by_field_name("alias") not in (None, inner):
                            continue  # `import { createRequire as cr }`: the alias is the binding
                        names.add(_text(inner))
                        binders.append(inner)
        elif node.type == "variable_declarator" and node.child_by_field_name("value") is not None:
            declarators.append(node)
        elif node.type in ("assignment_expression", "augmented_assignment_expression", "update_expression"):
            target = node.child_by_field_name("left") or node.child_by_field_name("argument")
            if target is not None and _unwrapped(target).type == "identifier":
                assigned.add(_text(_unwrapped(target)))
    grown = True
    while grown:
        grown = False
        for node in declarators:
            target = node.child_by_field_name("name")
            if target is None or not _machinery_expression(node.child_by_field_name("value"), frozenset(names)):
                continue
            for inner in ts_syntax._walk(target):
                if (
                    inner.type in ("identifier", "shorthand_property_identifier_pattern")
                    and _text(inner) not in names and _text(inner) not in assigned
                ):
                    names.add(_text(inner))
                    binders.append(inner)
                    grown = True
    return frozenset(names), binders


def _machinery_expression(node: Node | None, names: frozenset[str] = frozenset()) -> bool:
    """Whether an expression is Node's module machinery: ``module``,
    ``require``, ``Reflect``, the wrapper's ``arguments``, ``require.main``,
    ``process.mainModule``, ``Function.prototype``,
    ``require('module')``/``require('node:module')``, a name bound to one
    (``names``), any member chain rooted at one, or a loader made from one
    (``createRequire(x)``, ``require.bind(m)``, ``new Module()``). A free
    name only. A chain through ``exports`` is a module's exports object,
    which loads nothing (``module.exports.api``)."""
    if node is None:
        return False
    node = _unwrapped(node)
    kind = node.type
    if kind == "identifier":
        name = _text(node)
        if name in names:
            return True
        if name not in _MACHINERY_NAMES or not _free_at(node, name):
            return False
        return name != "arguments" or _outside_own_arguments(node)
    if kind in ("member_expression", "subscript_expression"):
        owner = node.child_by_field_name("object")
        owner = _unwrapped(owner) if owner is not None else None
        if owner is None or _member_key(node) == "exports":
            return False
        if owner.type == "identifier" and kind == "member_expression":
            pair = (_text(owner), _member_key(node))
            if pair in (("process", "mainModule"), ("Function", "prototype")) and _free_at(owner, _text(owner)):
                return True
        return _machinery_expression(owner, names)
    if kind == "new_expression":
        return _machinery_expression(node.child_by_field_name("constructor"), names)
    if kind == "call_expression":
        callee = node.child_by_field_name("function")
        callee = _unwrapped(callee) if callee is not None else None
        if callee is None:
            return False
        made = _text(callee) if callee.type == "identifier" else _member_key(callee) if callee.type == "member_expression" else None
        if made in _MACHINERY_LOADER_MAKERS and _machinery_expression(callee, names):
            return True
        items = _call_items_of(node)
        return (
            callee.type == "identifier" and _text(callee) == "require"
            and len(items) == 1 and _decoded_string(_unwrapped(items[0])) in ("module", "node:module")
        )
    return False


def _outside_own_arguments(node: Node) -> bool:
    """Whether ``arguments`` here is the module wrapper's: no non-arrow
    function encloses it."""
    current = node.parent
    while current is not None:
        if current.type in _FUNCTION_NODES and current.type != "arrow_function":
            return False
        current = current.parent
    return True


def _machinery_escapes(tree: Node, own: bool = False) -> list[Node]:
    """Every machinery expression (:func:`_machinery_expression`) of a file
    that leaves it as a value: stored under a property (``exports.m =
    module``, ``{ load: module.require }``, ``this.r = require``, a class
    field, ``export const M = …``, ``export { M }``) or handed on
    (``f(require)``, ``return module``, ``module.exports = module``,
    ``[require]``, a spread). It stays when it
    is a callee (or what ``new`` builds), the object of a further member, a
    followed binding (:func:`_machinery_names`), an assignment's target, an
    operand of ``typeof``, ``delete``, ``void``, ``!``, ``in`` (right), a
    comparison or ``instanceof``, an argument of ``Object.keys``,
    ``Object.getOwnPropertyNames`` or ``Boolean`` (strings and booleans
    only), or a statement of its own. With ``own``, instead every read of
    its own properties that hands modules out (:data:`_MACHINERY_OWN` or a
    computed key, not :func:`_own_read_ok`): ``require.cache[k].exports``,
    ``module.parent``, ``require[k]``, ``const { cache } = require``
    (:func:`_pattern_reads_own`)."""
    names, binders = _machinery_names(tree)
    binder_set = {(b.start_byte, b.end_byte) for b in binders}
    found: list[Node] = []
    for node in ts_syntax._walk(tree):
        kind = node.type
        if own and kind == "variable_declarator":
            target, value = node.child_by_field_name("name"), node.child_by_field_name("value")
            if target is not None and target.type == "object_pattern" and _machinery_expression(value, names) and _pattern_reads_own(target):
                found.append(node)  # `const { cache } = require`
            continue
        if kind == "shorthand_property_identifier":
            name = _text(node)
            if name in names or (name in _MACHINERY_NAMES and _free_at(node, name) and (name != "arguments" or _outside_own_arguments(node))):
                found.append(node)  # `{ module }`: stored under its own name
            continue
        if kind == "export_specifier":
            local = node.child_by_field_name("name")
            if local is not None and _text(local) in names:
                found.append(node)  # `export { M }`
            continue
        if kind == "variable_declarator" and node.parent is not None and node.parent.parent is not None and node.parent.parent.type == "export_statement":
            target = node.child_by_field_name("name")
            for inner in ts_syntax._walk(target) if target is not None else ():
                if (inner.start_byte, inner.end_byte) in binder_set:
                    found.append(inner)  # `export const M = require('module')`
            continue
        if kind not in ("identifier", "member_expression", "subscript_expression", "call_expression", "new_expression"):
            continue
        if (node.start_byte, node.end_byte) in binder_set or not _machinery_expression(node, names):
            continue
        if own:
            if kind in ("member_expression", "subscript_expression") and (
                _member_key(node) in _MACHINERY_OWN or (kind == "subscript_expression" and _member_key(node) is None)
            ) and not _own_read_ok(node):
                found.append(node)  # `require.cache[k].exports`, `module.parent.exports`, `require['cac' + 'he']`
            continue
        top = node
        parent = top.parent
        while parent is not None and parent.type in _SEE_THROUGH:
            top, parent = parent, parent.parent
        if parent is None:
            continue
        above = parent.type
        if above in ("member_expression", "subscript_expression") and parent.child_by_field_name("object") == top:
            continue  # read further: judged as the longer chain
        if above in ("call_expression", "new_expression") and parent.child_by_field_name("function" if above == "call_expression" else "constructor") == top:
            continue
        if above == "variable_declarator" and parent.child_by_field_name("value") == top and any(
            (b.start_byte, b.end_byte) in binder_set for b in ts_syntax._walk(parent.child_by_field_name("name"))
        ):
            continue  # `const M = require('module')`: M is followed
        if above in ("assignment_expression", "augmented_assignment_expression") and parent.child_by_field_name("left") == top:
            continue
        if _machinery_inert(top, parent):
            continue
        found.append(top)
    return found


def _pattern_reads_own(pattern: Node) -> bool:
    """Whether destructuring the machinery with ``pattern`` reads one of its
    own properties (:data:`_MACHINERY_OWN`): by name, by a computed key, or
    through a rest, which copies them all."""
    for entry in pattern.named_children:
        if entry.type == "shorthand_property_identifier_pattern":
            label = _text(entry)
        elif entry.type == "pair_pattern":
            key = entry.child_by_field_name("key")
            if key is None or key.type == "computed_property_name":
                return True
            label = _decoded_string(key) if key.type in ("string", "template_string") else _decoded_name(key)
        elif entry.type == "object_assignment_pattern":
            left = entry.child_by_field_name("left")
            label = _text(left) if left is not None else None
        elif entry.type == "comment":
            continue
        else:
            return True  # `...rest`
        if label is None or label in _MACHINERY_OWN:
            return True
    return False


#: The machinery's own properties: reading one hands out modules, their exports or the loader
#: around the import follower (``require.cache[k].exports``, ``module.parent.exports``).
_MACHINERY_OWN = frozenset({"cache", "main", "children", "parent", "constructor", "mainModule", "loaded", "paths", "_cache"})


def _machinery_inert(top: Node, parent: Node) -> bool:
    """Whether a machinery value at ``top`` yields only a string or a
    boolean, or nothing: an operand of ``typeof``, ``delete``, ``void``,
    ``!``, a comparison, ``instanceof``, the right of ``in``, an argument of
    ``Object.keys``/``Object.getOwnPropertyNames``/``Boolean``, or a
    statement of its own."""
    above = parent.type
    if above == "unary_expression" and _text(parent.children[0]) in ("typeof", "delete", "void", "!"):
        return True
    if above == "binary_expression":
        operator = _text(parent.child_by_field_name("operator"))
        return operator in _MACHINERY_COMPARISONS or (operator == "in" and parent.child_by_field_name("right") == top)
    if above == "arguments" and parent.parent is not None and parent.parent.type == "call_expression":
        callee = parent.parent.child_by_field_name("function")
        return callee is not None and _text(_unwrapped(callee)) in _MACHINERY_INERT_CALLS
    return above in ("expression_statement", "update_expression")


def _own_read_ok(member: Node) -> bool:
    """Whether a read of the machinery's own property (:data:`_MACHINERY_OWN`)
    hands nothing out: an inert use (:func:`_machinery_inert`), a delete or
    write through it (``delete require.cache[k]``, ``module.paths = …``), or
    a direct call of a loader member on it (``require.main.require(…)``,
    ``module.constructor._load(…)``), which the loader rules judge."""
    top = member
    parent = top.parent
    while parent is not None and parent.type in _SEE_THROUGH:
        top, parent = parent, parent.parent
    if parent is None or _machinery_inert(top, parent):
        return True
    if (
        parent.type == "member_expression" and parent.child_by_field_name("object") == top
        and _member_key(parent) in _BASED_LOADER_MEMBERS | {"resolve"}
        and parent.parent is not None and parent.parent.type == "call_expression"
        and parent.parent.child_by_field_name("function") == parent
    ):
        return True
    chain = top
    while chain.parent is not None and (
        chain.parent.type in _SEE_THROUGH
        or (chain.parent.type in ("member_expression", "subscript_expression") and chain.parent.child_by_field_name("object") == chain)
    ):
        chain = chain.parent
    above = chain.parent
    if above is None:
        return False
    if above.type == "unary_expression" and _text(above.children[0]) == "delete":
        return True
    return above.type in ("assignment_expression", "augmented_assignment_expression") and above.child_by_field_name("left") == chain


#: TypeScript files, whose class fields are defined only under ``useDefineForClassFields``.
_TS_SUFFIXES = (".ts", ".tsx", ".mts", ".cts")
#: ``target`` values from which ``useDefineForClassFields`` defaults to true.
_DEFINING_TARGET = re.compile(r"^es(next|20(2[2-9]|[3-9]\d))$", re.IGNORECASE)


def _handed_classes(repo: "_Repo", here: str, name: Node, key: str, fields: bool = True) -> frozenset[tuple[str, int]] | None:
    """For ``require`` handed under ``key`` (:func:`_handed_into_pattern`):
    the class ``new C({ key: require })`` builds, as ``{(path, start)}``,
    whose constructor and methods alone may store the key as ``this.key =
    key`` (:func:`_handed_key_misuse`); empty for ``f({ key: require })``,
    which may only call it or hand it on positionally. None when the store
    may reach a setter: the class does not declare ``key`` as a field it
    defines (:func:`_declares_field`, :func:`_defines_class_fields`), so
    ``this.key = key`` is an assignment a prototype accessor can catch; or
    it extends what this cannot resolve to a class declaration (a mixin
    call, a parameter, a load); it or a member carries a decorator
    (:func:`_decorated`); or a build config may compile its fields as
    assignments (:func:`_build_may_assign_fields`). A defined field makes
    the store an own data property whatever any file installs on a
    prototype. Not ``fields``, the
    field is not asked for: the namespace-read path judges what may install
    a setter itself (:func:`_repo_wide_violations`)."""
    literal = name.parent if name.type == "shorthand_property_identifier" else name.parent.parent
    call = literal.parent.parent if literal is not None and literal.parent is not None else None
    if call is None or call.type != "new_expression":
        return frozenset()
    callee = call.child_by_field_name("constructor")
    if callee is None or callee.type != "identifier":
        return None
    declaration = _only_declaration(repo, here, _text(callee), "class_declaration")
    path = _tree_path(repo, declaration) if declaration is not None else None
    if declaration is None or path is None:
        return None
    if fields and (
        _decorated(declaration) or not _declares_field(declaration, key)
        or (path.endswith(_TS_SUFFIXES) and not _defines_class_fields(repo, path))
        or _build_may_assign_fields(repo, path) is not None
    ):
        return None
    seen = {(path, declaration.start_byte)}
    current, at = declaration, path
    for _hop in range(20):
        heritage = next((c for c in current.named_children if c.type == "class_heritage"), None)
        if heritage is None:
            return frozenset({(path, declaration.start_byte)})
        clause = next((c for c in heritage.named_children if c.type == "extends_clause"), None)
        parent_class = clause.child_by_field_name("value") if clause is not None else (heritage.named_children[0] if heritage.named_children else None)
        parent_class = _unwrapped(parent_class) if parent_class is not None else None
        if parent_class is None or parent_class.type != "identifier":
            return None  # `extends mixin(Base)`, `extends require('./b')`
        current = _only_declaration(repo, at, _text(parent_class), "class_declaration")
        at = _tree_path(repo, current) if current is not None else None
        if current is None or at is None or (at, current.start_byte) in seen:
            return None
        seen.add((at, current.start_byte))
    return None


def _declares_field(declaration: Node, key: str) -> bool:
    """Whether a class's own body declares ``key`` as an instance field the
    constructor defines: ``key;``, ``key = …``, ``private key: T;``. Not a
    ``static``, ``declare`` or ``abstract`` one, which defines nothing on
    the instance, an ``accessor`` (a getter and setter on the prototype),
    and not ``#key``, another property than ``this.key``."""
    body = declaration.child_by_field_name("body")
    for member in body.named_children if body is not None else ():
        if member.type not in _FIELD_NODES:
            continue
        label = member.child_by_field_name("name") or member.child_by_field_name("property")
        if label is None or label.type != "property_identifier" or _text(label) != key:
            continue
        if any(_text(c) in ("static", "declare", "abstract", "accessor") for c in member.children if c.type != "property_identifier"):
            continue
        return True
    return False


def _defines_class_fields(repo: "_Repo", path: str) -> bool:
    """Whether the compiler emits a TypeScript file's class fields as
    defined properties: the effective ``useDefineForClassFields`` of the
    nearest ``tsconfig.json`` above it, through its ``extends`` chain, is
    true, set so or unset under a ``target`` of ES2022 or later (or ESNext).
    False with no config, with an older or no target, and when any link of
    the chain cannot be read. A toolchain that strips type-only fields
    whatever the config says is not seen. Kept per directory."""
    from flag_cleanup import cross_file_ts

    cache = repo.__dict__.setdefault("_defines_class_fields", {})
    folder = Path(path).parent
    if folder in cache:
        return cache[folder]
    stop = cross_file_ts._stop_for(str(getattr(repo, "root", folder)))
    current, config = folder, None
    while True:
        if (current / "tsconfig.json").is_file():
            config = current / "tsconfig.json"
            break
        if current == stop or current.parent == current:
            break
        current = current.parent
    defines = False
    if config is not None:
        try:
            chain = cross_file_ts._inheriting(config, stop, (), False)
            explicit, _at = cross_file_ts._in_force(chain, "useDefineForClassFields", None)
            target, _at = cross_file_ts._in_force(chain, "target", None)
        except (cross_file_ts._Unknown, OSError, UnicodeDecodeError, ValueError, RuntimeError):
            explicit = target = False
        if isinstance(explicit, bool):
            defines = explicit
        elif explicit is None:
            defines = isinstance(target, str) and _DEFINING_TARGET.match(target) is not None
    cache[folder] = defines
    return defines


def _decorated(declaration: Node) -> bool:
    """Whether a class, or anything in it, carries a decorator (``@wrap
    class M``, ``export @wrap class M``, ``@spy key;``, ``@log m()``): a
    decorator may replace the class, wrap a member in an accessor or keep the
    instance (``addInitializer``)."""
    if declaration.parent is not None and declaration.parent.type == "export_statement" and any(
        c.type == "decorator" for c in declaration.parent.children
    ):
        return True
    return any(n.type == "decorator" for n in ts_syntax._walk(declaration))


def _build_may_assign_fields(repo: "_Repo", path: str) -> tuple[str, str] | None:
    """Where a build config may compile the handed file's class fields as
    assignments, which a prototype setter can catch, or None: in the file's
    folder or any above it up to the checkout root, a Babel config
    (a name of :data:`_BABEL_CONFIG`, a ``package.json`` ``babel`` key) or
    an ``.swcrc``; and any compiler config of the checkout
    (:func:`_compiler_configs`) that may compile the file
    (:func:`_config_reaches`) and whose effective ``useDefineForClassFields`` is false
    (:func:`_config_assigns_fields`). For a JavaScript file only configs
    that set ``allowJs`` or ``checkJs`` count. Build options set outside
    these files (a bundler's own config, a command-line flag) are not seen.
    Kept per file."""
    from flag_cleanup import cross_file_ts

    cache = repo.__dict__.setdefault("_build_may_assign_fields", {})
    if path in cache:
        return cache[path]
    stop = cross_file_ts._stop_for(str(repo.root))
    script = not path.endswith(_TS_SUFFIXES)
    found = None
    folders = []
    current = Path(path).parent
    while True:
        folders.append(current)
        if current == stop or current.parent == current:
            break
        current = current.parent
    for folder in folders:
        try:
            names = sorted(entry.name for entry in folder.iterdir() if entry.is_file())
        except OSError:
            continue
        for name in names:
            if _BABEL_CONFIG.match(name) or name == ".swcrc":
                found = (_shown(repo, str(folder / name)), name)
            elif name == "package.json" and _package_names_babel(folder / name):
                found = (_shown(repo, str(folder / name)), "babel")
            if found is not None:
                break
        if found is not None:
            break
    if found is None:
        for config in _compiler_configs(repo, stop):
            if _config_assigns_fields(config, stop, script) and _config_reaches(repo, config, path, stop):
                found = (_shown(repo, str(config)), "useDefineForClassFields")
                break
    cache[path] = found
    return found


def _package_names_babel(manifest: Path) -> bool:
    """Whether a ``package.json`` has a ``babel`` key, or cannot be read."""
    try:
        data = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return True
    return not isinstance(data, dict) or "babel" in data


def _compiler_configs(repo: "_Repo", stop: Path) -> list[Path]:
    """Every compiler config of the checkout: a ``tsconfig*``/``jsconfig*``
    file, any other ``.json``/``.jsonc`` (outside ``node_modules``/``.git``)
    that is an object with a ``compilerOptions`` object (``configs/app.json``
    for ``tsc -p``), and every file a config's ``references`` or ``extends``
    names, followed. Kept per run."""
    from flag_cleanup import cross_file_ts
    from flag_cleanup.piranha_runner import _SKIP_DIRS

    cache = repo.__dict__
    if "_compiler_configs" in cache:
        return cache["_compiler_configs"]
    found: dict[Path, None] = {}
    for folder, dirs, files in os.walk(stop):
        dirs[:] = [d for d in dirs if d not in _SKIP_DIRS]
        for name in files:
            config = Path(folder) / name
            if cross_file_ts._ANY_CONFIG.match(name):
                found[config.resolve()] = None
            elif name.endswith((".json", ".jsonc")) and _compiler_options_object(config):
                found[config.resolve()] = None
    queue = list(found)
    while queue:
        config = queue.pop()
        data = _config_data(config)
        if data is None:
            continue
        named: list[Path] = []
        references = data.get("references")
        for reference in references if isinstance(references, list) else []:
            spelled = reference.get("path") if isinstance(reference, dict) else None
            if isinstance(spelled, str):
                target = (config.parent / spelled).resolve()
                named.append(target / "tsconfig.json" if target.is_dir() else target)
        extends = data.get("extends")
        for spelled in [extends] if isinstance(extends, str) else extends if isinstance(extends, list) else []:
            if isinstance(spelled, str):
                try:
                    named.append(cross_file_ts._extended(config, spelled, stop).resolve())
                except (cross_file_ts._Unknown, OSError, RuntimeError, ValueError):
                    continue
        for target in named:
            if target.is_file() and target not in found:
                found[target] = None
                queue.append(target)
    cache["_compiler_configs"] = list(found)
    return cache["_compiler_configs"]


def _compiler_options_object(path: Path) -> bool:
    """Whether a JSON file is an object with a ``compilerOptions`` object."""
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return False
    if "compilerOptions" not in text:
        return False
    data = _config_data(path, text)
    return data is not None and isinstance(data.get("compilerOptions"), dict)


def _config_data(config: Path, text: str | None = None) -> dict | None:
    """A config's JSON (comments and trailing commas allowed), or None."""
    from flag_cleanup import cross_file_ts

    try:
        data = json.loads(cross_file_ts._strip_jsonc(text if text is not None else config.read_text(encoding="utf-8")))
    except (OSError, UnicodeDecodeError, ValueError, RuntimeError):
        return None
    return data if isinstance(data, dict) else None


#: The files a config compiles, followed through their imports to find the handed file.
_COVERED_SUFFIXES = (".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs")
#: How many files the import follower visits for one config before it takes the config to reach.
_CONFIG_REACH_FILES = 20000


def _config_reaches(repo: "_Repo", config: Path, path: str, stop: Path) -> bool:
    """Whether a compiler config may compile ``path``: it sits in a folder
    holding the file; the file is under one of its ``include`` bases or is
    one of its ``files`` (as the compiler reads them, inherited ones
    included); or any file it covers imports the file, directly or through
    other modules (:func:`_imports_reach`), or sits under one of its
    ``typeRoots`` outside ``node_modules`` (:func:`_type_roots`). An
    unreadable config, one with ``paths`` (whose aliases the follower does
    not read for it) and a covered file importing a relative specifier
    nothing resolves all count. A ``types`` entry naming a workspace package
    roots that package's source too."""
    from flag_cleanup import cross_file_ts, ts_workspace

    target = Path(path).resolve()
    if target.is_relative_to(config.parent):
        return True
    data = _config_data(config)
    if data is None:
        return True
    try:
        lists = cross_file_ts._compile_lists(config, data, stop, ())
        chain = cross_file_ts._inheriting(config, stop, (), False)
        aliased, _at = cross_file_ts._in_force(chain, "paths", None)
        types, _at = cross_file_ts._in_force(chain, "types", None)
    except (cross_file_ts._Unknown, OSError, UnicodeDecodeError, ValueError, RuntimeError):
        return True
    if _options_reach_all(chain):
        return True  # an option the follower does not model
    found = _effective_options(chain) or {}
    implicit = _implicit_imports(repo, config, found)
    if implicit is None:
        return True
    roots: list[Path] = []
    files_value, files_from = lists.get("files", (None, config.parent))
    include_value, include_from = lists.get("include", (None if files_value is not None else ["**/*"], config.parent))
    for spelled in _strings(files_value):
        base = _literal_base(files_from, spelled)
        if base is None:
            return True
        roots.append(base)
    for spelled in _strings(include_value):
        base = _literal_base(include_from, spelled)
        if base is None:
            return True
        roots.append(base)
    if any(target == base or target.is_relative_to(base) for base in roots):
        return True
    if aliased is not None:
        return True
    if any(target.is_relative_to(root) for root in _type_roots(chain)):
        return True  # `typeRoots: ["./types"]`: every package there is in the program
    covered: list[Path] = []
    for name in _strings(types):
        entry = ts_workspace.entry(name, str(repo.root)) if isinstance(name, str) else None  # `types: ["shared"]` naming a workspace package
        if entry is not None:
            covered.append(Path(entry))
        named = _package_candidates(repo, name) if isinstance(name, str) else []
        if named is None:
            return True
        covered += named
    for base in roots:
        if base.is_file():
            covered.append(base)
            continue
        for folder, dirs, files in os.walk(base):
            dirs[:] = [d for d in dirs if d not in ("node_modules", ".git")]
            covered.extend(Path(folder) / name for name in files if name.endswith(_COVERED_SUFFIXES))
            if len(covered) > _CONFIG_REACH_FILES:
                return True
    return _imports_reach(repo, covered + implicit, target)


def _imports_reach(repo: "_Repo", starts: list[Path], target: Path) -> bool:
    """Whether a compiler program rooted at ``starts`` (a config's
    ``files``/``include``) may hold ``target``. It holds by construction
    only for a config whose options it models: :func:`_config_reaches`
    first sends every config setting any other resolution option
    (:data:`_RESOLUTION_OPTIONS`, :func:`_options_reach_all`) to reach all.
    For the rest, the complete set of ways a file enters a program, each
    followed (:func:`_program_edges`):

    - a module specifier: ``import``/``export … from``/``export *``,
      ``import type``, ``typeof import('…')``, ``import x = require``,
      ``require('…')``/``import('…')`` of a literal, and in a JavaScript file
      a JSDoc ``import('…')`` type or ``@import`` tag, resolved by the one
      resolver every edge uses (:func:`_resolve_edge`). Every candidate of
      every resolution mode is counted, not the one tsc would pick: a
      relative one as a file (as written, each extension added, a
      JavaScript extension's TypeScript sources: :func:`_file_candidates`)
      and as a folder (its ``package.json`` ``typesVersions`` targets,
      ``types``, ``typings``, ``main``, then ``index``:
      :func:`_directory_candidates`); a bare one in every checkout folder
      whose ``package.json`` bears its name, workspace package or
      self-reference, through every ``exports`` condition's target and the
      folder's own candidates (:func:`_package_candidates`); plus what the
      key-constant resolver finds (compiler ``baseUrl``, workspace package
      sources). A ``#`` specifier goes through the nearest ``package.json``
      ``imports``, every condition's target counted (:func:`_hash_targets`);
    - ``/// <reference path>``, relative to the file;
    - ``/// <reference types>`` (and a config's ``types``, rooted by
      :func:`_config_reaches`): a relative one as a path; a name resolves
      under ``typeRoots`` (judged by :func:`_config_reaches`: a root outside
      ``node_modules`` reaches every file under it), to a workspace
      package's files (followed), or else in ``node_modules``;
    - ``/// <reference lib>`` names a builtin library: nothing;
    - an implicit import, turned into a specifier and resolved like any
      other: a file carrying a ``@jsxImportSource <src>`` or any
      ``@jsxRuntime`` pragma imports both ``<src>/jsx-runtime`` and
      ``<src>/jsx-dev-runtime`` (``<src>`` defaulting to ``react``) from that
      file, whatever the config's ``jsx`` mode; the config's own
      (``react/jsx-runtime`` by its ``jsx`` mode, ``tslib``,
      ``@typescript/lib-*``) are resolved from its folder by
      :func:`_implicit_imports` and arrive among ``starts``.

    Whatever resolves into ``node_modules`` is a package's, never emitted,
    and not followed. A relative or ``#`` specifier, or a relative
    reference, that nothing resolves counts as reaching. ``moduleSuffixes``
    variants are not tried: a config setting them reaches all already. What
    no tsconfig shows stays out: a bundler or other build tool compiling
    the file, and a config passed with ``-p`` that the checkout's discovery
    does not find."""
    from flag_cleanup import ts_workspace

    repo_dir = str(repo.root)
    seen: set[Path] = set()
    queue = [start.resolve() for start in starts]
    while queue:
        current = queue.pop()
        if current == target:
            return True
        if current in seen or "node_modules" in current.parts:
            continue
        seen.add(current)
        if len(seen) > _CONFIG_REACH_FILES:
            return True
        for kind, specifier in _program_edges(repo, str(current)):
            if kind in ("path", "types"):
                if kind == "types" and not specifier.startswith((".", "/")):
                    # A package's types (`node`, `vite/client`): node_modules, or a typeRoot judged by
                    # the caller; but a workspace package's source is in the program.
                    entry = ts_workspace.entry(specifier, repo_dir)
                    if entry is not None:
                        queue.append(Path(entry).resolve())
                    named = _package_candidates(repo, specifier)
                    if named is None:
                        return True
                    queue.extend(c.resolve() for c in named)
                    continue
                found = _referenced_file((current.parent / specifier).resolve())
                if found is None:
                    return True
                queue.append(found.resolve())
                continue
            if kind == "jsx":
                # A pragma's base: its source, else the config's `jsxImportSource` (a config setting
                # one reaches all already), else `react`; both runtimes, whatever the `jsx` mode.
                base = specifier or "react"
                specifiers = [f"{base}/jsx-runtime", f"{base}/jsx-dev-runtime"]
            else:
                specifiers = [specifier]
            for each in specifiers:
                loaded = _resolve_edge(repo, current, each)
                if loaded is None:
                    return True
                queue.extend(loaded)
    return False


#: A triple-slash directive: ``/// <reference path="…" />``, ``types``, ``lib``, ``no-default-lib``.
_TRIPLE_SLASH = re.compile(r"""^///\s*<reference\s+(path|types|lib|no-default-lib)\s*=\s*(['"])(.*?)\2""")
#: A JSDoc import type in a JavaScript file: ``{import('./x').T}``, ``@typedef {import("./x")}``.
_JSDOC_IMPORT = re.compile(r"""\bimport\(\s*(['"])(.+?)\1\s*\)""")
#: A JSDoc ``@import`` tag: ``/** @import { T } from './x' */``.
_JSDOC_IMPORT_TAG = re.compile(r"""@import\b[^@]*?\bfrom\s*(['"])(.+?)\1""", re.DOTALL)
#: A ``@jsxImportSource <source>`` pragma, or any ``@jsxRuntime`` one (tsc reads pragma names
#: without case): either may make the file's JSX import ``<base>/jsx-runtime`` whatever the
#: config's ``jsx`` mode (tsc's ``getJSXImplicitImportBase``). ``@jsxRuntime classic`` only drops
#: a runtime the config would add; it is not told apart, which over-counts.
_JSX_PRAGMA = re.compile(r"@jsxImportSource\s+([^\s*]+)|@jsxRuntime\b", re.IGNORECASE)
#: JavaScript files, whose JSDoc types a checking compiler reads.
_SCRIPT_SUFFIXES = (".js", ".jsx", ".mjs", ".cjs")


def _program_edges(repo: "_Repo", path: str) -> list[tuple[str, str]]:
    """How a file pulls others into a compiler program, as ``(kind,
    specifier)``: ``module`` for every module specifier
    (:func:`_module_specifiers`: ``import``/``export … from``/``export *``,
    ``import type``, ``typeof import('…')``, ``import x = require``,
    ``require('…')``/``import('…')`` of a literal) and, in a JavaScript
    file, every JSDoc ``import('…')`` type and ``@import`` tag; ``path`` for
    ``/// <reference path>``; ``types`` for ``/// <reference types>``.
    ``/// <reference lib>`` names a builtin library and is left out. Kept
    per file."""
    cache = repo.__dict__.setdefault("_program_edges", {})
    if path in cache:
        return cache[path]
    specifiers, _computed = _module_specifiers(repo, path)
    edges = [("module", s) for s in specifiers]
    tree = repo.tree(path)
    script = path.endswith(_SCRIPT_SUFFIXES)
    for node in ts_syntax._walk(tree) if tree is not None else ():
        if node.type != "comment":
            continue
        text = _text(node)
        directive = _TRIPLE_SLASH.match(text)
        if directive is not None:
            if directive.group(1) in ("path", "types"):
                edges.append((directive.group(1), directive.group(3)))
            continue
        edges += [("jsx", m.group(1) or "") for m in _JSX_PRAGMA.finditer(text)]
        if script and text.startswith("/*"):
            edges += [("module", m.group(2)) for m in _JSDOC_IMPORT.finditer(text)]
            edges += [("module", m.group(2)) for m in _JSDOC_IMPORT_TAG.finditer(text)]
    cache[path] = edges
    return edges


def _referenced_file(base: Path) -> Path | None:
    """The file a ``/// <reference path>`` (or a relative ``types``) names:
    as written, then with ``.ts``, ``.tsx``, ``.d.ts`` added."""
    for candidate in (base, *(Path(f"{base}{s}") for s in (".ts", ".tsx", ".d.ts"))):
        if candidate.is_file():
            return candidate
    if base.is_dir():
        for name in ("index.d.ts", "index.ts"):
            if (base / name).is_file():
                return base / name
    return None


def _hash_targets(repo: "_Repo", here: str, spec: str) -> list[Path] | None:
    """The files a ``#`` specifier may load from ``here``: through the
    ``imports`` of the nearest ``package.json`` (an exact key, or every
    ``*`` pattern that fits), every condition's target counted
    (:func:`_file_candidates`, :func:`_directory_candidates`); a target
    absent from the checkout (an unbuilt ``./build/x.js``) holds nothing. A
    target naming a package is left out (external), but for a workspace
    package's files (:func:`_package_candidates`). None when no manifest or
    key matches, or no target of the key is a file: the caller takes that to
    reach anything."""
    from flag_cleanup import cross_file_ts, ts_workspace

    stop = cross_file_ts._stop_for(str(repo.root))
    folder = Path(here).parent
    while not (folder / "package.json").is_file():
        if folder == stop or folder.parent == folder:
            return None
        folder = folder.parent
    data = _config_data(folder / "package.json")
    imports = data.get("imports") if data is not None else None
    if not isinstance(imports, dict):
        return None
    written_all = _pattern_targets(imports, spec)
    if not written_all:
        return None
    targets: list[Path] = []
    for written in written_all:
        if written.startswith("./"):
            place = (folder / written).resolve()
            inside = _directory_candidates(place)
            if inside is None:
                return None
            targets += _file_candidates(place) + inside  # a target not in the checkout (unbuilt) holds nothing
        else:
            entry = ts_workspace.entry(written, str(repo.root))
            if entry is not None:
                targets.append(Path(entry))
            named = _package_candidates(repo, written)
            if named is None:
                return None
            targets += named
    if not targets and all(w.startswith("./") for w in written_all):
        return None  # the key resolves to no file at all
    return targets


def _condition_targets(value: object) -> list[str]:
    """Every string target of an ``imports``/``exports`` value, through
    conditions and fallback arrays; ``null`` names none."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return [t for item in value for t in _condition_targets(item)]
    if isinstance(value, dict):
        return [t for item in value.values() for t in _condition_targets(item)]
    return []


#: Every compiler option that bears on which files a program holds or how a
#: specifier resolves: the TSConfig reference's Modules options, every option
#: tsc marks as affecting module resolution or program structure, and the
#: options that add implicit imports. Each is ``modelled`` (the follower reads
#: it, or it adds no file the follower misses), ``default`` (modelled at its
#: default only), ``implicit`` (adds an import, judged by
#: :func:`_options_reach_all`) or ``reach-all`` (a config that sets it,
#: through ``extends``, to anything but its default reaches every file).
#: Names compare without case, as tsc reads them.
_RESOLUTION_OPTIONS: dict[str, str] = {
    # Modules
    "module": "modelled",  # every mode's candidates are counted (_file_candidates, _directory_candidates, exports)
    "moduleResolution": "modelled",  # likewise
    "baseUrl": "modelled",  # a hit under it is taken as resolving; with an implicit import, see below
    "paths": "modelled",  # conservative: a config with `paths` reaches every file
    "typeRoots": "modelled",  # roots outside node_modules reach every file under them
    "types": "modelled",  # a workspace package named there is followed; any other name is external
    "resolveJsonModule": "modelled",  # JSON holds no import and no class
    "allowImportingTsExtensions": "modelled",  # `./x.ts` is a candidate as written
    "noResolve": "modelled",  # only drops files: following them anyway over-counts
    "resolvePackageJsonExports": "default",
    "resolvePackageJsonImports": "default",
    "rootDir": "modelled",  # where output lands, not what is read
    "allowUmdGlobalAccess": "modelled",  # a type check, no file
    "noUncheckedSideEffectImports": "modelled",  # a diagnostic, no file
    "rewriteRelativeImportExtensions": "modelled",  # emit only
    "moduleSuffixes": "reach-all",
    "rootDirs": "reach-all",
    "customConditions": "reach-all",
    "allowArbitraryExtensions": "reach-all",
    # JavaScript support
    "allowJs": "modelled",  # JavaScript files are followed
    "checkJs": "modelled",  # JSDoc import types are followed
    "maxNodeModuleJsDepth": "reach-all",
    # Language and environment
    "target": "modelled",  # picks the default `lib`: builtin
    "lib": "modelled",  # builtin libraries
    "libReplacement": "implicit",  # every `@typescript/lib-*` package, resolved (_implicit_imports)
    "moduleDetection": "modelled",  # whether a file is a module, not which files
    "jsx": "implicit",  # `react/jsx-runtime` or `react/jsx-dev-runtime`, resolved (_implicit_imports)
    "jsxImportSource": "reach-all",
    "noLib": "reach-all",
    # Emit
    "importHelpers": "implicit",  # `tslib`, resolved (_implicit_imports)
    # Interop constraints, editor support
    "preserveSymlinks": "reach-all",
    "forceConsistentCasingInFileNames": "modelled",  # a diagnostic
    "disableSizeLimit": "modelled",  # an editor memory cap
}
_OPTION_NAMES = {name.lower(): name for name in _RESOLUTION_OPTIONS}
#: Values that leave a reach-all or implicit option at its default.
_INERT_VALUES: dict[str, tuple[object, ...]] = {
    "moduleSuffixes": ([""], []),
    "rootDirs": ([],),
    "customConditions": ([],),
    "allowArbitraryExtensions": (False,),
    "maxNodeModuleJsDepth": (0,),
    "noLib": (False,),
    "preserveSymlinks": (False,),
    "importHelpers": (False,),
    "libReplacement": (False,),
}
#: The `moduleResolution` modes whose default reads `exports`/`imports`.
_EXPORTS_BY_DEFAULT = ("node16", "nodenext", "bundler")


def _effective_options(chain: list) -> dict[str, object] | None:
    """The :data:`_RESOLUTION_OPTIONS` a config sets, through ``extends``,
    under their canonical names (tsc reads names without case); None when a
    link of the chain is no object."""
    found: dict[str, object] = {}
    for _config, options in chain:
        if not isinstance(options, dict):
            return None
        for key, value in options.items():
            name = _OPTION_NAMES.get(key.lower()) if isinstance(key, str) else None
            if name is not None and name not in found:
                found[name] = value
    return found


def _options_reach_all(chain: list) -> bool:
    """Whether a config's options (``chain``, through ``extends``) may take
    its program beyond what :func:`_imports_reach` follows, by
    :data:`_RESOLUTION_OPTIONS`: an option marked reach-all set to anything
    but its default, or ``resolvePackageJsonExports``/``Imports`` set
    against the default of the resolution mode in force. An option set to
    ``null`` counts unless modelled. Implicit imports are not judged here:
    :func:`_implicit_imports` resolves them."""
    found = _effective_options(chain)
    if found is None:
        return True
    for name, value in found.items():
        kind = _RESOLUTION_OPTIONS[name]
        if value is None and kind != "modelled":
            return True
        if kind == "reach-all" and value not in _INERT_VALUES.get(name, ()):
            return True
    resolution = found.get("moduleResolution")
    module = found.get("module")
    if not isinstance(resolution, str):
        mode = module.lower() if isinstance(module, str) else ""
        resolution = mode if mode in ("node16", "nodenext") else "bundler" if mode == "preserve" else "node10"
    reads_exports = resolution.lower() in _EXPORTS_BY_DEFAULT
    for name in ("resolvePackageJsonExports", "resolvePackageJsonImports"):
        if name in found and found[name] != reads_exports:
            return True
    return False


#: The runtime module each `jsx` mode imports from its source (`react` by default); the classic
#: and preserving modes import none. Unset or unknown, both count.
_JSX_RUNTIMES = {"react-jsx": ("jsx-runtime",), "react-jsxdev": ("jsx-dev-runtime",), "react": (), "preserve": (), "react-native": ()}


def _jsx_runtimes(found: dict[str, object]) -> tuple[str, ...]:
    """The runtime modules a config's ``jsx`` mode imports."""
    jsx = found.get("jsx")
    return _JSX_RUNTIMES.get(jsx.lower(), ("jsx-runtime", "jsx-dev-runtime")) if isinstance(jsx, str) else ("jsx-runtime", "jsx-dev-runtime")


def _implicit_imports(repo: "_Repo", config: Path, found: dict[str, object]) -> list[Path] | None:
    """The checkout files a config's implicit imports load, each turned into
    a specifier and resolved from the config's folder by
    :func:`_resolve_edge`, as an import there would be: the JSX runtime
    (``react/jsx-runtime``, ``react/jsx-dev-runtime``) of its ``jsx`` mode,
    ``tslib`` under ``importHelpers``, and under ``libReplacement`` (unless
    false) every ``@typescript/lib-*`` package of the checkout and of a
    ``baseUrl`` folder. None when one cannot be resolved: reach all."""
    from flag_cleanup import source_index, ts_workspace

    reader = config.parent / "<implicit>.ts"
    specifiers = [f"react/{runtime}" for runtime in _jsx_runtimes(found)]
    if found.get("importHelpers") not in (None, *_INERT_VALUES["importHelpers"]):
        specifiers.append("tslib")
    if found.get("libReplacement", True) not in _INERT_VALUES["libReplacement"]:
        checkout = ts_workspace._checkout(Path(source_index.checkout_root(str(repo.root))).resolve())
        names = {m.get("name") for m in checkout.manifests.values() if isinstance(m, dict)}
        specifiers += sorted(n for n in names if isinstance(n, str) and n.startswith("@typescript/lib-"))
        base_url = found.get("baseUrl")
        if isinstance(base_url, str):
            scope = Path(os.path.normpath(config.parent / base_url)) / "@typescript"
            if scope.is_dir():
                specifiers += sorted(f"@typescript/{d.name}" for d in scope.iterdir() if d.name.startswith("lib-"))
    files: list[Path] = []
    for specifier in specifiers:
        resolved = _resolve_edge(repo, reader, specifier)
        if resolved is None:
            return None
        files += resolved
    return files


def _resolve_edge(repo: "_Repo", reader: Path, specifier: str) -> list[Path] | None:
    """Every checkout file ``specifier`` may load when imported from
    ``reader``, by the follower's one resolver: a ``#`` specifier through
    ``package.json`` ``imports`` (:func:`_hash_targets`); a relative one as
    a file and a folder (:func:`_file_candidates`,
    :func:`_directory_candidates`); a bare one in every checkout package of
    its name, self-reference included (:func:`_package_candidates`); plus
    what the key-constant resolver finds (compiler ``baseUrl``, workspace
    package sources). Whatever lies in ``node_modules`` is external and
    dropped by the caller. None when a relative or ``#`` specifier resolves
    to nothing, or a manifest cannot be read: reach all."""
    from flag_cleanup import cross_file_ts, ts_workspace

    repo_dir = str(repo.root)
    if specifier.startswith("#"):
        targets = _hash_targets(repo, str(reader), specifier)
        return None if targets is None else [t.resolve() for t in targets]
    relative = specifier.startswith((".", "/"))
    suffix = Path(specifier.split("?", 1)[0]).suffix
    if relative and suffix and suffix not in _EXTENSIONS and suffix != ".js":
        return []  # a stylesheet, an image, JSON
    if relative:
        base = (reader.parent / specifier.split("?", 1)[0]).resolve()
        inside = _directory_candidates(base)
        if inside is None:
            return None
        candidates = _file_candidates(base) + inside
    else:
        named = _package_candidates(repo, specifier)
        if named is None:
            return None
        candidates = named
    resolved = None
    try:
        resolved = cross_file_ts.resolve_specifier(str(reader), specifier, repo_dir, base_url=lambda _r, _s: True)
    except Exception:  # noqa: BLE001 - an unreadable config is an unknown reach, never an error
        resolved = None
    if resolved is None and relative:
        resolved = _relative_target(repo, str(reader), specifier)
    if resolved is None and not relative:
        resolved = ts_workspace.entry(specifier, repo_dir)
    if resolved is not None:
        candidates.append(Path(resolved))
    if relative and not candidates:
        return None
    return [c.resolve() for c in candidates]


#: What tsc tries after a relative specifier, as written and with each extension added.
_TRY_SUFFIXES = (".ts", ".tsx", ".d.ts", ".mts", ".cts", ".d.mts", ".d.cts", ".js", ".jsx", ".mjs", ".cjs", ".json")
#: A JavaScript extension tsc maps back to its TypeScript sources.
_FROM_JS = {".js": (".ts", ".tsx", ".d.ts"), ".jsx": (".tsx", ".d.ts"), ".mjs": (".mts", ".d.mts"), ".cjs": (".cts", ".d.cts")}


def _file_candidates(base: Path) -> list[Path]:
    """Every file a specifier naming ``base`` may load as a file: ``base``
    itself, ``base`` with each extension added, and the TypeScript sources
    of a JavaScript extension (``./x.js`` → ``x.ts``). All are counted, so
    the resolution mode in force need not be known."""
    found = [base] if base.is_file() else []
    found += [c for c in (Path(f"{base}{s}") for s in _TRY_SUFFIXES) if c.is_file()]
    for swap in _FROM_JS.get(base.suffix, ()):
        candidate = Path(f"{base.with_suffix('')}{swap}")
        if candidate.is_file():
            found.append(candidate)
    return found


def _directory_candidates(directory: Path, depth: int = 0) -> list[Path] | None:
    """Every file a specifier naming folder ``directory`` may load: through
    its ``package.json`` (each ``typesVersions`` target, ``types``,
    ``typings``, ``main``, as files and, once, as folders), then its
    ``index``. None when that ``package.json`` cannot be read."""
    if not directory.is_dir():
        return []
    found: list[Path] = []
    manifest = directory / "package.json"
    if manifest.is_file():
        data = _config_data(manifest)
        if not isinstance(data, dict):
            return None
        written: list[str] = []
        versions = data.get("typesVersions")
        if isinstance(versions, dict):
            for mapping in versions.values():
                if isinstance(mapping, dict):
                    written += [t.replace("*", "index") for t in _condition_targets(list(mapping.values()))]
        written += [data[f] for f in ("types", "typings", "main") if isinstance(data.get(f), str)]
        for spelled in written:
            target = Path(os.path.normpath(directory / spelled))
            found += _file_candidates(target)
            if depth == 0 and target != directory:
                inner = _directory_candidates(target, 1)
                if inner is None:
                    return None
                found += inner
    found += _file_candidates(directory / "index")
    return found


def _pattern_targets(mapping: dict, spec: str) -> list[str]:
    """Every target an ``imports``/``exports`` map gives ``spec``: an exact
    key and every one-``*`` pattern that fits it, through all conditions."""
    matched: list[tuple[object, str | None]] = []
    if spec in mapping:
        matched.append((mapping[spec], None))
    for key, value in mapping.items():
        if isinstance(key, str) and key.count("*") == 1 and key != spec:
            prefix, suffix = key.split("*")
            if spec.startswith(prefix) and spec.endswith(suffix) and len(spec) >= len(prefix) + len(suffix):
                matched.append((value, spec[len(prefix) : len(spec) - len(suffix)]))
    return [t.replace("*", star) if star is not None else t for value, star in matched for t in _condition_targets(value)]


def _package_candidates(repo: "_Repo", specifier: str) -> list[Path] | None:
    """Every file of the checkout a bare ``specifier`` may load: in each
    folder whose ``package.json`` bears its package name (a workspace
    package, or the package itself by self-reference), every ``exports``
    condition's target for its subpath, and the folder's own candidates
    (:func:`_directory_candidates`) or the subpath's. None when a manifest
    cannot be read."""
    from flag_cleanup import ts_workspace

    parsed = ts_workspace._package_name(specifier)
    if parsed is None:
        return []
    _name, subpath = parsed
    found: list[Path] = []
    for directory in ts_workspace.named(specifier, str(repo.root)):
        if "node_modules" in directory.parts:
            continue
        data = _config_data(directory / "package.json")
        if not isinstance(data, dict):
            return None
        exports = data.get("exports")
        written: list[str] = []
        if isinstance(exports, dict) and any(isinstance(k, str) and k.startswith(".") for k in exports):
            written = _pattern_targets(exports, subpath)
        elif exports is not None and subpath == ".":
            written = _condition_targets(exports)
        places = [Path(os.path.normpath(directory / w)) for w in written if w.startswith("./")]
        places.append(directory if subpath == "." else Path(os.path.normpath(directory / subpath)))
        for place in places:
            found += _file_candidates(place)
            inner = _directory_candidates(place)
            if inner is None:
                return None
            found += inner
    return found


def _type_roots(chain: list) -> list[Path]:
    """A config's ``typeRoots`` outside ``node_modules``, resolved from the
    config that sets them (the default, ``node_modules/@types`` above it,
    holds only packages); a root that is no string is the filesystem's."""
    from flag_cleanup import cross_file_ts

    try:
        roots, declared = cross_file_ts._in_force(chain, "typeRoots", None)
    except cross_file_ts._Unknown:
        return [Path("/")]
    if roots is None or declared is None:
        return []
    found = []
    for root in roots if isinstance(roots, list) else [roots]:
        if not isinstance(root, str):
            return [Path("/")]
        resolved = Path(os.path.normpath(Path(declared).parent / root)).resolve()
        if "node_modules" not in resolved.parts:
            found.append(resolved)
    return found


def _literal_base(folder: Path, spelled: object) -> Path | None:
    """The folder or file a config path names up to its first wildcard,
    resolved from the config's folder; None when it is not a string or names
    the config directory template."""
    if not isinstance(spelled, str) or "${" in spelled:
        return None
    literal = []
    for part in spelled.replace("\\", "/").split("/"):
        if any(ch in part for ch in "*?[{"):
            break
        literal.append(part)
    try:
        return Path(os.path.normpath(folder.joinpath(*literal))).resolve()
    except (OSError, RuntimeError):
        return None


def _strings(value: object) -> list[object]:
    """A config list's entries; a lone non-list value as one entry."""
    if value is None:
        return []
    return list(value) if isinstance(value, list) else [value]


def _config_assigns_fields(config: Path, stop: Path, script: bool) -> bool:
    """Whether a compiler config may emit class fields as assignments: its
    effective ``useDefineForClassFields`` (through ``extends``) is false,
    or unset with a ``target`` below ES2022 or none; any link it cannot
    read counts as false. For a JavaScript file (``script``), only when the
    config sets ``allowJs`` or ``checkJs``."""
    from flag_cleanup import cross_file_ts

    try:
        chain = cross_file_ts._inheriting(config, stop, (), False)
        if script:
            allow, _at = cross_file_ts._in_force(chain, "allowJs", None)
            check, _at = cross_file_ts._in_force(chain, "checkJs", None)
            if allow is not True and check is not True:
                return False
        explicit, _at = cross_file_ts._in_force(chain, "useDefineForClassFields", None)
        target, _at = cross_file_ts._in_force(chain, "target", None)
    except (cross_file_ts._Unknown, OSError, UnicodeDecodeError, ValueError, RuntimeError):
        return True
    if isinstance(explicit, bool):
        return not explicit
    if explicit is not None:
        return True
    return not (isinstance(target, str) and _DEFINING_TARGET.match(target) is not None)


def _tree_path(repo: "_Repo", node: Node) -> str | None:
    """The scanned file a node is in."""
    root = node
    while root.parent is not None:
        root = root.parent
    text = root.text  # root-text-ok: an identity test, no offsets taken
    for path, tree in getattr(repo, "sources", ()):
        if tree.end_byte == root.end_byte and tree.text == text:  # root-text-ok: an identity test
            return str(Path(path).resolve())
    return None


def _machinery_read_out(repo: "_Repo") -> tuple[str, int] | None:
    """Where a scanned file reads modules out of the machinery's own
    properties (``_machinery_escapes(tree, own=True)``: ``require.cache[k]
    .exports``, ``module.parent.exports``, ``module.children``), which may
    reach a handed instance around the import follower, or None. Kept per
    run. Alone such a read is a loader by a name this does not read."""
    cache = repo.__dict__
    if "_machinery_read_out" not in cache:
        found = None
        for path, tree in getattr(repo, "sources", ()):
            text = tree.text  # root-text-ok: a prefilter, no offsets taken
            if not any(word in text for word in (b"module", b"require", b"mainModule")):
                continue
            nodes = _machinery_escapes(tree, own=True)
            if nodes:
                found = (_shown(repo, str(Path(path).resolve())), nodes[0].start_point[0] + 1)
                break
        cache["_machinery_read_out"] = found
    return cache["_machinery_read_out"]


def _machinery_handed(repo: "_Repo") -> tuple[str, int] | None:
    """Where the module machinery leaves a file anywhere in the checkout
    (:func:`_machinery_escapes`): an argument, a return value, an array, a
    spread, ``module.exports = module``, and any store under a property key
    (``exports.load = require``, ``{ load: module.require }``, ``this.r =
    require``, a class field, ``export { M }``, ``global.load = require``,
    ``Object.assign(globalThis, { load: require })``). Once stored or handed
    on it may be read back under any name (``Object.values(reg)[0]``,
    ``for…in``, ``with``, a computed key, a bare global), so the read
    refuses outright. None when nothing leaves.

    The one exception is :func:`_handed_into_pattern`: ``require`` in an
    object literal handed straight to the one constructor or function whose
    parameter destructures exactly that key, every use of the key anywhere
    only calling it or handing it where it is only called
    (:func:`_handed_key_misuse`: ``this.key = key``, ``this.key(…)``, a
    positional argument of a function that only calls it). Its calls are
    then ``require`` called by another name, judged as ``require(…)`` is.
    Void when a setter may catch ``this.key = key``: the class does not
    declare ``key`` as a field it defines, or extends what this cannot
    resolve (:func:`_handed_classes`); when ``this.key = key`` is anywhere
    but in that class's own constructor and methods; or any file reads modules out of the
    machinery's own properties (:func:`_machinery_read_out`), which may
    reach the instance around the import follower. Kept per run."""
    cache = repo.__dict__
    if "_machinery_handed" in cache:
        return cache["_machinery_handed"]
    found: tuple[str, int] | None = None
    for path, tree in getattr(repo, "sources", ()):
        text = tree.text  # root-text-ok: a prefilter, no offsets taken
        if not any(word in text for word in (b"module", b"require", b"Reflect", b"arguments", b"mainModule", b"prototype")):
            continue
        here = str(Path(path).resolve())
        for node in _machinery_escapes(tree):
            key = _handed_require_key(node) if node.type in ("identifier", "shorthand_property_identifier") else None
            if (
                key is not None and _handed_into_pattern(repo, here, node, key)
                and (classes := _handed_classes(repo, here, node, key)) is not None
                and _handed_key_misuse(repo, key, classes) is None and _machinery_read_out(repo) is None
            ):
                continue  # `new AdapterManager({ loadAdapterFromPath: require })`
            found = (_shown(repo, here), node.start_point[0] + 1)
            break
        if found is not None:
            break
    cache["_machinery_handed"] = found
    return found


def _paths_write(tree: Node) -> Node | None:
    """A write to the module search paths: an assignment to, or a mutating
    call on, a ``.paths`` or ``.globalPaths`` member of a machinery
    expression; a write of ``_nodeModulePaths``/``_resolveLookupPaths`` on
    one; or a write of the ``NODE_PATH`` variable."""
    names, _binders = _machinery_names(tree)
    for node in ts_syntax._walk(tree):
        if node.type != "member_expression":
            continue
        key = _member_key(node)
        if key not in ("paths", "globalPaths", "_nodeModulePaths", "_resolveLookupPaths", "NODE_PATH"):
            continue
        owner = node.child_by_field_name("object")
        parent = node.parent
        written = parent is not None and parent.type in ("assignment_expression", "augmented_assignment_expression") and parent.child_by_field_name("left") == node
        if key == "NODE_PATH":
            if written and owner is not None and _member_key(_unwrapped(owner)) == "env":
                return node
            continue
        if not _machinery_expression(owner, names):
            continue
        if written:
            return node
        if key in ("paths", "globalPaths") and parent is not None:
            if parent.type == "member_expression" and _member_key(parent) in (
                "push", "unshift", "splice", "fill", "copyWithin", "reverse", "sort", "length"
            ):
                return node
            if parent.type == "subscript_expression" and parent.parent is not None and parent.parent.type in (
                "assignment_expression", "augmented_assignment_expression"
            ) and parent.parent.child_by_field_name("left") == parent:
                return node
    return None


def _paths_written(repo: "_Repo") -> tuple[str, int] | None:
    """Where a scanned file writes the module search paths
    (:func:`_paths_write`), or None. Kept per run."""
    cache = repo.__dict__
    if "_paths_written" not in cache:
        found = None
        for path, tree in getattr(repo, "sources", ()):
            text = tree.text  # root-text-ok: a prefilter, no offsets taken
            if b"aths" not in text and b"NODE_PATH" not in text:
                continue
            node = _paths_write(tree)
            if node is not None:
                found = (_shown(repo, str(Path(path).resolve())), node.start_point[0] + 1)
                break
        cache["_paths_written"] = found
    return cache["_paths_written"]


def _imports_key_matches(here: str, spec: str) -> bool:
    """Whether a ``#name`` specifier matches an ``imports`` key (exact, or a
    ``*`` pattern) of the nearest ``package.json`` above ``here``: the only
    one Node resolves it through."""
    folder = Path(here).resolve().parent
    for directory in (folder, *folder.parents):
        manifest = directory / "package.json"
        if not manifest.is_file():
            continue
        imports = (_manifest(manifest) or {}).get("imports")
        if not isinstance(imports, dict):
            return False
        for pattern in imports:
            if not isinstance(pattern, str):
                continue
            if pattern == spec:
                return True
            if "*" in pattern:
                head, _, tail = pattern.partition("*")
                if spec.startswith(head) and spec.endswith(tail) and len(spec) >= len(head) + len(tail):
                    return True
        return False
    return False


def _plain_loader_call(call: Node) -> bool:
    """Whether a call is ``require(…)`` or ``import(…)`` by those names
    themselves: the loaders that resolve from the calling file's folder."""
    callee = call.child_by_field_name("function")
    callee = _unwrapped(callee) if callee is not None else None
    return callee is not None and (callee.type == "import" or (callee.type == "identifier" and _text(callee) == "require"))


def _loader_aliases(tree: Node) -> frozenset[str]:
    """Names a file binds or assigns to a loader: ``const r = require``,
    ``const { require: r } = module``, ``const r = module.require``,
    ``const r = createRequire(x)``, ``r = require.main.require``."""
    names: set[str] = set()
    for node in ts_syntax._walk(tree):
        if node.type == "variable_declarator":
            target, value = node.child_by_field_name("name"), node.child_by_field_name("value")
        elif node.type == "assignment_expression":
            target, value = node.child_by_field_name("left"), node.child_by_field_name("right")
        else:
            continue
        if target is None or value is None:
            continue
        if target.type == "object_pattern":
            for pair in target.named_children:
                key = pair.child_by_field_name("key") if pair.type == "pair_pattern" else pair
                bound = pair.child_by_field_name("value") if pair.type == "pair_pattern" else pair
                if key is not None and bound is not None and bound.type in ("identifier", "shorthand_property_identifier_pattern") and _text(key).strip("'\"`") in _BASED_LOADER_MEMBERS:
                    names.add(_text(bound))
            continue
        if target.type == "identifier" and _is_loader_value(_unwrapped(value)):
            names.add(_text(target))
    return frozenset(names)


def _is_loader_value(value: Node) -> bool:
    if value.type == "identifier":
        return _text(value) == "require"
    if value.type == "member_expression":
        key = _member_key(value)
        return key in _BASED_LOADER_MEMBERS or (key == "bind" and _is_loader_value(_unwrapped(value.child_by_field_name("object"))))
    if value.type == "call_expression":
        callee = value.child_by_field_name("function")
        return callee is not None and _text(callee).endswith("createRequire")
    return False


def _module_rooted(value: Node, rooted: frozenset[str]) -> bool:
    """Whether a value is reached from Node's module machinery: ``module``,
    ``require`` (``require.main``), ``process`` (``process.mainModule``),
    ``require('module')``/``require('node:module')``, anything reached
    through ``.constructor`` or ``.prototype``, or a name bound to one of
    these (``rooted``)."""
    value = _unwrapped(value)
    if value.type == "identifier":
        return _text(value) in ("module", "require", "process") or _text(value) in rooted
    if value.type == "member_expression":
        if _member_key(value) in ("constructor", "prototype"):
            return True
        owner = value.child_by_field_name("object")
        return owner is not None and _module_rooted(owner, rooted)
    if value.type == "subscript_expression":
        owner = value.child_by_field_name("object")
        return owner is not None and _module_rooted(owner, rooted)
    if value.type == "call_expression":
        callee = value.child_by_field_name("function")
        items = _call_items_of(value)
        return (
            callee is not None and _unwrapped(callee).type == "identifier" and _text(_unwrapped(callee)) == "require"
            and len(items) == 1 and _decoded_string(_unwrapped(items[0])) in ("module", "node:module")
        )
    return False


def _module_rooted_names(tree: Node) -> frozenset[str]:
    """Names a file binds or assigns to a module-rooted value
    (:func:`_module_rooted`): ``const M = require('module')``, ``const m =
    module``, ``x = require.main``, followed through each other."""
    pairs = []
    for node in ts_syntax._walk(tree):
        if node.type == "variable_declarator":
            target, value = node.child_by_field_name("name"), node.child_by_field_name("value")
        elif node.type == "assignment_expression":
            target, value = node.child_by_field_name("left"), node.child_by_field_name("right")
        else:
            continue
        if target is not None and value is not None and target.type == "identifier":
            pairs.append((_text(target), value))
    names: set[str] = set()
    while True:
        grown = {name for name, value in pairs if name not in names and _module_rooted(value, frozenset(names))}
        if not grown:
            return frozenset(names)
        names |= grown


def _unbased_loader_specifier(call: Node, aliases: frozenset[str], rooted: frozenset[str] = frozenset()) -> Node | None | bool:
    """For a call of a loader that may resolve from another folder than the
    caller's (``require.main.require``, ``process.mainModule.require``,
    ``module.require``, ``Module._load``, ``createRequire(x)(…)``, an alias
    of any, ``require.resolve(…, { paths })``): the specifier node (None
    when it is missing). False for any other call, ``require(…)`` and
    ``import(…)`` themselves included. ``x.require(…)`` counts on any object
    with a literal specifier, but with a computed one only when ``x`` is
    module-rooted (:func:`_module_rooted`): another object's ``require``
    method called with a name is the computed-name residue, as
    ``require(name)`` is."""
    callee = call.child_by_field_name("function")
    callee = _unwrapped(callee) if callee is not None else None
    if callee is None:
        return False
    items = _call_items_of(call)
    if callee.type == "import" or (callee.type == "identifier" and _text(callee) == "require"):
        return False  # resolved from the caller's folder; a computed name is the ruled residue
    shift = 0
    if callee.type == "member_expression" and _member_key(callee) in ("call", "apply"):
        shift = 1
        callee = _unwrapped(callee.child_by_field_name("object"))
    based = False
    if callee.type == "identifier":
        based = _text(callee) in aliases and _text(callee) != "require"
    elif callee.type == "member_expression":
        key = _member_key(callee)
        owner = _unwrapped(callee.child_by_field_name("object"))
        based = key in _BASED_LOADER_MEMBERS or (
            key == "resolve" and len(items) > 1 + shift and _is_loader_value(owner)
        ) or (key == "bind" and _is_loader_value(owner))
    elif callee.type == "call_expression":
        inner = callee.child_by_field_name("function")
        inner = _unwrapped(inner) if inner is not None else None
        based = inner is not None and (
            _text(inner).endswith("createRequire")
            or (inner.type == "member_expression" and _member_key(inner) == "bind" and _is_loader_value(_unwrapped(inner.child_by_field_name("object"))))
        )  # `createRequire(x)('./m')`, `require.bind(null)('./m')`; not `require('./m')()`
    if not based:
        return False
    if len(items) <= shift:
        return None
    spec = _unwrapped(items[shift])
    if (
        callee.type == "member_expression" and _member_key(callee) == "require" and _decoded_string(spec) is None
        and not _module_rooted(callee.child_by_field_name("object"), rooted)
    ):
        return False  # `this.requirements().require(target)`: a method by that name, handed a name
    return spec


def _unbased_load(repo: "_Repo") -> tuple[str, int] | None:
    """Where a scanned file loads by a loader whose base this cannot tell
    with a relative, absolute or computed specifier
    (:func:`_unbased_loader_specifier`): ``require.main.require('./flags')``
    from a subfolder, ``createRequire(other)('./flags')``,
    ``require('module')._load('./server/flags')``. Such a load may reach
    any module of the checkout, so it is not resolved at all.

    And a call that may load by a computed name through the module
    machinery (:func:`_computed_require_call`) in a file that touches it
    (:func:`_module_touching`). None when there is none. Kept per run."""
    cache = repo.__dict__
    if "_unbased_load" in cache:
        return cache["_unbased_load"]
    found: tuple[str, int] | None = None
    for path, tree in getattr(repo, "sources", ()):
        text = tree.text  # root-text-ok: a prefilter, no offsets taken
        if not any(word in text for word in (b"req", b"import", b"_load", b"_resolveFilename", b"module", b"arguments", b"Reflect", b"prototype")):
            continue
        aliases = _loader_aliases(tree)
        rooted = _module_rooted_names(tree)
        touching = _module_touching(tree)
        for node in ts_syntax._walk(tree):
            if node.type != "call_expression":
                continue
            if touching and _computed_require_call(node):
                found = (_shown(repo, str(Path(path).resolve())), node.start_point[0] + 1)
                break
            spec = _unbased_loader_specifier(node, aliases, rooted)
            if spec is False:
                continue
            value = _decoded_string(spec) if spec is not None else None
            if spec is None or value is None or value.startswith((".", "/")):
                found = (_shown(repo, str(Path(path).resolve())), node.start_point[0] + 1)
                break
        if found is not None:
            break
    cache["_unbased_load"] = found
    return found


def _untracked_load(repo: "_Repo", modules: frozenset[str], values: "_ModuleValues") -> tuple[str, int] | None:
    """Where a call loads one of ``modules`` (:func:`_spelled_loads`) by a
    loader :func:`_module_values` does not follow, its result being no
    module value it knows (``const r = require; r('./flags')``,
    ``module.require('./flags')``, ``createRequire(…)('./flags')``,
    ``require(`./flags`)``): the module object is then held where no write
    or copy onto it is seen. None when every such call is a known value.
    Kept per run."""
    cache = repo.__dict__.setdefault("_untracked_load", {})
    if modules in cache:
        return cache[modules]
    stems = _symlink_stems(repo, modules)
    found: tuple[str, int] | None = None
    for path, tree in getattr(repo, "sources", ()):
        here = str(Path(path).resolve())
        for call in _spelled_loads(repo, here, tree, modules, stems):
            if (here, call.start_byte, call.end_byte) not in values.spans:
                found = (_shown(repo, here), call.start_point[0] + 1)
                break
        if found is not None:
            break
    cache[modules] = found
    return found


def _relative_load_reaches(repo: "_Repo", here: str, spec: str, modules: frozenset[str]) -> bool:
    """Whether a relative or absolute specifier handed to a loader this does
    not follow loads one of ``modules``: it resolves to one (links
    followed), or names a folder whose package entry may be one. One that
    resolves to nothing loads nothing (Node throws)."""
    from flag_cleanup import ts_scope

    joined = Path(spec) if spec.startswith("/") else Path(here).parent / spec
    if joined.is_dir() and (joined / "package.json").is_file():
        return _package_entry_may_be(joined, "", modules)
    target = ts_scope.resolve(here, spec, repo.scope_files().repo_dir)
    return target is not None and str(Path(target).resolve()) in modules


def _package_entry_may_be(folder: Path, subpath: str, modules: frozenset[str]) -> bool:
    """Whether loading ``subpath`` of the package in ``folder`` (its entry
    when empty) may be one of ``modules``: an ``exports`` map naming one or
    with a pattern, a ``main``/``index`` that is one, or a subpath that
    resolves to one or to nothing."""
    from flag_cleanup import ts_scope

    manifest = _manifest(folder / "package.json") or {}
    exports = manifest.get("exports")
    if exports is not None:
        targets: list[str] = []

        def collect(value) -> None:
            if isinstance(value, str):
                targets.append(value)
            elif isinstance(value, dict):
                for inner in value.values():
                    collect(inner)
            elif isinstance(value, list):
                for inner in value:
                    collect(inner)

        collect(exports)
        return any("*" in t or str((folder / t).resolve()) in modules for t in targets)
    if subpath:
        target = ts_scope.resolve(str(folder / "package.json"), "./" + subpath, str(folder))
        return target is None or str(Path(target).resolve()) in modules
    main = manifest.get("main")
    entry = "./" + main if isinstance(main, str) and main else "./index"
    target = ts_scope.resolve(str(folder / "package.json"), entry, str(folder))
    return target is None or str(Path(target).resolve()) in modules


def _bare_load_reaches(repo: "_Repo", here: str, spec: str, modules: frozenset[str], spelled: bool) -> bool:
    """Whether a bare specifier handed to a loader this does not follow can
    reach one of ``modules``: it resolves to one, or names an install linked
    into the checkout or a package of the checkout that may hand one back
    (:func:`_folder_may_load`). ``spelled``: the file spells a module's stem,
    which a path alias resolving to it must. An alias no configuration here
    spells is not followed (in a ``require``/``import`` it is, as a module
    value)."""
    from flag_cleanup import ts_scope

    if _linked_install(here, spec) is not None:
        return _loads_module(repo, here, spec, modules)
    package = _package_name(spec)
    dirs = _package_dirs(_checkout_top(repo.root)).get(package, []) if package is not None else []
    if dirs:
        if _foreign_package(repo, spec, modules):
            return _package_may_load(repo, package, modules)
        # The package holding a module: what it hands out is a file of the scanned
        # sources, which can hand the class on only by a use refused where it is.
        # So only a load of the module itself counts.
        return any(_package_entry_may_be(Path(d), spec[len(package):].lstrip("/"), modules) for d in dirs)
    if not spelled or not _could_name(spec, _module_stems(modules)):
        return False  # a path alias reaches a file only by spelling its name (or its folder's)
    target = ts_scope.resolve(here, spec, repo.scope_files().repo_dir)
    return target is not None and str(Path(target).resolve()) in modules


def _symlink_stems(repo: "_Repo", modules: frozenset[str]) -> frozenset[bytes]:
    """The names a specifier may spell to reach one of ``modules``: their
    stems, and those of every link in the checkout to one of them or to a
    folder holding one (a link named otherwise is the same file). Kept per
    run."""
    cache = repo.__dict__.setdefault("_symlink_stems", {})
    if modules in cache:
        return cache[modules]
    stems = {s.encode() for s in _module_stems(modules)}
    targets = [Path(m).resolve() for m in modules]
    top = _checkout_top(repo.root)
    for current, directories, files in os.walk(top):
        directories[:] = [d for d in directories if d not in {"node_modules", ".git", ".worktrees"}]
        for name in (*directories, *files):
            entry = Path(current) / name
            if not entry.is_symlink():
                continue
            try:
                real = entry.resolve()
            except OSError:
                continue
            if any(t == real or t.is_relative_to(real) for t in targets):
                stems.add(name.split(".", 1)[0].encode())
    cache[modules] = frozenset(stems)
    return cache[modules]


def _nonboolean_why(repo: _Repo, path: str, callee: Node, accessor: str) -> str | None:
    """Why the read may return something other than a boolean: a declaration
    its callee can call is declared so. Which declarations: those
    :func:`_async_why` counts when the callee is not reached exactly (a bare
    call of a name the file declares reaches a binding of it; a read through
    a receiver reaches no unescaped local; anything else, any of them). The
    declarations a direct resolution judged always count (an aliased import
    reaches `getVariant`). A read reached exactly counts only those, and a
    write of the name that may replace one; a same-named declaration
    elsewhere is not its callee."""
    exact, why = _direct_reach(repo, path, callee)
    key = (str(Path(path).resolve()), callee.start_byte, callee.end_byte)
    followed, declarations = repo.__dict__.get("direct_trails", {}).get(key, (False, []))
    for where, node in declarations:
        tree = repo.tree(where)
        declared = _nonboolean_declared(node, tree) if tree is not None else None
        if declared is not None:
            return (
                f"{NONBOOLEAN_RESULT} `{declared}`, not a boolean ({_shown(repo, where)}:{node.start_point[0] + 1}), "
                "so the folded literal would replace a value of another type"
            )
    if exact and followed:
        # Reached exactly: the declarations it calls are those, unless a write
        # of the name replaces one.
        at = repo.nonbool_write.get(accessor)
        if at is None:
            return None
        return (
            f"{NONBOOLEAN_RESULT} `{at[2]}`, not a boolean ({at[0]}:{at[1]}), so the folded literal "
            "would replace a value of another type"
        )
    bare = callee.type == "identifier" and not repo.has_with(path) and repo.locally_declared(path, callee)
    if bare:
        at = repo.nonbool_binding.get(accessor)
    elif callee.type == "member_expression":
        at = repo.nonbool_member.get(accessor)
    else:
        at = repo.nonbool_at.get(accessor)
    if at is None:
        return None
    return (
        f"{NONBOOLEAN_RESULT} `{at[2]}`, not a boolean ({at[0]}:{at[1]}), so the folded literal "
        "would replace a value of another type"
    )


def decide(repo: _Repo, path: str, call: Node, callee: Node, accessor: str) -> tuple[str, str]:
    """``(decision, why)``; ``why`` says what stopped a LEAVE. A read the
    rules below would fold whose callee may be declared to return something
    other than a boolean (:func:`_nonboolean_why`) is left, and so is one whose
    file writes to the object it goes through (:func:`_written_holder`); a read
    they leave keeps their reason."""
    decision, why = _decide(repo, path, call, callee, accessor)
    if decision != LEAVE:
        replaced = _written_holder(repo, path, callee, accessor)
        if replaced is not None:
            return LEAVE, replaced
        nonboolean = _nonboolean_why(repo, path, callee, accessor)
        if nonboolean is not None:
            return LEAVE, nonboolean
    return decision, why


def _written_holder(repo: _Repo, path: str, callee: Node, accessor: str) -> str | None:
    """Why the object a member read goes through may no longer hold the member
    the repository declares: the reading file writes to it
    (:mod:`flag_cleanup.ts_held_writes`). That an imported module's member is
    not replaced is what a trusted accessor's declaration vouches for."""
    from flag_cleanup import ts_held_writes

    trusted = _trusted(repo, path, callee, accessor)[0]
    found = ts_held_writes.written(callee, repo.__dict__.setdefault("_held_writes", {}), imports=not trusted)
    if found is None:
        return None
    line, receiver, how = found
    return f"this file changes `{receiver}` (line {line}: {how}), so {accessor} may have been replaced on it"


def _decide(repo: _Repo, path: str, call: Node, callee: Node, accessor: str) -> tuple[str, str]:
    replaced = repo._replaced_hook_result(path, callee, accessor)
    if replaced is not None:
        return LEAVE, replaced
    top, promise_cast = _unwrap(call)
    if _boolean_consumed(top):
        # A Promise in a condition is always truthy: folding the read to the
        # flag's value would change which branch the customer's code takes.
        evidence = _promise_evidence(repo, path, call, callee, accessor)
        if evidence is not None:
            return LEAVE, f"a Promise in a condition is always truthy, and {evidence}"
        return LITERAL, ""
    if promise_cast:
        return LEAVE, "it is cast to a type other than boolean"
    use = _use_site_kind(top)
    if use == PROMISE_USE:
        return LEAVE, "its result is used as a Promise"
    if use == OBJECT_USE:
        return LEAVE, f"{OBJECT_RESULT} (a property is read from it), not as a boolean{_OBJECT_ADVICE}"
    bound = _bound_read_kind(top)
    if bound == PROMISE_USE:
        return LEAVE, "its result is bound to a name that is later used as a Promise"
    if bound == OBJECT_USE:
        return LEAVE, (
            f"{OBJECT_RESULT} once bound to a name (a property is read from it, or it is destructured), "
            f"not as a boolean{_OBJECT_ADVICE}"
        )
    # A declaration the callee can call that is, or could be, async is
    # evidence a declared `boolean` cannot outweigh: the accessor may be typed
    # `any`. Which declarations it can call: :func:`_async_why`; the one it
    # reaches directly is judged whatever its name there (an anonymous
    # default export, a renamed or default-exported binding).
    async_why = _async_why(repo, path, callee, accessor) or _package_promise_why(repo, path, call, callee, accessor)
    function, composite = _returned(top)
    if function is not None:
        if _has_async_token(function):
            if _logical_operand(top):
                # `return read || other()`: a Promise is truthy, so the
                # operator hands back the Promise, never `other()`; the
                # literal would change what the function resolves to.
                evidence = _promise_evidence(repo, path, call, callee, accessor)
                if evidence is not None:
                    return LEAVE, f"it is an operand of `&&`, `||` or `??` returned from an async function, and {evidence}"
            return LITERAL, ""
        annotated = declared_return_kind(function)
        if composite:
            if annotated == "sync":
                return (LEAVE, async_why) if async_why else (LITERAL, "")
            return LEAVE, "it is one arm of a returned expression in a function that is neither async nor annotated boolean"
        if annotated == "promise":
            return PROMISE, ""
        if annotated == "sync":
            return (LEAVE, async_why) if async_why else (LITERAL, "")
        if annotated == "other":
            return LEAVE, "it is returned from a function whose return type is neither Promise nor boolean"
    kind = repo.receiver_kind(path, call, callee, accessor)
    if kind is None and _package_receiver_kind(repo, path, call, callee, accessor) == "promise":
        # The installed package's own declaration of the receiver's type: as
        # certain as the repository's for a Promise, never taken as proof of
        # a boolean (a package's types can be augmented).
        kind = "promise"
    if kind == "promise":
        if function is not None:
            return PROMISE, ""
        return LEAVE, "the receiver's declared type makes it return a Promise and it is not returned"
    if kind == "sync":
        return LITERAL, ""
    if kind == "other":
        return LEAVE, "the receiver's declared type gives it no explicit boolean or Promise return type"
    if async_why is not None:
        return LEAVE, async_why
    # Declared nowhere in the repository as anything that may be async, and
    # returned from a function nothing annotates. The literal needs evidence
    # that the read is synchronous: the call reaches a declaration annotated
    # `boolean`, it is an audited SDK accessor, or the wrapper declares a
    # primitive return type. Without it, only a module-private wrapper whose
    # every caller in its own file only tests the result folds.
    owner = _returned_function(top)
    if owner is None:
        return LITERAL, ""
    if (
        _declared_boolean(repo, path, call, callee, accessor)
        or _audited_sync_read(repo, path, call, callee)
        or _declared_sync(owner)
        or _exact_sync(repo, path, callee)
        or _trusted(repo, path, callee, accessor)[0]
    ):
        return LITERAL, ""
    why = _private_only_tested(repo, path, owner)
    if why is not None:
        return LEAVE, f"{why}, and nothing says the read is synchronous{_UNBLOCK}"
    return LITERAL, ""


def refusal(sites: list[Site]) -> tuple[str, list[str]] | None:
    """The reason to refuse the whole flag, and the files, if any read must be left.

    A read that cannot be folded safely cannot stay while the others go: removal
    is flag-wide, so the flag is refused instead.
    """
    left = [site for site in sites if site.decision == LEAVE]
    if not left:
        return None
    first = left[0]
    # An entry unblocks the flag only if every read left has one.
    entries = [found.group(1) for site in left if (found := _ENTRY_ADVICE.search(site.why))]
    named = "`, `".join(dict.fromkeys(entries)) if len(entries) == len(left) else None
    why = _ENTRY_ADVICE.sub(lambda m: m.group(0).replace(m.group(1), named) if named else "", first.why)
    count = f"({len(left)} such read{'s' if len(left) != 1 else ''})"
    if first.why.startswith(OBJECT_RESULT):
        reason = f"a read of {first.accessor} whose result is an object, not a boolean: {why} {count}"
    elif first.why.startswith(NONBOOLEAN_RESULT):
        reason = f"a read of {first.accessor} whose result is not a boolean: {why} {count}"
    else:
        reason = f"an un-awaited read of {first.accessor} whose result may be a Promise: {why} {count}"
    return reason, sorted({site.path for site in left})


def plan(
    repo_dir: str, paths: list[str], flag_key: str, accessors: tuple[str, ...], language: str,
    optional_builtins: bool = True,
) -> list[Site]:
    """Every un-awaited accessor read in ``paths`` that is, or may be, of ``flag_key``, with its decision.

    With ``optional_builtins``, also every optional-chained read of the SDK's own
    ``boolVariation`` that the optional-chain rules fold, and every plain
    un-awaited one that a Promise-returning client may be making
    (:func:`_builtin_read_hazard`): those are only ever LEFT."""
    if language not in ("ts", "tsx", "js"):
        return []
    optional_mentioned = optional_builtins and _mentions_optional_builtin(paths)
    plain_builtins = optional_builtins and _builtin_hazard_possible(repo_dir, paths)
    if not accessors and not optional_mentioned and not plain_builtins:
        return []
    positions = rule_synthesis.positions_of(accessors)
    props = {n: p for n, p in positions.items() if isinstance(p, str)}
    # `isOff[1]`: the key at an argument index. Its reads are decided like a
    # first-argument accessor's, and only a literal may fold.
    indexes = {n: i for n, i in positions.items() if isinstance(i, int)}
    names = frozenset(a for a in accessors if rule_synthesis.plain_name(a) == a)
    # The SDK read the optional-chain rules fold without a configured accessor:
    # planned at those sites only, under the same proof.
    builtin = frozenset(_OPTIONAL_BUILTINS if optional_builtins else ()) - names
    names |= builtin
    # Only plain SDK reads to judge: their checks read single files, never the
    # repository's declarations.
    scanned = bool(accessors) or optional_mentioned
    repo = _Repo(repo_dir, names | frozenset(props) | frozenset(indexes), flag_key, scan=scanned)
    sites: list[Site] = []
    for path in dict.fromkeys(paths):
        if _EXTENSIONS.get(Path(path).suffix) is None:
            continue
        try:
            source = mock_stubs._read_exact(path)
        except (OSError, UnicodeDecodeError):
            continue
        if not any(n in source for n in (*names, *props, *indexes)):
            continue
        tree = repo.tree(path)
        if tree is None:
            continue
        for node in ts_syntax._walk(tree):
            if node.type != "call_expression":
                continue
            callee = node.child_by_field_name("function")
            if callee is None:
                continue
            if callee.type == "member_expression":
                prop = callee.child_by_field_name("property")
                name = _text(prop) if prop is not None else None
            elif callee.type == "identifier":
                name = _text(callee)
            else:
                continue
            optional = _is_optional(node, callee)
            if optional and not _optional_literal_comparison(node, callee):
                continue
            if name in builtin and (not optional or not scanned):
                # A plain SDK read is the seed rules', as it always was: it is
                # only LEFT, when its client may return a Promise.
                top, _cast = _unwrap(node)
                if optional or not plain_builtins or (top.parent is not None and top.parent.type == "await_expression"):
                    continue
                literal, could_name_key = _first_argument(node)
                if literal != flag_key and not could_name_key:
                    continue
                why = _builtin_read_hazard(repo, path, node, callee, name)
                if why is not None:
                    sites.append(
                        Site(path, name, (callee.start_byte, callee.end_byte), (node.start_byte, node.end_byte),
                             LEAVE, literal == flag_key, why, False, False)
                    )
                continue
            prop = props.get(name) if name not in names else None
            index = indexes.get(name) if name not in names and prop is None else None
            if prop is not None:
                literal, could_name_key = _property_argument(node, prop)
            elif index is not None:
                literal, could_name_key = _first_argument(node, index)
            elif name in names:
                literal, could_name_key = _first_argument(node)
            else:
                continue
            if literal != flag_key and not could_name_key:
                continue
            top, _cast = _unwrap(node)
            nonboolean = _nonboolean_why(repo, path, callee, name)
            if nonboolean is not None and (index is not None or (top.parent is not None and top.parent.type == "await_expression")):
                # An awaited read, or one at a key position, is folded by its own
                # rule, not by a decision here: a read declared to return
                # something other than a boolean must still refuse the flag.
                sites.append(
                    Site(path, name, (callee.start_byte, callee.end_byte), (node.start_byte, node.end_byte),
                         LEAVE, literal == flag_key, nonboolean, prop is not None, False)
                )
                continue
            if top.parent is not None and top.parent.type == "await_expression":
                continue
            if optional:
                # `c?.read("k") === true` / `?? false` folds to `c != null` or a
                # literal, and a Promise there compares unequal and coalesces to
                # itself: decided by the rules of a bare read, and a read the
                # rules would fold is still left when the receiver's type,
                # imported from an installed package, says it is not a boolean.
                decision, why = decide(repo, path, node, callee, name)
                if decision == LITERAL and _package_receiver_kind(repo, path, node, callee, name) == "promise":
                    decision, why = LEAVE, "the receiver's type, declared in an installed package, makes it return a Promise"
                elif decision == LITERAL and not _optional_read_proven_sync(repo, path, node, callee, name):
                    # Folded only when PROVEN synchronous by the repository's own
                    # declarations: anything else refuses.
                    decision, why = LEAVE, (
                        "nothing proves the accessor returns a boolean: the receiver must be a parameter whose "
                        "type, declared in the repository, gives it an explicit `boolean` return"
                    )
                if decision != LITERAL:
                    sites.append(
                        Site(path, name, (callee.start_byte, callee.end_byte), (node.start_byte, node.end_byte),
                             LEAVE, literal == flag_key,
                             f"it is read through optional chaining and compared, and {why or 'its result may be a Promise'}",
                             prop is not None, False)
                    )
                continue
            if index is not None:
                # A key-position read (`get(state.flags, "key", false)`) is
                # folded by its positional clone alone, as it always was. What
                # it must never do is fold where a Promise would decide the
                # code's path: in a condition (a Promise is always truthy) or
                # where the result is used as a Promise. Those refuse.
                why = _index_read_hazard(repo, path, node, callee, name)
                if why is None:
                    continue
                sites.append(
                    Site(path, name, (callee.start_byte, callee.end_byte), (node.start_byte, node.end_byte),
                         LEAVE, literal == flag_key, why, False, False)
                )
                continue
            decision, why = decide(repo, path, node, callee, name)
            if prop is not None and decision == LITERAL and not _sync_evidence(repo, path, node, callee, name):
                # Nothing says the read is not a Promise: a result that is
                # returned or passed on may be awaited or `.then`-ed by a
                # caller. Left as it always was, and listed by the residual scan.
                continue
            const_key = (
                prop is not None and decision == LITERAL and literal != flag_key
                and _key_constant(tree, node, prop, flag_key)
            )
            sites.append(
                Site(path, name, (callee.start_byte, callee.end_byte), (node.start_byte, node.end_byte),
                     decision, literal == flag_key or const_key, why, prop is not None, const_key)
            )
    return sites


def _declares_promise(node: Node) -> bool:
    """Whether a declaration says its result is a Promise: an ``async`` token,
    a Promise-naming JSDoc, or a return type or annotation naming one (a union
    with a Promise, an alias such as ``MaybePromise``, an overload signature)."""
    value = node.child_by_field_name("value")
    subject = value if value is not None and value.type in _FUNCTION_VALUES else node
    if _has_async_token(subject) or _jsdoc_promise(node):
        return True
    for owner in (subject, node):
        rtype = owner.child_by_field_name("return_type")
        if rtype is not None and _PROMISE_NAMED.search(_text(rtype)):
            return True
    annotation = node.child_by_field_name("type")
    return annotation is not None and _PROMISE_NAMED.search(_text(annotation)) is not None


def _index_read_hazard(repo: "_Repo", path: str, call: Node, callee: Node, accessor: str) -> str | None:
    """Why a key-position read may not become a literal: a declaration of
    ``accessor`` says it is async or returns a Promise (any use refuses); else
    a condition where one could be, or a Promise use. None otherwise."""
    # Closed by construction: an accessor with ANY declaration that is async or
    # Promise-returning (a receiver typed so, or an in-repo / `.d.ts` one: a
    # union, an overload, a re-export) is folded only as the direct operand of
    # `await` (those reads never reach here). No use of the un-awaited result
    # is enumerated. An accessor with no such declaration (lodash `get[1]`)
    # keeps the narrow rule below.
    if repo.receiver_kind(path, call, callee, accessor) == "promise" or (
        _package_receiver_kind(repo, path, call, callee, accessor) == "promise"
    ):
        return "its result is a Promise (the receiver's declared type), and only an awaited read may fold"
    top, _cast = _unwrap(call)
    yielded = top.parent is not None and top.parent.type == "yield_expression"
    # A callee reached directly and exactly calls only what the resolver
    # proved (:func:`_direct_reach`): another declaration of the name is not it.
    exact = not yielded and _direct_reach(repo, path, callee)[0]
    at = (repo.declared_promise_nonlocal if exact else repo.declared_promise).get(accessor)
    # An accessor the customer vouches for is neither async nor replaced.
    trusted = _trusted(repo, path, callee, accessor)[0]
    if at is not None and not trusted:
        return f"a declaration of {accessor} in the repository is async or returns a Promise ({at[0]}:{at[1]}), and only an awaited read may fold"
    # A callee reached DIRECTLY (a declaration of this file, an import from a
    # module of the checkout, a member of a namespace import of one) must be
    # PROVEN synchronous, whatever uses the result: an unannotated function, an
    # anonymous default export, an alias or a generic default of a Promise, or
    # a `const` holding what a wrapper returns, says nothing about it. A
    # declaration outside the checkout (a package's `get`) and a read through
    # any other receiver keep the rule below. So does a `yield` operand
    # (`yield call(isEnabled, KEY)`): its value goes to the generator's
    # driver, not to this code, and a saga middleware resolves a yielded
    # Promise to its value, which the literal gives it directly (the saga
    # pass, `ts_saga_yield`, decides that position).
    unproven = None if yielded or trusted else _direct_declaration_unproven(repo, path, callee)
    if unproven is not None:
        return f"{unproven}, so its un-awaited result could be a Promise, and only an awaited read may fold"
    if _boolean_consumed(top):
        evidence = _promise_evidence(repo, path, call, callee, accessor)
        if evidence is not None:
            return f"a Promise in a condition is always truthy, and {evidence}"
        return _written_holder(repo, path, callee, accessor)
    if _use_site_kind(top) == PROMISE_USE:
        return "its result is used as a Promise"
    return _written_holder(repo, path, callee, accessor)


#: Depth of re-exports (`export … from`, `export *`) followed to a declaration.
_EXPORT_DEPTH = 6


class _Trail(set):
    """The ``seen`` set of one direct resolution, and what it found on the
    way: whether every path ended at a declaration it judged (``exact``), and
    the modules it read (``modules``)."""

    def __init__(self) -> None:
        super().__init__()
        self.exact = True
        self.modules: set[str] = set()
        #: ``(path, node)`` of each declaration it judged (:func:`_value_unproven`).
        self.declarations: list[tuple[str, Node]] = []


def _unreached(seen: set) -> None:
    """Mark a direct resolution as ending somewhere it does not judge."""
    if isinstance(seen, _Trail):
        seen.exact = False


def _file_fact(repo: "_Repo", kind: str, file, compute) -> bool:
    """``compute(repo, path, root)`` for one parsed file, once per run."""
    cache = repo.__dict__.setdefault("_file_facts", {})
    key = (kind, file.path, len(file.source))
    if key not in cache:
        cache[key] = compute(repo, file.path, file.root)
    return cache[key]


def _rebinds_by_reflection(tree: Node) -> bool:
    """Whether code in the file can rebind one of its names unseen: a direct
    ``eval`` or a ``with`` statement."""
    return any(
        node.type == "with_statement" or (node.type == "identifier" and _text(node) == "eval")
        for node in ts_syntax._walk(tree)
    )


def _direct_reach(repo: "_Repo", path: str, callee: Node) -> tuple[bool, str | None]:
    """``(exact, why)``: :func:`_direct_declaration_unproven`'s answer, and
    whether the declarations it judged are EXACTLY what the callee can call.

    Exact: every path ended at a declaration it judged (none at a package,
    a parameter, an unresolved specifier or a fallback to every binding of
    the name), none of them proven unsafe, none an ambient (``declare``)
    declaration, no file it read can rebind by reflection (``eval``,
    ``with``), no rewire API in the checkout, and, for a bare name, the
    binding's scope holds the use. Then the callee is not an unescaped local
    binding of any other function (:func:`_async_why` leaves those out, and
    only those): such a binding is visible only inside its own function, where
    the resolver would have found it. Nothing here says which module runs or
    how it is compiled, and nothing needs to."""
    key = (str(Path(path).resolve()), callee.start_byte, callee.end_byte)
    if key in repo.direct:
        return repo.direct[key]
    trail = _Trail()
    why = _direct_resolution(repo, path, callee, trail)
    repo.__dict__.setdefault("direct_trails", {})[key] = (trail.exact, list(trail.declarations) + _beside_declarations(repo, trail))
    exact = trail.exact and why is None
    if exact:
        files = repo.scope_files()
        reader = files.file(path)
        exact = (
            reader is not None
            and not _file_fact(repo, "reflects", reader, lambda _r, _p, root: _rebinds_by_reflection(root))
            and not _module_scope_reflection(repo)
        )
        for module in trail.modules:
            if not exact:
                break
            read = files.file(module)
            exact = read is not None and not _file_fact(repo, "reflects", read, lambda _r, _p, root: _rebinds_by_reflection(root))
    repo.direct[key] = (exact, why)
    repo.__dict__.setdefault("direct_modules", {})[key] = frozenset(trail.modules)
    return exact, why


def _beside_declarations(repo: "_Repo", trail: "_Trail") -> list[tuple[str, Node]]:
    """The declarations a module's own declaration file (``flags.d.ts`` beside
    ``flags.js``) gives the names the trail reached: it types that module's
    exports, whichever file the resolver chose."""
    names = {_name_of(node) for _path, node in trail.declarations} - {None}
    for _path, node in trail.declarations:
        holder = node.parent
        while holder is not None and holder.type in ("assignment_expression", "parenthesized_expression"):
            left = holder.child_by_field_name("left") if holder.type == "assignment_expression" else None
            if left is not None and left.type == "member_expression":
                prop = left.child_by_field_name("property")
                if prop is not None:
                    names.add(_text(prop))
            holder = holder.parent
    found: list[tuple[str, Node]] = []
    for module in sorted(trail.modules | {p for p, _n in trail.declarations}):
        base = Path(module)
        stem = base.name.split(".", 1)[0]
        for suffix in (".d.ts", ".d.mts", ".d.cts"):
            beside = base.with_name(stem + suffix)
            if str(beside) == module or not beside.is_file():
                continue
            tree = repo.tree(str(beside))
            if tree is None:
                continue
            for node in ts_syntax._walk(tree):
                if (node.type in _CALLABLE_KINDS or node.type in _VALUE_KINDS) and _name_of(node) in names:
                    found.append((str(beside), node))
    return found


def _declaring_named_import(repo: "_Repo", path: str, callee: Node) -> bool:
    """Whether a bare ``callee`` is a plain named import (``import { isOn }``
    or ``import { isOn as on }``; never a namespace, default, ``import =`` or
    ``require`` binding, nor a type-only one) that is the reader's only
    binding of the name, so nothing shadows it where it is read, of a module
    of the checkout that declares the export itself. Accepted residue (user
    ruling, 2026-12-18): such a call is as exact as a namespace member read of
    that module, since an importer cannot reassign an ES import binding, so a
    write that names no member onto that module is judged as for one
    (:func:`_exact_member_hazard`). Only that: another declaration of the
    name anywhere still counts, as for any import."""
    if callee.type != "identifier":
        return False
    file = repo.scope_files().file(path)
    if file is None:
        return False
    name = _text(callee)
    imported = file.import_of(name)
    bound = file.binding_of(callee)
    if imported is None or bound is None or imported.type_only or imported.module is None:
        return False
    if imported.imported in (None, "default", "="):
        return False
    specifier = bound.parent
    if specifier is None or specifier.type != "import_specifier":
        return False
    statement = specifier
    while statement is not None and statement.type != "import_statement":
        if statement.type in ("program", "statement_block"):
            return False
        statement = statement.parent
    if statement is None or any(child.type == "type" for child in statement.children):
        return False
    if any(_text(child) in ("type", "typeof") for child in specifier.children if not child.is_named):
        return False
    key = (str(Path(path).resolve()), callee.start_byte, callee.end_byte)
    if key not in repo.direct:
        _direct_reach(repo, path, callee)
    _followed, declarations = repo.__dict__.get("direct_trails", {}).get(key, (False, []))
    module = str(Path(imported.module).resolve())
    return bool(declarations) and all(str(Path(at).resolve()) == module for at, _node in declarations)


def _reached_modules(repo: "_Repo", path: str, callee: Node) -> frozenset[str]:
    """The modules an exact direct reach of ``callee`` read (:func:`_direct_reach`)."""
    key = (str(Path(path).resolve()), callee.start_byte, callee.end_byte)
    if key not in repo.direct:
        _direct_reach(repo, path, callee)
    return repo.__dict__.get("direct_modules", {}).get(key, frozenset())


def _direct_declaration_unproven(repo: "_Repo", path: str, callee: Node) -> str | None:
    """Why the declaration a key-index read's callee reaches DIRECTLY is not
    proven synchronous (see :func:`_direct_reach`)."""
    return _direct_reach(repo, path, callee)[1]


def _direct_resolution(repo: "_Repo", path: str, callee: Node, seen: set) -> str | None:
    """Why the declaration a key-index read's callee reaches DIRECTLY is not
    proven synchronous, or ``None`` when it is, or when nothing is reached
    directly (a package import, a global, a parameter, any receiver but a
    namespace import of a checkout module).

    Reached directly: a bare name bound by a declaration of the reader's file
    or by an import (named, default, or a destructured ``require``) from a
    module of the checkout, or ``ns.name`` with ``ns`` a namespace import of
    one. Every declaration reached (each binding when the use's binding is
    ambiguous, every overload, every module an ``export *`` forwards) must be
    proven by :func:`_possibly_async` returning ``False``; a module of the
    checkout in which no declaration of the name can be followed is unproven."""
    from flag_cleanup import ts_scope

    files = repo.scope_files()
    file = files.file(path)
    if file is None:
        _unreached(seen)
        return None
    if callee.type == "identifier":
        name = _text(callee)
        alias = _file_fact(repo, f"import-alias:{name}", file, lambda _r, _p, root: _import_alias_line(root, name))
        if alias:
            # The scope resolver does not see `import isOn = N.load`, and its
            # value is not followed: whatever the use means, it is unproven.
            return f"`{name}` is an import alias ({_shown(repo, file.path)}:{alias}) whose value cannot be followed"
        bound = file.binding_of(callee)
        if bound is None or repo.has_with(path) or not _holds_use(repo, file, bound, callee):
            _unreached(seen)  # which binding the use means cannot be told exactly
        binders = [bound] if bound is not None else ts_scope.bindings(file.root, _text(callee))
        if not binders:
            _unreached(seen)  # a global
        for binder in binders:
            why = _binding_unproven(repo, files, file, binder, _text(callee), 0, seen)
            if why is not None:
                return why
        return None
    obj = callee.child_by_field_name("object") if callee.type == "member_expression" else None
    prop = callee.child_by_field_name("property") if callee.type == "member_expression" else None
    spelling = _own_exports(obj) if obj is not None else None
    if (
        spelling is not None
        and prop is not None
        and prop.type == "property_identifier"
        and _file_fact(repo, f"own-exports:{spelling}", file, lambda _r, _p, root: _commonjs_exports(root, spelling))
    ):
        # `module.exports.isOn(…)` in the module itself: its own export.
        return _export_unproven(repo, files, file.path, _text(prop), 0, seen)
    imported = file.import_of(_text(obj)) if obj is not None and obj.type == "identifier" else None
    if (
        prop is None
        or prop.type != "property_identifier"
        or imported is None
        or imported.imported is not None
        or imported.type_only
    ):
        _unreached(seen)
        return None  # not a namespace import: a receiver, decided as before
    return _import_unproven(repo, files, imported, _text(prop), 0, seen)


def _own_exports(node: Node) -> str | None:
    """``"module.exports"`` or ``"exports"`` when ``node``, the object of a
    member call, spells the file's own CommonJS exports object; whether it
    IS that object is :func:`_commonjs_exports`'s answer."""
    if node.type == "identifier":
        return "exports" if _text(node) == "exports" else None
    if node.type != "member_expression":
        return None
    obj, prop = node.child_by_field_name("object"), node.child_by_field_name("property")
    if (
        obj is not None and obj.type == "identifier" and _text(obj) == "module"
        and prop is not None and prop.type == "property_identifier" and _text(prop) == "exports"
    ):
        return "module.exports"
    return None


def _onto_exports(name: Node) -> bool:
    """Whether ``name`` (``module`` or ``exports``) heads the target of a
    computed write (``module.exports[k] = …``) or of a bulk copy
    (:func:`_bulk_copy`: ``Object.assign(exports, …)``)."""
    target = name
    parent = name.parent
    if _text(name) == "module" and parent is not None and parent.type == "member_expression":
        target = parent
    holder = target.parent
    while holder is not None and holder.type in _SEE_THROUGH:
        target, holder = holder, holder.parent
    if holder is None:
        return False
    if holder.type == "subscript_expression" and holder.child_by_field_name("object") == target:
        copy = _bulk_copy(holder)
        return copy is not None
    if holder.type == "arguments" and holder.parent is not None and holder.parent.type == "call_expression":
        copy = _bulk_copy(holder.parent)
        return copy is not None and (copy[0] is None or any(t.start_byte == target.start_byte for t in copy[0]))
    if holder.type == "member_expression" and holder.child_by_field_name("object") == target:
        call = holder.parent
        if call is not None and call.type == "call_expression" and call.child_by_field_name("function") == holder:
            copy = _bulk_copy(call)  # `exports.__defineGetter__(…)`
            return copy is not None and copy[0] is not None and any(t.start_byte == target.start_byte for t in copy[0])
    return False


def _commonjs_exports(root: Node, spelling: str) -> bool:
    """Whether ``spelling`` (:func:`_own_exports`) is, everywhere in the file
    ``root``, the file's own exports object: the file has no ``import`` or
    ``export`` statement and parses, binds neither ``module`` nor
    ``exports``, writes neither name, uses ``module`` only as
    ``module.exports``, and replaces the exports object only by an
    assignment that is a statement at its top (``module.exports = {…}``,
    which :func:`_export_lookup` reads), and never for ``exports``, which
    keeps the first object. Then ``module.exports.isOn(…)`` calls the export
    ``isOn`` the module declares, as an importer's ``require(…).isOn(…)``
    does."""
    from flag_cleanup import ts_scope

    if root.has_error or any(c.type in ("import_statement", "export_statement") for c in root.named_children):
        return False
    if ts_scope.bindings(root, "module") or ts_scope.bindings(root, "exports"):
        return False
    for current in ts_syntax._walk(root):
        if current.type != "identifier" or _text(current) not in ("module", "exports"):
            continue
        if _written_target(current):
            return False  # `exports = …`, `module = …`
        if _onto_exports(current):
            return False  # `exports[k] = …`, `Object.assign(module.exports, …)`: members this cannot name
        if _text(current) == "exports":
            continue
        parent = current.parent
        prop = parent.child_by_field_name("property") if parent is not None and parent.type == "member_expression" else None
        if prop is None or parent.child_by_field_name("object") != current or _text(prop) != "exports":
            return False  # `module` handed on, or another member of it
        if not _written_target(parent):
            continue
        holder = parent.parent
        statement = holder.parent if holder is not None else None
        if not (
            spelling == "module.exports"
            and holder is not None and holder.type == "assignment_expression"
            and holder.child_by_field_name("left") == parent
            and statement is not None and statement.type == "expression_statement"
            and statement.parent is not None and statement.parent.type == "program"
        ):
            return False  # the exports object is replaced where this cannot follow
    return True


def _export_name(node: Node | None) -> str | None:
    """The name an export specifier's name or alias spells: an identifier, or
    a string (``export { load as 'isOn' }``) unquoted, escapes decoded."""
    if node is None:
        return None
    if node.type != "string":
        return _text(node)
    from flag_cleanup import ctor_param_ts

    try:
        return ctor_param_ts._member_name(node)
    except (ValueError, OverflowError):
        return None


def _import_alias_name(node: Node) -> str | None:
    """The name a TS ``import name = N.x`` alias binds."""
    named = next((c for c in node.named_children if c.type != "comment"), None)
    return _text(named) if named is not None and named.type == "identifier" else None


def _import_alias_line(root: Node, name: str) -> int | None:
    """The line of the file's first import alias binding ``name``, if any."""
    for node in ts_syntax._walk(root):
        if node.type == "import_alias" and _import_alias_name(node) == name:
            return node.start_point[0] + 1
    return None


def _holds_use(repo: "_Repo", file, binder: Node, use: Node) -> bool:
    """Whether ``binder``'s declaration is what ``use`` means for certain: an
    import, or a declarator or function declaration whose scope holds the use.
    (A classic script's top level is excluded by :func:`_direct_reach`.)"""
    from flag_cleanup import ts_scope

    if ts_scope._in_import(binder):
        return True
    parent = binder.parent
    if parent is None or parent.child_by_field_name("name") != binder:
        return False
    if parent.type not in ("variable_declarator", "function_declaration", "generator_function_declaration"):
        return False
    scope = _declared_scope(parent)
    return scope is not None and scope.start_byte <= use.start_byte and use.end_byte <= scope.end_byte


def _import_unproven(repo: "_Repo", files, imported, name: str, depth: int, seen: set) -> str | None:
    """:func:`_direct_declaration_unproven` for export ``name`` of the module an import reaches."""
    if imported.module is None:
        # A package, or a specifier no resolver reads (a missing or generated
        # file, a bundler alias): nothing of the checkout can be judged, as
        # the name-wide scan cannot judge it either.
        _unreached(seen)
        return None
    if "node_modules" in Path(imported.module).parts:
        _unreached(seen)
        return None
    return _export_unproven(repo, files, imported.module, name, depth, seen)


def _shown(repo: "_Repo", path: str) -> str:
    root = repo.root if repo.root.is_dir() else repo.root.parent
    try:
        return Path(path).resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return Path(path).name


def _export_unproven(repo: "_Repo", files, module_path: str, name: str, depth: int, seen: set) -> str | None:
    """Why export ``name`` (``"default"``, or ``"="`` for what ``module.exports``
    or ``export =`` holds) of ``module_path`` is not proven synchronous, or
    ``None`` when every declaration it may be is proven."""
    found, why = _export_lookup(repo, files, module_path, name, depth, seen)
    if why is None and not found:
        return f"no declaration of `{name}` can be followed in {_shown(repo, module_path)}"
    return why


def _export_lookup(
    repo: "_Repo", files, module_path: str, name: str, depth: int, seen: set
) -> tuple[bool, str | None]:
    """``(whether the module exports name, why it is unproven or None)``."""
    from flag_cleanup import ts_scope

    shown = _shown(repo, module_path)
    if (module_path, name) in seen:
        return True, None  # a cycle: the other visit judges it
    seen.add((module_path, name))
    if depth > _EXPORT_DEPTH:
        return True, f"its declaration ({shown}) is re-exported too many times to follow"
    module = files.file(module_path)
    if module is None:
        return True, f"its declaration ({shown}) cannot be parsed"
    if isinstance(seen, _Trail):
        seen.modules.add(module.path)
    found = False
    stars: list[str | None] = []
    for statement in module.root.named_children:
        why: str | None = None
        if statement.type == "export_statement":
            default = any(c.type == "default" for c in statement.children)
            equals = any(c.type == "=" for c in statement.children)
            source = statement.child_by_field_name("source")
            declaration = statement.child_by_field_name("declaration")
            if default or equals:
                if (default and name == "default") or (equals and name in ("=", "default")):
                    target = declaration or statement.child_by_field_name("value") or next(
                        (c for c in statement.named_children if c.type != "comment"), None
                    )
                    found = True
                    why = _value_unproven(repo, files, module, target, depth, seen) if target is not None else (
                        f"its declaration ({shown}) cannot be read"
                    )
            elif declaration is not None:
                for node in _declared(declaration, name):
                    found = True
                    why = why or _value_unproven(repo, files, module, node, depth, seen)
            elif source is not None and any(c.type == "*" for c in statement.children):
                stars.append(_string_value(source))
            else:
                clause = next((c for c in statement.named_children if c.type in ("export_clause", "namespace_export")), None)
                if clause is not None and clause.type == "namespace_export":
                    if name in _text(clause).split():
                        found, why = True, f"it is a namespace re-export in {shown}"
                elif clause is not None:
                    for spec in clause.named_children:
                        local, alias = spec.child_by_field_name("name"), spec.child_by_field_name("alias")
                        exported = alias if alias is not None else local
                        if spec.type != "export_specifier" or exported is None or local is None:
                            continue
                        if _export_name(exported) != name:
                            continue
                        found = True
                        if source is not None:
                            why = why or _reexport_unproven(repo, files, module_path, _string_value(source), _text(local), depth, seen)
                        else:
                            why = why or _local_unproven(repo, files, module, _text(local), depth, seen)
        elif statement.type == "expression_statement" and statement.named_children:
            assignment = statement.named_children[0]
            if assignment.type == "assignment_expression":
                left = _text(assignment.child_by_field_name("left") or assignment)
                right = assignment.child_by_field_name("right")
                whole = left == "module.exports" and name in ("=", "default")
                if right is not None and (whole or left in (f"exports.{name}", f"module.exports.{name}")):
                    found = True
                    why = _value_unproven(repo, files, module, right, depth, seen)
                elif left == "module.exports" and right is not None:
                    found, why = _exports_object(repo, files, module, right, name, depth, seen)
                    found = found or why is not None
        if why is not None:
            return True, why
    for spec in stars:
        target = ts_scope.resolve(module_path, spec, files.repo_dir) if spec is not None else None
        if target is None:
            if spec is None:
                return True, f"{shown} re-exports a computed module"
            if not found:
                _unreached(seen)  # the name may be the package's
            continue  # a package, or a file no resolver reads
        if "node_modules" in Path(target).parts:
            if not found:
                _unreached(seen)
            continue
        here, why = _export_lookup(repo, files, str(Path(target).resolve()), name, depth + 1, seen)
        if why is not None:
            return True, why
        found = found or here
    return found, None


def _exports_object(repo, files, module, right: Node, name: str, depth: int, seen: set) -> tuple[bool, str | None]:
    """``module.exports = { … }``: the member ``name``, followed."""
    shown = _shown(repo, module.path)
    if right.type != "object":
        return True, f"its module ({shown}) assigns `module.exports` a value whose members cannot be read"
    found = False
    for member in right.named_children:
        if member.type == "spread_element" or (
            member.type == "pair" and (member.child_by_field_name("key") is None or member.child_by_field_name("key").type == "computed_property_name")
        ):
            return True, f"its module ({shown}) builds `module.exports` with a spread or computed key"
        if member.type == "shorthand_property_identifier" and _text(member) == name:
            found = True
            if (why := _local_unproven(repo, files, module, name, depth, seen)) is not None:
                return True, why
        elif member.type in ("pair", "method_definition") and _name_of(member) == name:
            found = True
            value = member.child_by_field_name("value") if member.type == "pair" else member
            if value is not None and (why := _value_unproven(repo, files, module, value, depth, seen)) is not None:
                return True, why
    return found, None


def _declared(declaration: Node, name: str) -> list[Node]:
    """The declarations of ``name`` an exported declaration statement holds."""
    if declaration.type == "ambient_declaration":
        return [n for c in declaration.named_children for n in _declared(c, name)]
    if declaration.type in ("lexical_declaration", "variable_declaration"):
        return [
            d for d in declaration.named_children
            if d.type == "variable_declarator" and _name_of(d) == name
        ]
    return [declaration] if _name_of(declaration) == name else []


def _reexport_unproven(repo, files, module_path: str, spec: str | None, name: str, depth: int, seen: set) -> str | None:
    from flag_cleanup import ts_scope

    target = ts_scope.resolve(module_path, spec, files.repo_dir) if spec is not None else None
    if target is None or "node_modules" in Path(target).parts:
        _unreached(seen)
        return None  # a package's export, or a file no resolver reads
    return _export_unproven(repo, files, str(Path(target).resolve()), name, depth + 1, seen)


def _local_unproven(repo, files, module, name: str, depth: int, seen: set) -> str | None:
    """Every top-level binding of ``name`` in ``module``, followed."""
    from flag_cleanup import ts_scope

    binders = [b for b in ts_scope.bindings(module.root, name) if _top_binding(b)]
    if not binders:
        return f"no declaration of `{name}` can be followed in {_shown(repo, module.path)}"
    for binder in binders:
        why = _binding_unproven(repo, files, module, binder, name, depth, seen)
        if why is not None:
            return why
    return None


def _top_binding(binder: Node) -> bool:
    """Whether ``binder`` binds a name at the top of its module (not a
    parameter, a block-scoped or a nested function's name)."""
    node: Node | None = binder.parent
    while node is not None:
        if node.type in ("statement_block", "class_body", "formal_parameters", "arrow_function", "catch_clause"):
            return False
        if node.type == "program":
            return True
        node = node.parent
    return False


def _binding_unproven(repo, files, file, binder: Node, name: str, depth: int, seen: set) -> str | None:
    """Why the declaration ``binder`` binds is not proven synchronous; ``None``
    when it is, or when it binds a value handed in (a parameter, a catch, a
    loop or destructuring variable): that is not reached directly."""
    from flag_cleanup import ts_scope

    parent = binder.parent
    if ts_scope._in_import(binder):
        imported = next((i for i in file.imports if i.local == name), None)
        if imported is None or imported.type_only:
            _unreached(seen)
            return None
        export = {None: "=", "=": "="}.get(imported.imported, imported.imported)
        return _import_unproven(repo, files, imported, export, depth, seen)
    if parent is None:
        _unreached(seen)
        return None
    if parent.type in ("function_declaration", "generator_function_declaration", "function_signature") and parent.child_by_field_name("name") == binder:
        # Every overload and the implementation, wherever the name is declared at this level.
        holder = parent.parent.parent if parent.parent is not None and parent.parent.type in ("export_statement", "ambient_declaration") else parent.parent
        nodes = [parent]
        if holder is not None:
            for child in holder.named_children:
                inner = child.child_by_field_name("declaration") if child.type == "export_statement" else child
                if inner is not None and inner.type == "ambient_declaration":
                    inner = next(iter(inner.named_children), None)
                if inner is not None and inner != parent and inner.type in ("function_declaration", "function_signature") and _name_of(inner) == name:
                    nodes.append(inner)
        for node in nodes:
            why = _value_unproven(repo, files, file, node, depth, seen)
            if why is not None:
                return why
        return None
    if parent.type == "variable_declarator" and parent.child_by_field_name("name") == binder:
        return _value_unproven(repo, files, file, parent, depth, seen)
    if binder.type == "shorthand_property_identifier_pattern" and parent.type == "object_pattern":
        # `const { isOn } = sdk`, `sdk` a namespace import of a checkout module.
        declarator = parent.parent
        value = declarator.child_by_field_name("value") if declarator is not None and declarator.type == "variable_declarator" else None
        if declarator is None or declarator.child_by_field_name("name") != parent or value is None or value.type != "identifier":
            _unreached(seen)
            return None
        imported = file.import_of(_text(value))
        if imported is None or imported.imported is not None or imported.type_only:
            _unreached(seen)
            return None
        return _import_unproven(repo, files, imported, name, depth, seen)
    if parent.type in ("assignment_expression", "augmented_assignment_expression"):
        line = parent.start_point[0] + 1
        return f"`{name}` is assigned at {_shown(repo, file.path)}:{line}"
    _unreached(seen)  # a parameter, a catch, a loop or destructured variable: handed in
    return None


def _value_unproven(repo, files, file, node: Node, depth: int, seen: set) -> str | None:
    """Why one declaration (a function, a declarator, a signature, an exported
    value) is not proven synchronous, or ``None``."""
    while node.type in _SEE_THROUGH and node.named_children:
        node = node.named_children[0] if node.type != "type_assertion" else node.named_children[-1]
    at = f"{_shown(repo, file.path)}:{node.start_point[0] + 1}"
    if node.type == "identifier":
        return _local_unproven(repo, files, file, _text(node), depth, seen)
    if node.type == "variable_declarator":
        value = node.child_by_field_name("value")
        if value is not None and value.type == "identifier" and node.child_by_field_name("type") is None:
            return _local_unproven(repo, files, file, _text(value), depth, seen)
    if node.type not in _CALLABLE_KINDS | _VALUE_KINDS | _FUNCTION_VALUES | {"generator_function_declaration"}:
        return f"its declaration ({at}) is a value that cannot be proven to return no Promise"
    ancestor = node.parent
    while ancestor is not None and ancestor.type != "program":
        if ancestor.type == "ambient_declaration":
            _unreached(seen)  # `declare function isOn(…)`: what runs is elsewhere
            break
        ancestor = ancestor.parent
    if isinstance(seen, _Trail):
        seen.declarations.append((file.path, node))
    if repo.declaration_verdict(file.path, file.root, node) is False:
        return None
    return f"its declaration ({at}) could be async"


def _key_constant(tree: Node, call: Node, prop: str, flag_key: str) -> bool:
    """Whether the ``prop`` value of ``call``'s object argument is a name bound
    exactly once in the file, by a ``const`` whose value is the flag's key: the
    declaration the key-constant rules recognise (``key_const._ts_key_consts``)."""
    from flag_cleanup import key_const, ts_scope

    args = call.child_by_field_name("arguments")
    obj = args.named_children[0] if args is not None and args.named_children else None
    if obj is None or obj.type != "object":
        return False
    values = [
        pair.child_by_field_name("value")
        for pair in obj.named_children
        if pair.type == "pair" and pair.child_by_field_name("key") is not None and _text(pair.child_by_field_name("key")) == prop
    ]
    if len(values) != 1 or values[0] is None or values[0].type != "identifier":
        return False
    name = _text(values[0])
    binders = ts_scope.bindings(tree, name)
    if len(binders) != 1:
        return False
    consts = key_const._ts_key_consts(tree, source_bytes.of(tree), flag_key)
    return any(const.name == name and any(n.id == binders[0].id for n in const.name_nodes) for const in consts)


def const_marks(sites: list[Site]) -> dict[str, frozenset[tuple[int, int, bytes]]]:
    """Per resolved path, ``(start, end, text)`` of each constant-keyed property
    read the run may mark (:attr:`Site.const_key`): what Gate 2 counts as a
    removable read of the constant (``key_const.marked_reads``)."""
    found: dict[str, set[tuple[int, int, bytes]]] = defaultdict(set)
    for site in sites:
        if site.const_key:
            data = Path(site.path).read_bytes()
            found[str(Path(site.path).resolve())].add((*site.call, data[site.call[0] : site.call[1]]))
    return {path: frozenset(spans) for path, spans in found.items()}


def managed_accessors(sites: list[Site]) -> frozenset[str]:
    """Accessors with at least one read that is not a plain literal fold."""
    return frozenset(site.accessor for site in sites if site.decision != LITERAL)


def marks(sites: list[Site], managed: frozenset[str], path: str) -> list[kotlin_sentinel.Mark]:
    """The sentinel marks for ``path``: literal reads by callee, promise reads whole."""
    data = Path(path).read_bytes()
    out = []
    for site in sites:
        if site.path != path or not site.keyed or (site.accessor not in managed and not site.prop):
            continue
        if site.decision == LITERAL:
            out.append(kotlin_sentinel.mark(data, *site.callee))
        elif site.decision == PROMISE:
            out.append(kotlin_sentinel.mark(data, *site.call, f"({PROMISE_TAG})"))
    return out
