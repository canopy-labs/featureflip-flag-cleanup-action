"""Inline a C# method the run reduced to a ``bool`` literal, at every call.

A helper that combined a flag with something else is left constant once the
flag folds and its parameter goes (:mod:`flag_cleanup.constant_args_csharp`)::

    public static bool IsOpen(bool flagOn, bool enforced) => flagOn || enforced;   // before
    public static bool IsOpen(bool enforced) => true;                              // after

and every caller still branches on it (``if (!Door.IsOpen(x)) return …;``).
Each call becomes the literal, which the engine's cascade folds as a flag read
written there would be, and the method goes with its doc comment. A class
the deletion leaves with no member goes too, and its file when nothing else
is left in it.

The sibling of :mod:`flag_cleanup.forwarder_csharp`, whose proof it reuses:

* **Own flag.** Only a method whose current body is ``=> true``/``=> false``
  or ``{ return true; }`` while the customer's body, the one method of that
  name in its type, was something else.
* **The method.** Either a static method of a top-level ``static`` class
  that is not ``partial`` or generic (every call is ``Owner.M(…)``, or a bare
  ``M(…)`` inside the class: :func:`flag_cleanup.cs_shared_pins._calls`, with
  ``_named_only_as_owner``, ``_bound_to_owner`` and the ``typeof`` scan), or
  a ``private`` method of a class that is not ``partial``, called only as
  ``M(…)``, ``this.M(…)`` or ``Owner.M(…)`` directly in it
  (:func:`flag_cleanup.method_param_csharp._private_calls`). The only member
  of its name, not ``virtual``/``abstract``/``override``/``new``/``extern``/
  ``partial``/``async``/``unsafe``, no attribute or type parameter, no
  parameter with a modifier, attribute or default. A ``public`` method of a
  project that may be packed, an ``internal`` one whose project grants
  ``InternalsVisibleTo`` outside the checkout, a string or ``cref`` naming
  it, and a file that does not parse spelling it refuse. A method group or
  ``nameof`` refuses through the call proofs.
* **Each call.** Outside any lambda, anonymous method or query but a Moq
  one (a scheduler may record it). Every argument can neither run code nor
  throw: a literal, ``default``, a local or parameter, ``this``, a field or
  non-virtual auto-property of the enclosing type (bare or on ``this``);
  ``!``, ``&&`` and ``||`` of ``bool`` values; a comparison of predefined
  types (never a user ``operator ==``); or an ``is`` pattern that is a
  literal, ``null``, ``not null``, or a property pattern whose properties are
  fields or auto-properties the subject's checkout type declares, matched
  against literals (a property pattern checks for null first). A property
  read off a value (a getter, or ``null``), ``Nullable.Value`` and a call
  refuse. Each name an argument
  reads that is not a parameter of the calling method must still be read
  elsewhere in its type: dropping the only read of a local, field or
  primary-constructor parameter would leave it unread (CS0219, CS0414,
  CS9113). The calling file must not spell ``dynamic``.
* **The emptied class.** Goes only when its name is spelled nowhere but at
  its declaration, in a self-closing ``<see cref="…"/>`` (deleted with its
  sentence, as the gate-family residue does) or in prose (a comment,
  a Markdown file; a text file may be a list of type names). Its file goes when only ``using`` directives and
  a namespace would be left.

The calls are marked as ``<sentinel>_<literal>()`` and replaced by seed rules
in the boolean-literal group; the method is a ``member`` mark and the class
a ``type`` mark, both deleted by ``csharp_ctor_param.toml``. A postcondition
re-reads every file: a sentinel left, a file that parses worse, or the method
still declared puts every byte back and the method is reported as kept.
"""

from __future__ import annotations

import logging
import os
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from tree_sitter import Node

from flag_cleanup import cs_doc_crefs
from flag_cleanup import (
    constant_args_csharp,
    cs_shared_pins,
    ctor_param_csharp,
    file_deletion,
    forwarder_csharp,
    git_ops,
    method_param_csharp,
    syntax,
)
from flag_cleanup.ctor_param_model import CSHARP_FORMS, choose_sentinel, render_rules, tidy, tidy_lines

logger = logging.getLogger(__name__)

INLINED = "inlined constant method"
KEPT = "kept constant method"

_BOOLEANS = frozenset({"true", "false"})
_CLASSES = ("class_declaration", "struct_declaration", "record_declaration")
_PURE_LEAVES = frozenset(
    {
        "boolean_literal", "null_literal", "integer_literal", "real_literal", "character_literal",
        "string_literal", "verbatim_string_literal", "raw_string_literal", "identifier", "this",
        "this_expression", "default_expression", "predefined_type",
    }
)
_COMPARISONS = frozenset({"==", "!=", "&&", "||", "<", ">", "<=", ">="})
_PATTERNS = frozenset(
    {
        "constant_pattern", "recursive_pattern", "property_pattern_clause", "subpattern", "negated_pattern",
        "and_pattern", "or_pattern", "parenthesized_pattern", "relational_pattern", "type_pattern",
        "expression_colon",
    }
)


def _walk(node: Node):
    stack = [node]
    while stack:
        current = stack.pop()
        yield current
        stack.extend(reversed(current.children))


def _text(node: Node) -> str:
    return node.text.decode("utf-8", "replace")


def _name(node: Node | None) -> str | None:
    found = node.child_by_field_name("name") if node is not None else None
    return _text(found).removeprefix("@") if found is not None else None


def _getter(member: Node) -> Node | None:
    """A get-only property's body: its ``=> …`` clause, or its one ``get``
    accessor (``None`` when it has a setter or no getter)."""
    arrow = next((c for c in member.children if c.type == "arrow_expression_clause"), None)
    if arrow is not None:
        return arrow
    accessors = next((c for c in member.children if c.type == "accessor_list"), None)
    listed = [a for a in (accessors.named_children if accessors is not None else ()) if a.type != "comment"]
    if len(listed) != 1 or listed[0].type != "accessor_declaration":
        return None
    keyword = next((c for c in listed[0].children if c.type in ("get", "set", "init")), None)
    if keyword is None or keyword.type != "get" or any(c.type in ("modifier", "attribute_list") for c in listed[0].children):
        return None
    return listed[0]


def literal_body(method: Node) -> str | None:
    """``true``/``false`` when ``method``'s whole body (a get-only
    property's getter) is that literal."""
    if method.type == "property_declaration":
        method = _getter(method)
        if method is None:
            return None
        if method.type == "arrow_expression_clause":
            parts = [c for c in method.named_children if c.type != "comment"]
            return _text(parts[0]) if len(parts) == 1 and parts[0].type == "boolean_literal" else None
    body = method.child_by_field_name("body") or next(
        (c for c in method.children if c.type in ("arrow_expression_clause", "block")), None
    )
    if body is None:
        return None
    if body.type == "arrow_expression_clause":
        parts = [c for c in body.named_children if c.type != "comment"]
    elif body.type == "block":
        statements = [c for c in body.named_children if c.type != "comment"]
        if len(statements) != 1 or statements[0].type != "return_statement":
            return None
        parts = [c for c in statements[0].named_children if c.type != "comment"]
    else:
        return None
    if len(parts) == 1 and parts[0].type == "boolean_literal":
        return _text(parts[0])
    return None


def _methods(root: Node):
    """``(owner name, method)`` for every method of a class, struct or record."""
    for node in _walk(root):
        if node.type not in ("method_declaration", "property_declaration"):
            continue
        owner = node.parent.parent if node.parent is not None else None
        if owner is not None and owner.type in _CLASSES and _name(owner) and _name(node):
            yield _name(owner), node


def constant_methods(original: str, content: str) -> list[tuple[str, str, str]]:
    """``(owner, method, literal)`` of each method ``content`` holds as a
    literal that ``original`` held, once and by the same name, as something
    else: the constant methods this run made."""
    if original == content:
        return []
    before: dict[tuple[str, str], list[Node]] = {}
    for owner, method in _methods(forwarder_csharp._parse(original)):
        before.setdefault((owner, _name(method) or ""), []).append(method)
    found: list[tuple[str, str, str]] = []
    for owner, method in _methods(forwarder_csharp._parse(content)):
        literal = literal_body(method)
        olds = before.get((owner, _name(method) or ""), [])
        if literal is not None and len(olds) == 1 and literal_body(olds[0]) is None:
            found.append((owner, _name(method) or "", literal))
    return list(dict.fromkeys(found))


# --- the proof ----------------------------------------------------------------------


@dataclass
class Plan:
    path: str
    owner: str
    name: str
    literal: str
    #: ``(start, end)`` of the method with its doc comment, or of the whole
    #: class when the deletion empties it.
    member: tuple[int, int]
    #: The class goes (a ``type`` mark) rather than the method alone.
    whole_type: bool = False
    #: The file goes: nothing but usings and a namespace would be left.
    whole_file: bool = False
    #: ``(path, start, end)`` of each call.
    calls: list[tuple[str, int, int]] = field(default_factory=list)
    #: path -> ``(tag, text)`` cref rewrites.
    crefs: dict[str, list[tuple[bytes, bytes | None]]] = field(default_factory=dict)
    #: path -> ``(start, end, name)`` of each test that called it, which goes.
    tests: dict[str, list[tuple[int, int, str]]] = field(default_factory=dict)
    #: path -> offsets of ``(`` and ``)`` that make a misparsed
    #: ``x is null && y`` read as C# binds it (:func:`_misparsed_is`).
    parens: dict[str, set[tuple[int, int]]] = field(default_factory=dict)


_PREDEFINED = frozenset(
    {"bool", "int", "long", "short", "byte", "sbyte", "uint", "ulong", "ushort", "char", "string",
     "double", "float", "decimal", "nint", "nuint"}
)
_LITERALS = frozenset(
    {"boolean_literal", "null_literal", "integer_literal", "real_literal", "character_literal",
     "string_literal", "verbatim_string_literal", "raw_string_literal"}
)


class _Purity:
    """Whether an argument can be dropped without dropping anything it does:
    no call, no getter that is not a field's, no user operator, nothing that
    can throw. See the module docstring."""

    def __init__(self, readers, path: str):
        self.readers = readers
        self.path = path

    def __call__(self, node: Node) -> bool:
        return self.pure(node)

    def pure(self, node: Node) -> bool:
        kind = node.type
        if kind in _LITERALS or kind == "default_expression":
            return True
        if kind == "parenthesized_expression":
            inner = [c for c in node.named_children if c.type != "comment"]
            return len(inner) == 1 and self.pure(inner[0])
        if kind == "identifier":
            return self._name(node)
        if kind in ("this", "this_expression"):
            return True
        if kind == "member_access_expression":
            # Only `this.f`, `f` a field or an auto-property of this type.
            expression = node.child_by_field_name("expression")
            name = node.child_by_field_name("name")
            return (
                expression is not None and name is not None and name.type == "identifier"
                and expression.type in ("this", "this_expression") and self._member_is_data(node, _text(name))
            )
        if kind == "prefix_unary_expression":
            operator = node.children[0].type if node.children else ""
            operand = node.named_children[-1] if node.named_children else None
            return operator == "!" and operand is not None and self.pure(operand) and self.boolean(operand)
        if kind == "binary_expression":
            operator = node.child_by_field_name("operator")
            left = node.child_by_field_name("left")
            right = node.child_by_field_name("right")
            if operator is None or left is None or right is None or not (self.pure(left) and self.pure(right)):
                return False
            op = _text(operator)
            if op in ("&&", "||"):
                return self.boolean(left) and self.boolean(right)
            if op in ("==", "!=", "<", ">", "<=", ">="):
                # A predefined type's operator, never a user one.
                return self.predefined(left) and self.predefined(right)
            return False
        if kind == "is_pattern_expression":
            expression = node.child_by_field_name("expression")
            pattern = node.child_by_field_name("pattern")
            if expression is None or pattern is None or not self.pure(expression):
                return False
            split = _misparsed_conjunction(pattern)
            if split is not None:
                # `x is null && y` reads as `x is (null && y)` here; C# binds
                # `is` first: `(x is null) && y`.
                literal, rest = split
                return literal.type in _LITERALS and self.pure(rest) and self.boolean(rest)
            return self._pattern(pattern, expression)
        return False

    def boolean(self, node: Node) -> bool:
        """Whether ``node`` is a ``bool`` (``!``, ``&&`` and ``||`` then take
        no user operator)."""
        kind = node.type
        if kind == "parenthesized_expression":
            inner = [c for c in node.named_children if c.type != "comment"]
            return len(inner) == 1 and self.boolean(inner[0])
        if kind in ("boolean_literal", "is_pattern_expression"):
            return True
        if kind == "prefix_unary_expression":
            return True  # judged `!` of a bool by `pure`
        if kind == "binary_expression":
            return True  # judged by `pure`: comparisons of predefined types, or && / || of bools
        return self._typed(node) == "bool"

    def predefined(self, node: Node) -> bool:
        if node.type in _LITERALS:
            return True
        if node.type == "parenthesized_expression":
            inner = [c for c in node.named_children if c.type != "comment"]
            return len(inner) == 1 and self.predefined(inner[0])
        return (self._typed(node) or "").rstrip("?") in _PREDEFINED

    def _typed(self, node: Node) -> str | None:
        from flag_cleanup import wrapper_csharp as wc

        typed = wc._static_type(node, self.readers, self.path)
        if typed is None or typed.task:
            return None
        return _text(typed.node).replace(" ", "")

    def _name(self, node: Node) -> bool:
        """A local or parameter (reading one cannot run code), or a field or
        auto-property of the enclosing type."""
        from flag_cleanup import wrapper_csharp as wc

        name = _text(node)
        bound = wc._binding(node, name, self.readers, self.path, locals_only=True)
        if bound is not None and bound != wc._STOP:
            # The binding is a local, a parameter or a primary-constructor
            # parameter, unless the type's own member of the name is nearer.
            return True
        return self._member_is_data(node, name)

    def _member_is_data(self, at: Node, name: str) -> bool:
        owner = at.parent
        while owner is not None and owner.type not in _CLASSES:
            owner = owner.parent
        return owner is not None and "partial" not in ctor_param_csharp._modifiers(owner) and _declares_data(owner, name)

    def _pattern(self, pattern: Node, subject: Node) -> bool:
        """``null``, ``not null`` or a literal; or a property pattern whose
        every property is an auto-property (or field) of the subject's
        checkout type, matched against a literal: a getter that is a field
        read runs no code, and a property pattern checks for null first."""
        kind = pattern.type
        if kind == "constant_pattern":
            inner = [c for c in pattern.named_children if c.type != "comment"]
            return len(inner) == 1 and inner[0].type in _LITERALS
        if kind == "negated_pattern":
            inner = [c for c in pattern.named_children if c.type != "comment"]
            return len(inner) == 1 and self._pattern(inner[0], subject)
        if kind != "recursive_pattern":
            return False
        if any(c.type in ("single_variable_designation", "parenthesized_variable_designation", "positional_pattern_clause")
               or (c.is_named and c.type not in ("property_pattern_clause", "comment")) for c in pattern.children):
            return False
        declaration = self._checkout_class(subject)
        clause = next((c for c in pattern.named_children if c.type == "property_pattern_clause"), None)
        if declaration is None or clause is None:
            return False
        for sub in clause.named_children:
            if sub.type == "comment":
                continue
            if sub.type != "subpattern":
                return False
            parts = [c for c in sub.named_children if c.type != "comment"]
            if len(parts) != 2:
                return False
            if parts[0].type == "identifier":
                label = [parts[0]]
            elif parts[0].type in ("expression_colon", "name_colon"):
                label = [c for c in parts[0].named_children if c.type == "identifier"]
            else:
                return False
            if len(label) != 1 or not self._data_member(declaration, _text(label[0])):
                return False
            value = parts[1]
            if value.type != "constant_pattern" or not self._pattern(value, subject):
                return False
        return True

    def _checkout_class(self, subject: Node) -> Node | None:
        from flag_cleanup import wrapper_csharp as wc

        typed = wc._static_type(subject, self.readers, self.path)
        if typed is None or typed.task:
            return None
        found = wc._checkout_type(typed, self.readers)
        if found is None or found[0].type not in ("class_declaration", "record_declaration", "struct_declaration"):
            return None
        return found[0]

    def _data_member(self, declaration: Node, name: str) -> bool:
        """A field or non-virtual auto-property ``declaration`` itself
        declares (the pattern binds to it statically, whatever a base or a
        derived type declares)."""
        return "partial" not in ctor_param_csharp._modifiers(declaration) and _declares_data(declaration, name)


def _misparsed_conjunction(pattern: Node) -> tuple[Node, Node] | None:
    """For a constant pattern the grammar read as ``null && rest`` (or
    ``||``), the literal and ``rest``; ``None`` otherwise."""
    if pattern.type != "constant_pattern":
        return None
    inner = [c for c in pattern.named_children if c.type != "comment"]
    if len(inner) != 1 or inner[0].type != "binary_expression":
        return None
    operator = inner[0].child_by_field_name("operator")
    left = inner[0].child_by_field_name("left")
    right = inner[0].child_by_field_name("right")
    if operator is None or _text(operator) not in ("&&", "||") or left is None or right is None:
        return None
    nested = left
    while nested.type == "binary_expression":
        nested = nested.child_by_field_name("left")
    if nested.id != left.id:
        return None  # `x is a && b && c`: not one literal then the rest
    return left, right


def _declares_data(declaration: Node, name: str) -> bool:
    body = declaration.child_by_field_name("body")
    for member in body.named_children if body is not None else ():
        if member.type == "field_declaration":
            declared = next((c for c in member.named_children if c.type == "variable_declaration"), None)
            if declared is not None and any(_name(d) == name for d in declared.named_children if d.type == "variable_declarator"):
                return True
        elif member.type == "property_declaration" and _name(member) == name:
            return _auto_property(member)
    return False


def _auto_property(member: Node) -> bool:
    """A property with ``get``/``set``/``init`` accessors and no bodies, not
    virtual, abstract, override or extern: reading it reads a field."""
    if ctor_param_csharp._modifiers(member) & {"virtual", "abstract", "override", "extern", "new", "static"}:
        return False
    accessors = next((c for c in member.children if c.type == "accessor_list"), None)
    if accessors is None:
        return False
    for accessor in accessors.named_children:
        if accessor.type == "comment":
            continue
        if accessor.type != "accessor_declaration":
            return False
        if any(c.type in ("block", "arrow_expression_clause") for c in accessor.children):
            return False
    return True


def _names_read(node: Node) -> list[Node]:
    """The leftmost name of every value ``node`` reads."""
    found: list[Node] = []
    for child in _walk(node):
        if child.type != "identifier":
            continue
        parent = child.parent
        if parent is not None and parent.type == "member_access_expression" and parent.child_by_field_name("name") == child:
            continue
        if parent is not None and parent.type in ("subpattern", "expression_colon", "name_colon"):
            continue  # a property pattern's property name
        found.append(child)
    return found


def _still_read(name: Node, call: Node) -> bool:
    """Whether dropping ``call`` leaves ``name``'s binding read: a parameter
    of the calling method needs nothing (an unread one is no diagnostic);
    anything else must be spelled again in its type outside ``call``."""
    spelled = _text(name).removeprefix("@")
    function = name.parent
    while function is not None and function.type not in (
        "method_declaration", "constructor_declaration", "local_function_statement", "lambda_expression",
        "accessor_declaration", "property_declaration",
    ):
        function = function.parent
    if function is not None and function.type in ("method_declaration", "constructor_declaration", "local_function_statement"):
        listed = function.child_by_field_name("parameters")
        if listed is not None and any(_name(p) == spelled for p in listed.named_children if p.type == "parameter"):
            return True
    owner = name.parent
    while owner is not None and owner.type not in _CLASSES:
        owner = owner.parent
    scope = owner if owner is not None else name
    while scope.parent is not None and owner is None:
        scope = scope.parent
    return any(
        n.type == "identifier" and _text(n).removeprefix("@") == spelled
        and not (call.start_byte <= n.start_byte < call.end_byte)
        and not (n.parent is not None and n.parent.type in ("parameter", "variable_declarator") and n.parent.child_by_field_name("name") == n)
        for n in _walk(scope)
    )


#: Markdown only: a text file may be a list of type names something reads.
_PROSE = (".md", ".mdx")
_SNAPSHOT = re.compile(r"\.(?:verified|approved|received)\.|\.snap$")


def _emptied_type(
    owner: Node, method: Node, owner_name: str, path: str, data: bytes, repo_dir: str,
    gone: dict[str, list[tuple[int, int]]],
):
    """``(span, whole_file, crefs)`` when deleting ``method`` empties
    ``owner`` and nothing but its declaration, a ``<see cref>`` or prose
    names it; ``None`` otherwise."""
    from flag_cleanup.csharp_residue import _text_files

    body = owner.child_by_field_name("body")
    members = [c for c in (body.named_children if body is not None else ()) if c.type != "comment"]
    if members != [method] or any(c.type in ("attribute_list", "base_list", "type_parameter_list") for c in owner.children):
        return None
    if "partial" in ctor_param_csharp._modifiers(owner) or any(c.type == "parameter_list" for c in owner.children):
        return None
    word = re.compile(rb"(?<![\w@])" + re.escape(owner_name.encode()) + rb"(?!\w)")
    see = re.compile(rb"""<(?:see|seealso)\s+cref\s*=\s*(["'])((?:[\w.]+\.)?""" + re.escape(owner_name.encode()) + rb""")\1\s*/>""")
    crefs: dict[str, list[tuple[bytes, bytes | None]]] = {}
    #: path -> (its bytes, where each planned cref starts).
    located: dict[str, tuple[bytes, list[int]]] = {}
    resolved = str(Path(path).resolve())
    for file in _text_files(repo_dir):
        name = str(file)
        try:
            text = file.read_bytes()
        except OSError:
            return None
        if not word.search(text):
            continue
        if name.lower().endswith(_PROSE) and not _SNAPSHOT.search(name):
            continue
        if not name.endswith(".cs"):
            return None
        root = forwarder_csharp._parse(text.decode("utf-8", "replace").removeprefix("\ufeff"))
        if root.has_error:
            return None
        offset = 3 if text.startswith(b"\xef\xbb\xbf") else 0
        cut = gone.get(str(file.resolve()), [])
        for node in _walk(root):
            if any(start <= node.start_byte + offset and node.end_byte + offset <= end for start, end in cut):
                continue  # inside a call that becomes the literal, or a test that goes
            if node.type == "comment":
                comment = node.text
                for match in see.finditer(comment):
                    tag = match.group(0)
                    # Deleted with its sentence: a reference to a type the
                    # run removes says nothing true any more.
                    crefs.setdefault(str(file.resolve()), []).append((tag, None))
                    at = node.start_byte + offset + match.start()
                    located.setdefault(str(file.resolve()), (text, []))[1].append(at)
                rest = see.sub(b"", comment)
                if word.search(rest) and b"cref" in rest:
                    return None  # another cref form names it
                continue
            if node.type == "identifier" and _text(node).removeprefix("@") == owner_name:
                if str(file.resolve()) == resolved and node.start_byte + offset == owner.child_by_field_name("name").start_byte:
                    continue
                if (
                    str(file.resolve()) == resolved
                    and node.start_byte + offset >= method.start_byte
                    and node.end_byte + offset <= method.end_byte
                ):
                    continue  # inside the method, which goes
                return None
            if node.type in ("string_literal", "verbatim_string_literal", "raw_string_literal", "interpolated_string_expression") and word.search(node.text):
                return None
    from flag_cleanup import cs_doc_crefs

    for where, (text, starts) in located.items():
        tags = list(dict.fromkeys(tag for tag, _ in crefs[where]))
        if any(cs_doc_crefs.refusal(text, at, tags, where, repo_dir) is not None for at in starts):
            return None  # the class stays, empty, and the reference with it
    span = ctor_param_csharp.declaration_span(owner, data)
    rest = data[: span[0]] + data[span[1] :]
    left = forwarder_csharp._parse(rest.decode("utf-8", "replace").removeprefix("\ufeff"))
    # Nothing but usings and a namespace: no declaration, statement,
    # attribute or comment of anyone's is left in it.
    kept = {"compilation_unit", "using_directive", "file_scoped_namespace_declaration", "namespace_declaration",
            "declaration_list", "qualified_name", "identifier", "name_equals", "alias_qualified_name"}
    whole_file = not left.has_error and all(n.type in kept or not n.is_named for n in _walk(left))
    return span, whole_file, crefs


def plan(path: str, owner_name: str, method_name: str, literal: str, repo_dir: str) -> Plan | str:
    """Every call of ``owner_name.method_name`` and what goes with it, or why not."""
    from flag_cleanup import cross_file_csharp as xcs
    from flag_cleanup import wrapper_csharp as wc

    resolved = str(Path(path).resolve())
    readers = wc._Readers(repo_dir)
    reader = readers.get(resolved)
    if reader is None:
        return "its file cannot be read"
    root = reader.root
    data = Path(resolved).read_bytes()
    if root.has_error or not forwarder_csharp._aligned(data, root):
        return "its file does not parse, or changed while it was read"
    owners = [n for n in _walk(root) if n.type in _CLASSES and _name(n) == owner_name]
    if len(owners) != 1:
        return f"{len(owners)} types named {owner_name} in its file"
    owner = owners[0]
    body = owner.child_by_field_name("body")
    members = [m for m in (body.named_children if body is not None else ()) if _name(m) == method_name]
    if len(members) != 1 or members[0].type not in ("method_declaration", "property_declaration"):
        return f"another member of {owner_name} is named {method_name}"
    method = members[0]
    is_property = method.type == "property_declaration"
    if literal_body(method) != literal:
        return f"its body is no longer {literal}"
    modifiers = ctor_param_csharp._modifiers(method)
    if modifiers & forwarder_csharp._OPAQUE:
        return f"{method_name} is virtual, abstract, override, new, extern, partial, async or unsafe"
    if any(c.type in ("attribute_list", "type_parameter_list") for c in method.children):
        return f"{method_name} has an attribute or type parameters"
    if not is_property and not forwarder_csharp._plain_parameters(method):
        return "a parameter has a modifier, an attribute or a default value"
    if "public" in modifiers and wc.published(resolved, repo_dir):
        return "a public method of a project that may be packed: code outside the repository may call it"
    if modifiers & {"public", "internal", "protected"} and "public" not in modifiers and forwarder_csharp._grants_outside(resolved, repo_dir):
        return "its project lets an assembly outside the repository see its internals"
    if xcs.csharp_index(repo_dir).spelled_where_unparsed(method_name):
        return f"a file that does not parse may spell {method_name}"
    if method_param_csharp._string_spells(repo_dir, method_name):
        return f"a string spells {method_name} (reflection may call it)"
    if forwarder_csharp._cref_names(repo_dir, owner_name, method_name):
        return f"a doc comment's cref names {method_name}"
    calls: dict[str, list[Node]]
    instance = False
    if "static" in modifiers and method_param_csharp._static_top_level(owner):
        if not cs_shared_pins._bound_to_owner(repo_dir, owner_name, {}):
            return f"{owner_name} may be reached by another name (alias, using static, string or Razor)"
        if method_param_csharp._typeof_spelled(repo_dir, owner_name):
            return f"typeof({owner_name}) is taken (reflection may call {method_name})"
        found = cs_shared_pins._calls(
            repo_dir, owner_name, method_name, resolved, (owner.start_byte, owner.end_byte), {}, static=True
        )
        if found is None:
            return f"a mention of {method_name} is not a call (a method group, nameof, or the like)"
        calls = found
    elif "private" in modifiers and not is_property and "partial" not in ctor_param_csharp._modifiers(owner):
        found_private = method_param_csharp._private_calls(root, owner, method_name)
        if found_private is None:
            return f"a mention of {method_name} is not a plain call in {owner_name}"
        calls = {resolved: found_private}
    elif "static" not in modifiers:
        found_instance = _instance_accesses(repo_dir, resolved, owner, method, is_property)
        if isinstance(found_instance, str):
            return found_instance
        calls = found_instance
        instance = True
    else:
        return f"{method_name} is a static member of a class that is not static"
    planned = Plan(resolved, owner_name, method_name, literal, ctor_param_csharp.declaration_span(method, data))
    for call_path, nodes in sorted(calls.items()):
        call_reader = readers.get(call_path)
        if call_reader is None:
            return f"{call_path}: cannot be read"
        call_data = Path(call_path).read_bytes()
        if not forwarder_csharp._aligned(call_data, call_reader.root):
            return f"{call_path}: its text changed while it was read"
        if call_reader.root.has_error or forwarder_csharp._spells_dynamic(call_reader.root):
            return f"{call_path}: does not parse, or uses dynamic (a call bound at run time)"
        purity = _Purity(readers, call_path)
        for found_call in nodes:
            call = forwarder_csharp._same(call_reader.root, found_call)
            where = f"{call_path}:{found_call.start_point[0] + 1}"
            if call is None:
                return f"{where}: a call this cannot find again"
            if call_path == resolved and method.start_byte <= call.start_byte < method.end_byte:
                return f"{where}: {method_name} calls itself"
            test = constant_args_csharp._test_method(call, call_data)
            if test is not None:
                # A test calling it tests a method that goes.
                start, end = constant_args_csharp._test_span(test, call_data)
                tests = planned.tests.setdefault(call_path, [])
                if all(t[:2] != (start, end) for t in tests):
                    tests.append((start, end, _name(test) or ""))
                continue
            if constant_args_csharp._lambda_outside_moq(call, readers, call_path):
                return f"{where}: a call inside a lambda (a scheduler or provider may record it)"
            receiver = _receiver_of(call) if instance else None
            if receiver is not None and receiver.type not in ("this", "this_expression"):
                if not purity(receiver):
                    return f"{where}: a receiver that may do work or throw ({forwarder_csharp._flat(_text(receiver))[:60]})"
                for read in _names_read(receiver):
                    if not _still_read(read, call):
                        return f"{where}: {_text(read)} would be read nowhere else"
            arguments = call.child_by_field_name("arguments")
            for item in [c for c in (arguments.named_children if arguments is not None else ()) if c.type != "comment"]:
                value = ctor_param_csharp._expression(item) if item.type == "argument" else None
                if value is None or not purity(value):
                    return f"{where}: an argument that may do work or throw ({forwarder_csharp._flat(_text(item))[:60]})"
                for read in _names_read(value):
                    if not _still_read(read, call):
                        return f"{where}: {_text(read)} would be read nowhere else"
            regroup = _misparsed_is(call)
            if isinstance(regroup, str):
                return f"{where}: {regroup}"
            if regroup is not None:
                planned.parens.setdefault(call_path, set()).add(regroup)
            planned.calls.append((call_path, call.start_byte, call.end_byte))
    if not planned.calls and not planned.tests:
        return "nothing in the repository calls it"
    gone: dict[str, list[tuple[int, int]]] = {}
    for call_path, start, end in planned.calls:
        gone.setdefault(call_path, []).append((start, end))
    for call_path, tests in planned.tests.items():
        gone.setdefault(call_path, []).extend((start, end) for start, end, _ in tests)
    emptied = _emptied_type(owner, method, owner_name, resolved, data, repo_dir, gone)
    if emptied is not None:
        planned.member, planned.whole_file, planned.crefs = emptied
        planned.whole_type = True
    return planned


def _misparsed_is(access: Node) -> tuple[int, int] | str | None:
    """Where to put ``(`` and ``)`` when ``access`` sits on the right of a
    ``&&``/``||`` the grammar read into an ``is`` pattern: it parses
    ``x is not null && y`` as ``x is not (null && y)``, where C# binds
    ``is`` first. Without the parentheses the cascade would fold the inner
    ``null && false`` and write ``x is not false``. ``None`` when ``access``
    is in no such pattern; a reason when the pattern is not one this
    regroups (its leftmost operand is not a literal)."""
    current = access.parent
    while current is not None and current.type not in ("constant_pattern",):
        if current.type in ("block", "method_declaration", "lambda_expression", "arrow_expression_clause"):
            return None
        current = current.parent
    if current is None:
        return None
    inner = [c for c in current.named_children if c.type != "comment"]
    if len(inner) != 1 or inner[0].type != "binary_expression":
        return None
    leftmost = inner[0]
    while leftmost.type == "binary_expression":
        operator = leftmost.child_by_field_name("operator")
        if operator is None or _text(operator) not in ("&&", "||"):
            return "inside an `is` pattern this cannot regroup"
        leftmost = leftmost.child_by_field_name("left")
        if leftmost is None:
            return "inside an `is` pattern this cannot regroup"
    if leftmost.type not in _LITERALS or access.start_byte < leftmost.end_byte:
        return "inside an `is` pattern this cannot regroup"
    expression = current.parent
    while expression is not None and expression.type != "is_pattern_expression":
        expression = expression.parent
    if expression is None:
        return "inside an `is` pattern this cannot regroup"
    return expression.start_byte, leftmost.end_byte


#: Where an identifier declares a name in a scope: (parent type, the
#: identifier's field, or ``None`` for any position).
_BINDERS = {
    "variable_declarator": "name",
    "parameter": "name",
    "declaration_expression": "name",
    "foreach_statement": "left",
    "catch_declaration": "name",
    "from_clause": "name",
    "local_function_statement": "name",
    "declaration_pattern": None,
    "join_clause": None,
    "let_clause": None,
    "query_continuation": None,
    "tuple_pattern": None,
    "parenthesized_variable_designation": None,
    "single_variable_designation": None,
    "type_parameter": None,
}


def _binds(identifier: Node) -> bool:
    """Whether ``identifier`` declares a local, a parameter, a range or
    pattern variable (an ``is T x``, an ``out var x``, a deconstruction), a
    local function or a type parameter, which would shadow a member of its
    name where it is in scope."""
    parent = identifier.parent
    if parent is None:
        return False
    fields = [parent.field_name_for_child(i) for i, c in enumerate(parent.children) if c.id == identifier.id]
    field_name = fields[0] if fields else None
    if parent.type == "lambda_expression":
        return field_name != "body"
    if parent.type not in _BINDERS:
        return False
    wanted = _BINDERS[parent.type]
    if parent.type == "declaration_pattern":
        return field_name != "type"
    return wanted is None or field_name == wanted


#: Registrations that construct the type for the container: the value then
#: reaches only constructor parameters typed as it, which are judged.
_REGISTRATIONS = frozenset(
    {"AddScoped", "AddSingleton", "AddTransient", "TryAddScoped", "TryAddSingleton", "TryAddTransient"}
)
_LOOKUPS = frozenset({"GetRequiredService", "GetService"})


def _owner_values(checkout, owner: Node, path: str) -> str | None:
    """Why a value of the class ``owner`` may reach code outside the
    repository (a serializer, a logger, a response, a cache) that would see
    a public property go, or ``None``. Every spelling of the class's name is
    judged, since every value of it is made, declared or returned under its
    name: a construction, a parameter, a non-public field, a local, a method
    returning it (a static method of a static class or a private method,
    every call of which is judged), a container registration or lookup, or
    the qualifier of a static member. Each value may only be read through a
    member, passed where a repository method or constructor takes the
    class, assigned to a field or local of the class, or returned from a
    method returning it. The class may not hand out ``this``."""
    from flag_cleanup import constant_args_csharp as cac

    if owner is None:
        return "its class cannot be found again"
    owner_name = _name(owner) or ""
    if "partial" in ctor_param_csharp._modifiers(owner):
        return f"{owner_name} is partial"
    uses = cac._RecordUses(checkout, owner, (), False)
    uses.home = str(Path(path).resolve())
    for spelled_path, node in checkout.spelling(owner_name):
        where = f"{checkout.rel(spelled_path)}:{node.start_point[0] + 1}"
        current = node
        while current.parent is not None and current.parent.type in ("qualified_name", "alias_qualified_name"):
            if current.parent.child_by_field_name("name") != current:
                return f"{where}: {owner_name} qualifies a name"
            current = current.parent
        parent = current.parent
        kind = parent.type if parent is not None else ""
        if kind in ("class_declaration", "constructor_declaration") and parent.child_by_field_name("name") == current:
            if kind == "class_declaration" and parent.start_byte != owner.start_byte:
                return f"{where}: another type of the same name"
            continue
        if kind == "member_access_expression" and parent.child_by_field_name("expression") == current:
            continue  # a static member read through the type
        if kind == "object_creation_expression" and parent.child_by_field_name("type") == current:
            reason = _value_use(parent, spelled_path, checkout, owner, uses)
        elif kind == "parameter" and parent.child_by_field_name("type") == current:
            function = parent.parent.parent if parent.parent is not None else None
            if function is None or function.type not in ("method_declaration", "constructor_declaration") or cac._attributed(parent):
                return f"{where}: a parameter of a lambda, or an attributed one, takes it"
            body = function.child_by_field_name("body") or next(
                (c for c in function.children if c.type == "arrow_expression_clause"), None
            )
            reason = _name_uses(body, _name(parent) or "", parent.child_by_field_name("name"), spelled_path, checkout, owner, uses)
        elif kind == "variable_declaration" and parent.child_by_field_name("type") == current:
            holder = parent.parent
            if holder is not None and holder.type == "field_declaration":
                if ctor_param_csharp._modifiers(holder) & {"public", "protected", "internal"} or cac._attributed(holder):
                    return f"{where}: a field others may read (or a serializer write) holds it"
                scope = holder.parent
            elif holder is not None and holder.type == "local_declaration_statement":
                scope = holder.parent
            else:
                return f"{where}: {owner_name} is used as {holder.type if holder is not None else '?'}"
            field = holder.type == "field_declaration"
            if field and "partial" in ctor_param_csharp._modifiers(holder.parent.parent if holder.parent is not None and holder.parent.parent is not None else holder):
                return f"{where}: a field of a partial type holds it"
            reason = None
            for declarator in parent.named_children:
                declared = declarator.child_by_field_name("name") if declarator.type == "variable_declarator" else None
                if declared is not None:
                    reason = reason or _name_uses(scope, _text(declared), declared, spelled_path, checkout, owner, uses, field=field)
        elif kind == "method_declaration" and parent.child_by_field_name("returns") == current:
            reason = _returned_values(parent, spelled_path, checkout, owner, uses)
        elif kind == "type_argument_list":
            generic = parent.parent
            callee = _text(generic.named_children[0]) if generic is not None and generic.named_children else ""
            holder = generic.parent if generic is not None else None
            call = holder.parent if holder is not None and holder.type == "member_access_expression" else holder
            container = callee in _REGISTRATIONS | _LOOKUPS and not any(
                found.parent is not None and found.parent.type == "method_declaration"
                for _, found in checkout.spelling(callee)
            )  # the container's own, not a repository method of the name
            if container and callee in _REGISTRATIONS and call is not None and call.type == "invocation_expression":
                arguments = call.child_by_field_name("arguments")
                if arguments is not None and cac.cpc._items(arguments):
                    return f"{where}: a registration with a factory or an instance"
                continue
            if container and call is not None and call.type == "invocation_expression":
                reason = _value_use(call, spelled_path, checkout, owner, uses)
            else:
                return f"{where}: a type argument (a serializer or a framework may take it)"
        else:
            return f"{where}: {owner_name} is used as {kind}"
        if reason is not None:
            return f"{where}: a value of {owner_name} {reason}"
    for node in _walk(owner):
        if node.type in ("this", "this_expression") and not (
            node.parent is not None and node.parent.type == "member_access_expression"
            and node.parent.child_by_field_name("expression") == node
        ):
            return f"{checkout.rel(path)}:{node.start_point[0] + 1}: {owner_name} hands out this"
    return None


def _value_use(node: Node, path: str, checkout, owner: Node, uses, depth: int = 0) -> str | None:
    """Why the value at ``node`` may leave the repository's code."""
    from flag_cleanup import constant_args_csharp as cac

    current = node
    while current.parent is not None and (
        current.parent.type == "parenthesized_expression"
        or (current.parent.type == "postfix_unary_expression" and _text(current.parent).rstrip().endswith("!"))
        or current.parent.type == "await_expression"
    ):
        current = current.parent
    parent = current.parent
    if parent is None:
        return "in an unexpected position"
    if parent.type == "member_access_expression" and parent.child_by_field_name("expression") == current:
        read = _text(parent.child_by_field_name("name") or parent)
        if read in _OBJECT_MEMBERS or read not in _declared_names(owner):
            # object's own members, or an extension method, take it whole.
            return f"reads .{read}, which {_name(owner)} does not declare itself"
        return None
    if parent.type in ("conditional_access_expression", "member_binding_expression"):
        return "is read with ?. (judged as a whole value)"
    if parent.type == "argument" and not any(c.type in ("ref", "out", "in") for c in parent.children):
        return uses.argument(parent, path)
    if parent.type == "assignment_expression" and parent.child_by_field_name("right") == current:
        target = parent.child_by_field_name("left")
        typed = cac._typed_declaration(checkout, target, path) if target is not None else None
        if typed is not None and typed[1].start_byte == owner.start_byte and typed[0] == uses.home:
            return None
        return "is assigned to something not typed as it"
    if parent.type in ("return_statement", "arrow_expression_clause"):
        function = parent
        while function is not None and function.type not in ("method_declaration", "local_function_statement", "lambda_expression", "property_declaration"):
            function = function.parent
        returns = function.child_by_field_name("returns") if function is not None and function.type == "method_declaration" else None
        if returns is not None and _text(returns).split(".")[-1] == (_name(owner) or ""):
            return None  # that method's own spelling judges its calls
        return "is returned where it is not the declared type"
    if parent.type == "variable_declarator" and depth == 0:
        statement = parent.parent.parent if parent.parent is not None else None
        name = _name(parent)
        if statement is None or statement.type != "local_declaration_statement" or name is None:
            return "is stored outside a local"
        return _name_uses(statement.parent, name, parent.child_by_field_name("name"), path, checkout, owner, uses, depth + 1)
    return f"is used as {parent.type}"


_OBJECT_MEMBERS = frozenset({"ToString", "Equals", "GetHashCode", "GetType", "MemberwiseClone"})


def _declared_names(owner: Node) -> set[str]:
    body = owner.child_by_field_name("body")
    names: set[str] = set()
    for member in body.named_children if body is not None else ():
        if member.type in ("field_declaration", "event_field_declaration"):
            names.update(_name(d) or "" for d in _walk(member) if d.type == "variable_declarator")
        elif _name(member):
            names.add(_name(member) or "")
    return names


def _name_uses(
    scope: Node | None, name: str, declared: Node | None, path: str, checkout, owner: Node, uses,
    depth: int = 0, field: bool = False,
) -> str | None:
    """Judge every use of the local, parameter or field ``name`` in
    ``scope``. A field's ``x.name`` is judged too (``this.name``, or another
    value of its type: over-strict when another type shares the name)."""
    for node in _walk(scope) if scope is not None else ():
        if node.type != "identifier" or _text(node).removeprefix("@") != name or (declared is not None and node.id == declared.id):
            continue
        parent = node.parent
        if parent is not None and parent.type == "member_access_expression" and parent.child_by_field_name("name") == node:
            if not field:
                continue
            node, parent = parent, parent.parent
            if parent is not None and parent.type == "assignment_expression" and parent.child_by_field_name("left") == node:
                continue
            reason = _value_use(node, path, checkout, owner, uses, depth)
            if reason is not None:
                return reason
            continue
        if parent is not None and parent.type == "argument" and parent.child_by_field_name("name") == node:
            continue
        if parent is not None and parent.type == "assignment_expression" and parent.child_by_field_name("left") == node:
            continue  # a write: its right side is judged where it is made
        reason = _value_use(node, path, checkout, owner, uses, depth)
        if reason is not None:
            return reason
    return None


def _returned_values(method: Node, path: str, checkout, owner: Node, uses) -> str | None:
    """Every call of a method returning the class, each value judged: a
    static method of a top-level static class, or a private method."""
    from flag_cleanup import cs_shared_pins as csp
    from flag_cleanup import method_param_csharp as mpc

    declaring = method.parent.parent if method.parent is not None else None
    name = _name(method) or ""
    if declaring is None:
        return "is returned by a method this cannot follow"
    modifiers = ctor_param_csharp._modifiers(method)
    reader_root = method
    while reader_root.parent is not None:
        reader_root = reader_root.parent
    if "static" in modifiers and mpc._static_top_level(declaring):
        calls = csp._calls(
            checkout.repo_dir, _name(declaring) or "", name, str(Path(path).resolve()),
            (declaring.start_byte, declaring.end_byte), {}, static=True,
        )
    elif "private" in modifiers:
        found = mpc._private_calls(reader_root, declaring, name)
        calls = {str(Path(path).resolve()): found} if found is not None else None
    else:
        return f"is returned by {name}, which code outside this repository may call"
    if calls is None:
        return f"is returned by {name}, whose every call cannot be found"
    for call_path, nodes in calls.items():
        parsed = checkout.file(call_path)
        for found_call in nodes:
            call = forwarder_csharp._same(parsed.root, found_call)
            if call is None:
                return f"is returned by {name}, a call of which cannot be found again"
            reason = _value_use(call, call_path, checkout, owner, uses)
            if reason is not None:
                return reason
    return None


def _receiver_of(access: Node) -> Node | None:
    """The receiver of an instance access ``recv.M``/``recv.M(…)``; ``None``
    for a bare one, or a static call."""
    function = access.child_by_field_name("function") if access.type == "invocation_expression" else access
    if function is None or function.type != "member_access_expression":
        return None
    return function.child_by_field_name("expression")


def _instance_accesses(
    repo_dir: str, path: str, owner: Node, member: Node, is_property: bool
) -> dict[str, list[Node]] | str:
    """Every access of the instance member ``member`` of ``owner`` (a
    property read, or a method call), by path, or why they cannot all be
    told: a receiver whose type is the owner, ``this``, or a bare use inside
    the owner. A use through a receiver of another type is another member;
    one of an unknown type, a method group, ``nameof`` or an assignment
    refuses."""
    from flag_cleanup import constant_args_csharp as cac
    from flag_cleanup import cross_file_csharp as xcs
    from flag_cleanup import method_param_csharp as mpc
    from flag_cleanup import wrapper_csharp as wc

    owner_name = _name(owner) or ""
    name = _name(member) or ""
    if owner.type not in _CLASSES or "partial" in ctor_param_csharp._modifiers(owner):
        return f"{owner_name} is partial"
    if any(c.type == "type_parameter_list" for c in owner.children):
        return f"{owner_name} is generic"
    index = xcs.csharp_index(repo_dir)
    if len(index.by_last.get(owner_name, ())) != 1:
        return f"more than one type is named {owner_name}"
    reader = wc._Readers(repo_dir).get(path)
    if wc._base_nodes(owner):
        # A base class may declare or see the member; an interface, or one
        # it extends, may require it (CS0535 once it goes).
        return f"{owner_name} has a base ({_text(wc._base_nodes(owner)[0])}) that may declare or require {name}"
    derived = [i for infos in index.by_last.values() for i in infos if owner_name in i.supertypes]
    if derived:
        return f"{derived[0].chain} derives from {owner_name}"
    if mpc._typeof_spelled(repo_dir, owner_name):
        return f"typeof({owner_name}) is taken (reflection may read {name})"
    checkout = cac._Checkout(repo_dir)
    if is_property and "private" not in ctor_param_csharp._modifiers(member):
        # A serializer, a logger, a cache or a response writes a property
        # out whatever reads it: the owner's values must stay in the
        # repository's own code, and nothing outside C# may spell the name.
        try:
            cac._string_free(checkout, name, any_case=True)
        except cac.Refused as refusal:
            return str(refusal)
        try:
            reason = _owner_values(checkout, forwarder_csharp._same(checkout.file(path).root, owner), path)
        except cac.Refused as refusal:
            reason = str(refusal)
        if reason is not None:
            return reason
    found_accesses: dict[str, list[Node]] = {}
    try:
        for spelled_path, node in checkout.spelling(name):
            where = f"{checkout.rel(spelled_path)}:{node.start_point[0] + 1}"
            parent = node.parent
            if parent is None:
                return f"{where}: {name} in an unexpected position"
            ancestor = parent
            while ancestor is not None and ancestor.type not in cac._TYPE_DECLS:
                if ancestor.type == "invocation_expression" and _text(ancestor.child_by_field_name("function") or ancestor) == "nameof":
                    return f"{where}: nameof names {name}"
                ancestor = ancestor.parent
            if parent.type in ("method_declaration", "property_declaration") and parent.child_by_field_name("name") == node:
                continue  # its own declaration, or another type's member of the name
            if parent.type == "member_access_expression" and parent.child_by_field_name("name") == node:
                receiver = parent.child_by_field_name("expression")
                access = parent
                if receiver is not None and (receiver.type in ("this", "this_expression") or _text(receiver) == "this"):
                    enclosing = cac._enclosing(parent, cac._TYPE_DECLS)
                    if enclosing is None or enclosing.start_byte != owner.start_byte or str(Path(spelled_path).resolve()) != path:
                        return f"{where}: this.{name} in another type"
                else:
                    typed = cac._typed_declaration(checkout, receiver, spelled_path) if receiver is not None else None
                    if typed is None:
                        if receiver is not None and cac._library_typed(checkout, receiver, spelled_path):
                            continue
                        return f"{where}: a receiver of {name} whose type this cannot tell"
                    declaring, declaration = typed
                    if declaring != path or declaration.start_byte != owner.start_byte:
                        continue  # another type's member of the name
            elif parent.type == "invocation_expression" and parent.child_by_field_name("function") == node and not is_property:
                access = node
                enclosing = cac._enclosing(parent, cac._TYPE_DECLS)
                if enclosing is None or enclosing.start_byte != owner.start_byte or str(Path(spelled_path).resolve()) != path:
                    return f"{where}: a bare call of {name} outside {owner_name}"
            elif is_property and parent.type not in ("name_colon", "argument", "assignment_expression", "initializer_expression"):
                access = node
                enclosing = cac._enclosing(node, cac._TYPE_DECLS)
                if enclosing is None or enclosing.start_byte != owner.start_byte or str(Path(spelled_path).resolve()) != path:
                    return f"{where}: {name} used bare outside {owner_name}"
                if any(
                    n.type == "implicit_parameter" or _binds(n)
                    for n in _walk(owner)
                    if n.type in ("identifier", "implicit_parameter") and _text(n).removeprefix("@") == name
                ):
                    return f"{where}: a local, parameter or pattern variable named {name} in {owner_name} may shadow it"
            else:
                return f"{where}: {name} used as {parent.type} (a method group, nameof, or a write)"
            if not is_property:
                call = access.parent
                if call is None or call.type != "invocation_expression" or call.child_by_field_name("function") != access:
                    return f"{where}: {name} is not called (a method group)"
                access = call
            else:
                outer = access.parent
                if outer is not None and outer.type == "assignment_expression" and outer.child_by_field_name("left") == access:
                    return f"{where}: {name} is written"
            found_accesses.setdefault(str(Path(spelled_path).resolve()), []).append(access)
    except cac.Refused as refusal:
        return str(refusal)
    return found_accesses


# --- the edit -----------------------------------------------------------------------------


class _Failed(Exception):
    pass


def apply(plan_: Plan, engine: Callable[[list[str], str], object]) -> tuple[list[str], bool]:
    """Write ``plan_``; returns the paths it changed and whether the
    declaring file is to be deleted. On any failure every byte goes back and
    :class:`_Failed` says why."""
    from flag_cleanup.constant_args_csharp import render_read_rules

    paths = sorted({plan_.path, *(c[0] for c in plan_.calls), *plan_.crefs, *plan_.tests, *plan_.parens})
    git_ops.before_writing(paths)
    before = {path: Path(path).read_bytes() for path in paths}
    sentinel = choose_sentinel(before.values())
    if sentinel is None:
        raise _Failed("no free sentinel name")
    forms = {**CSHARP_FORMS, "call": "{}_" + plan_.literal + "()", "cut": "", "open": "(/*{}_open*/", "close": ")"}
    spans: dict[str, list[tuple[int, int, str]]] = {}
    if not plan_.whole_file:
        spans[plan_.path] = [(*plan_.member, "type" if plan_.whole_type else "member")]
    cuts = {path: [(start, end) for start, end, _ in tests] for path, tests in plan_.tests.items()}
    for path, start, end in plan_.calls:
        if path == plan_.path and plan_.member[0] <= start < plan_.member[1]:
            continue
        spans.setdefault(path, []).append((start, end, "call"))
    for path, ranges in cuts.items():
        spans.setdefault(path, []).extend((start, end, "cut") for start, end in ranges)
    for path, pairs in plan_.parens.items():
        for open_at, close_at in pairs:
            spans.setdefault(path, []).extend([(open_at, open_at, "open"), (close_at, close_at, "close")])
    marked: dict[str, bytes] = {}
    failure: str | None = None
    try:
        for path in paths:
            out = before[path]
            for start, end, form in sorted(spans.get(path, []), reverse=True):
                out = out[:start] + forms[form].format(sentinel).encode("ascii") + out[end:]
            marked[path] = out
            Path(path).write_bytes(out)
        engine(paths, render_rules("csharp", [], sentinel) + "\n" + render_read_rules(sentinel))
        for path in paths:
            out = tidy(marked[path], Path(path).read_bytes())
            if b"\r" in out:
                bom = out.startswith(b"\xef\xbb\xbf")
                fixed = syntax.collapse_introduced_carriage_returns(
                    marked[path].decode("utf-8").removeprefix("\ufeff"),
                    out.decode("utf-8").removeprefix("\ufeff"),
                    "csharp",
                ).encode("utf-8")
                out = (b"\xef\xbb\xbf" if bom else b"") + fixed
            out = tidy_lines(marked[path], out)
            out = _settle_parens(out, sentinel)
            planned = plan_.crefs.get(path, [])
            for tag in dict.fromkeys(t for t, _ in planned):
                if out.count(tag) != sum(1 for t, _ in planned if t == tag):
                    raise _Failed(f"{path}: a cref to delete occurs {out.count(tag)} times, not as planned")
            try:
                # One sentence may hold several: what an earlier deletion took is gone.
                out = cs_doc_crefs.delete_tags(out, [t for t in dict.fromkeys(t for t, text in planned if text is None)])
            except cs_doc_crefs.Refused as exc:
                raise _Failed(f"{path}: {exc}") from exc
            for tag, text in planned:
                if text is not None:
                    out = out.replace(tag, text, 1)
            Path(path).write_bytes(out)
        failure = _postcondition(plan_, paths, before, sentinel)
    except _Failed as exc:
        failure = str(exc)
    except Exception as exc:  # noqa: BLE001 - any surprise: put the bytes back
        failure = f"{type(exc).__name__}: {exc}"
    if failure is not None:
        for path, data in before.items():
            Path(path).write_bytes(data)
        raise _Failed(f"postcondition: {failure}")
    return [path for path in paths if Path(path).read_bytes() != before[path]], plan_.whole_file


#: Where a parenthesized expression needs no parentheses of its own.
_BARE_CONTEXTS = frozenset(
    {"if_statement", "while_statement", "do_statement", "argument", "equals_value_clause", "return_statement",
     "arrow_expression_clause", "parenthesized_expression"}
)


def _settle_parens(data: bytes, sentinel: str) -> bytes:
    """Each ``(/*<sentinel>_open*/ … )`` this pass wrapped around a misparsed
    ``x is null`` (:func:`_misparsed_is`): its parentheses go where the fold
    left the ``is`` expression in a position that needs none (an ``if``
    condition, an argument, a return, an operand of ``&&`` or ``||``), and
    only the marker otherwise (an operand of ``!`` keeps them)."""
    marker = f"/*{sentinel}_open*/".encode("ascii")
    if marker not in data:
        return data
    bom = 3 if data.startswith(b"\xef\xbb\xbf") else 0
    root = forwarder_csharp._parse(data[bom:].decode("utf-8"))
    edits: list[tuple[int, int, bytes]] = []
    for node in _walk(root):
        if node.type != "comment" or node.text != marker:
            continue
        group = node.parent
        inner = [c for c in group.named_children if c.type != "comment"] if group is not None else []
        outer = group.parent if group is not None else None
        operator = outer.child_by_field_name("operator") if outer is not None and outer.type == "binary_expression" else None
        if group is not None and group.type == "parenthesized_expression" and len(inner) == 1 and outer is not None and (
            outer.type in _BARE_CONTEXTS
            # `is` binds tighter than `&&` and `||`: the parentheses were
            # only there to steer the fold, as the customer did not write them.
            or (operator is not None and _text(operator) in ("&&", "||"))
        ):
            edits.append((group.start_byte + bom, group.end_byte + bom, inner[0].text))
        else:
            edits.append((node.start_byte + bom, node.end_byte + bom, b""))
    for start, end, text in sorted(edits, reverse=True):
        data = data[:start] + text + data[end:]
    return data


def _errors(data: bytes) -> int:
    root = forwarder_csharp._parse(data.decode("utf-8", "replace").removeprefix("\ufeff"))
    return sum(1 for n in _walk(root) if n.type == "ERROR" or n.is_missing)


def _postcondition(plan_: Plan, paths: list[str], before: dict[str, bytes], sentinel: str) -> str | None:
    needle = sentinel.encode("ascii")
    for path in paths:
        after = Path(path).read_bytes()
        if needle in after:
            return f"{path}: a mark was not consumed"
        if _errors(after) > _errors(before[path]):
            return f"{path}: parses worse"
    if not plan_.whole_file:
        root = forwarder_csharp._parse(Path(plan_.path).read_bytes().decode("utf-8").removeprefix("\ufeff"))
        if any(o == plan_.owner and _name(m) == plan_.name for o, m in _methods(root)):
            return f"{plan_.path}: {plan_.owner}.{plan_.name} is still declared"
    return None


def _candidates(summaries) -> list[tuple[str, str, str, str]]:
    found: list[tuple[str, str, str, str]] = []
    for summary in summaries:
        if not str(summary.path).endswith(".cs") or summary.original_content == summary.content:
            continue
        if file_deletion.deleted(summary):
            continue
        for owner, name, literal in constant_methods(summary.original_content, summary.content):
            found.append((str(Path(summary.path).resolve()), owner, name, literal))
    return found


#: Rounds of inlining: one constant method's calls can leave another one.
_ROUNDS = 3


def inline(
    summaries: list,
    repo_dir: str,
    rewrite: Callable,
    engine: Callable[[list[str], str], object],
) -> tuple[list, tuple[tuple[str, str, str], ...], tuple[tuple[str, str, str], ...]]:
    """Inline every constant method this run made in a C# file of
    ``summaries``, or report it; a method an inlining reduced is offered in
    the next round. Returns the summaries, the ``bindings`` rows and the
    rows of the tests that went."""
    from flag_cleanup import mock_stubs

    rows: list[tuple[str, str, str]] = []
    test_rows: list[tuple[str, str, str]] = []
    summaries = list(summaries)
    seen: set[tuple[str, str, str]] = set()
    for _ in range(_ROUNDS):
        candidates = [c for c in _candidates(summaries) if c[:3] not in seen]
        if not candidates:
            break
        for path, owner, name, literal in candidates:
            seen.add((path, owner, name))
            relative = os.path.relpath(path, repo_dir)
            described = f"{owner}.{name}, which returns {literal}"
            try:
                planned = plan(path, owner, name, literal, repo_dir)
                if isinstance(planned, str):
                    raise _Failed(planned)
                originals = {
                    p: Path(p).read_bytes()
                    for p in {planned.path, *(c[0] for c in planned.calls), *planned.crefs, *planned.tests}
                }
                changed, whole_file = apply(planned, engine)
            except _Failed as kept:
                logger.info("keeping %s: %s", described, kept)
                rows.append((relative, KEPT, f"{described}: kept, because {forwarder_csharp._tidy(str(kept), repo_dir)}"))
                continue
            except Exception as exc:  # noqa: BLE001 - never refuses the flag
                logger.warning("keeping %s: %s: %s", described, type(exc).__name__, exc)
                rows.append((relative, KEPT, f"{described}: kept, because it could not be judged"))
                continue
            count = len(planned.calls)
            gone = " with its file" if whole_file else (f" with {owner}" if planned.whole_type else "")
            rows.append((
                relative, INLINED,
                f"{described}: inlined at {count} call{'' if count == 1 else 's'}, and deleted{gone}",
            ))
            test_rows += [
                (os.path.relpath(test_path, repo_dir), mock_stubs.TEST, test_name)
                for test_path, tests in planned.tests.items()
                for _, _, test_name in tests
            ]
            by_key = {str(Path(s.path).resolve()): i for i, s in enumerate(summaries)}
            for changed_path in changed:
                text = Path(changed_path).read_text(encoding="utf-8")
                at = by_key.get(changed_path)
                if at is None:
                    summaries.append(rewrite(changed_path, originals[changed_path].decode("utf-8"), text))
                else:
                    old = summaries[at]
                    summaries[at] = rewrite(old.path, old.original_content, text)
            if whole_file:
                summaries = file_deletion.delete(summaries, [planned.path], rewrite)
    return summaries, tuple(rows), tuple(test_rows)
