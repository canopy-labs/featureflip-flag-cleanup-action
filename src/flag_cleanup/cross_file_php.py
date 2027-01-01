"""PHP profile for cross-file key constants.

A declaration is a single-element ``const`` whose value is exactly the key
(:func:`flag_cleanup.key_const._php_key_consts`), either in a class,
interface or enum declared at the top of the file or of a namespace block,
and not ``private``, or at namespace level. Its owner is the class-like's name
and its module the enclosing namespace, both lowercased: PHP resolves class
and namespace names case-insensitively. A namespace constant has no owner.
Constant names keep their case, as PHP compares them.

A trait's constant (PHP 8.2) is read through the classes using the trait:
``Keys::NAME``, and ``self::``/``static::``/``parent::`` in a class or trait
that gets it from there. Such a read is proven when every class it may mean
finds that declaration and no other (:func:`_judge_through_trait`). A private
one is offered too, since the using class reads it as its own. ``Trait::NAME``
itself is an error in PHP, and keeps the declaration.

A class constant can also be read without its name being spelled, from the
class taken whole: ``Keys::class`` handed to reflection or ``constant()``, a
dynamic fetch ``Keys::{$n}``, or the class named in a string. Any such use, of
the owner or of a class proven to inherit from it, keeps every constant it
owns (:func:`constant_escapes`), and so does a template that builds a
constant's name from the class's (:func:`template_escapes`).

A mention in another file is proven in two shapes, only as the whole first
argument of a flag read:

* ``Owner::NAME`` -- the scope, spelled only as names and backslashes,
  resolves to the owner's fully qualified name through the namespace
  section's ``use`` imports written before it, or the section's namespace.
  PHP classes have no global fallback, so this is lexical and complete.
* ``NAME`` -- a ``use const`` of the constant earlier in the section, or a
  reader in the constant's own namespace, or, for a global constant, a reader
  with no namespace.

Anything that may be the constant but is not proven is refused, and the
declaration is kept: a read through a subclass, implementer or trait user;
``self::``, ``static::`` or ``parent::`` that may reach it; ``$x::NAME``; a
qualified constant read (``\\Ns\\NAME``); an import of the name written after
the read; and the name in a string (``constant('Keys::NAME')``) or in inline
HTML (a Blade echo). A mention that can only be another class's own constant
(``Other::NAME`` for a repository class that does not reach the owner) is
skipped.

Repository classes come from an index over every PHP file except Composer's
``vendor/`` directory, whose code cannot name the application's constants.
"""

from __future__ import annotations

import functools
import os
import re
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, replace
from pathlib import Path

from tree_sitter import Node

from flag_cleanup import cross_file_keys as xk
from flag_cleanup import key_const, key_const_visibility, syntax

#: The suffixes the runner treats as PHP. Spelled out rather than imported
#: from the runner, which imports the shared module at load; a test holds the
#: two equal.
PHP_EXTENSIONS: tuple[str, ...] = (".php", ".phtml", ".inc", ".module")

#: Class-likes a constant can be declared in, and what can compete with an
#: owner or stand between a reader's class and it.
_CLASS_LIKES = frozenset({"class_declaration", "interface_declaration", "enum_declaration", "trait_declaration"})
_BODIES = frozenset({"declaration_list", "enum_declaration_list"})
#: The ways a class name is written.
_CLASS_NAMES = frozenset({"name", "qualified_name", "relative_name"})


def _typed(root: Node, types: frozenset[str] | set[str], nodes: dict[str, list[Node]] | None) -> list[Node]:
    """Every node of ``types`` under ``root``: from ``nodes`` (one walk's
    buckets, see :func:`_by_type`) when given, else by walking."""
    if nodes is not None:
        return [n for t in types for n in nodes.get(t, ())]
    return [n for n in xk.walk(root) if n.type in types]


def _by_type(root: Node) -> dict[str, list[Node]]:
    """One walk of ``root``, bucketed by node type, for several collectors."""
    nodes: dict[str, list[Node]] = defaultdict(list)
    for node in xk.walk(root):
        nodes[node.type].append(node)
    return nodes


def _text(node: Node) -> str:
    return node.text.decode("utf-8", "replace")


def _field(parent: Node, child: Node) -> str | None:
    for index, candidate in enumerate(parent.children):
        if candidate.id == child.id:
            return parent.field_name_for_child(index)
    return None


def _join(namespace: str, parts: list[str]) -> str:
    """A fully qualified name, lowercased: PHP ignores case in class and
    namespace names."""
    return "\\".join([namespace, *parts] if namespace else parts).lower()


def _segments(node: Node | None) -> tuple[str, list[str]] | None:
    """How a class or namespace name is written: ``("fq", parts)`` behind a
    leading backslash, ``("rel", parts)`` behind ``namespace\\``, otherwise
    ``("plain", parts)``. None for anything else (``$x``, an expression)."""
    if node is None:
        return None
    if node.type == "name":
        return "plain", [_text(node)]
    if node.type not in ("namespace_name", "qualified_name", "relative_name"):
        return None
    parts: list[str] = []
    for child in node.named_children:
        if child.type == "name":
            parts.append(_text(child))
        elif child.type == "namespace_name":
            parts.extend(_text(n) for n in child.named_children if n.type == "name")
        else:
            return None
    if not parts:
        return None
    if node.type == "relative_name":
        return "rel", parts
    leading = node.children[0] if node.children else None
    return ("fq" if leading is not None and leading.type == "\\" else "plain"), parts


def _spelled(kind: str, parts: list[str]) -> str:
    """The canonical text of a name, as a reader rule compares it."""
    return {"fq": "\\", "rel": "namespace\\"}.get(kind, "") + "\\".join(parts)


# --- namespace sections and imports ----------------------------------------------


@dataclass(frozen=True)
class _Section:
    """One namespace's stretch of a file: ``namespace X;`` up to the next
    ``namespace``, a braced ``namespace X { }`` body, or the whole of a file
    that declares none. A ``use`` applies only inside its own section."""

    namespace: str  # lowercased; "" for the global namespace
    start: int
    end: int


def _sections(root: Node) -> list[_Section]:
    definitions = [c for c in root.named_children if c.type == "namespace_definition"]
    if not definitions:
        return [_Section("", 0, root.end_byte)]
    found: list[_Section] = []
    for index, definition in enumerate(definitions):
        written = _segments(definition.child_by_field_name("name"))
        namespace = _join("", written[1]) if written is not None else ""
        body = definition.child_by_field_name("body")
        if body is not None:
            found.append(_Section(namespace, body.start_byte, body.end_byte))
            continue
        end = definitions[index + 1].start_byte if index + 1 < len(definitions) else root.end_byte
        found.append(_Section(namespace, definition.end_byte, end))
    return found


def _section_at(sections: list[_Section], byte: int) -> _Section | None:
    return next((s for s in sections if s.start <= byte < s.end), None)


@dataclass(frozen=True)
class _Import:
    """One clause of a ``use`` declaration."""

    kind: str  # "class", "const", "function", or "unreadable"
    #: The imported name as written, without a leading backslash.
    target: str
    #: The name it binds in its section: the alias, else the last segment.
    alias: str
    aliased: bool
    #: Where its declaration starts: an import applies only after it.
    start: int
    node: Node


def _use_kind(node: Node) -> str | None:
    """``const`` or ``function`` when ``node`` carries that keyword."""
    return next(
        (c.type for c in node.children if not c.is_named and c.type in ("const", "function")),
        None,
    )


def _imports(root: Node, nodes: dict[str, list[Node]] | None = None) -> list[_Import]:
    found: list[_Import] = []
    for declaration in _typed(root, {"namespace_use_declaration"}, nodes):
        group = declaration.child_by_field_name("body")
        prefix: list[str] = []
        if group is not None:
            written = _segments(
                next((c for c in declaration.named_children if c.type == "namespace_name"), None)
            )
            if written is None:
                found.append(_Import("unreadable", "", "", False, declaration.start_byte, declaration))
                continue
            prefix = written[1]
            clauses = [c for c in group.named_children if c.type == "namespace_use_clause"]
        else:
            clauses = [c for c in declaration.named_children if c.type == "namespace_use_clause"]
        for clause in clauses:
            alias = clause.child_by_field_name("alias")
            written = _segments(
                next(
                    (
                        c
                        for c in clause.named_children
                        if c.type in ("name", "qualified_name")
                        and (alias is None or c.id != alias.id)
                    ),
                    None,
                )
            )
            if written is None:
                found.append(_Import("unreadable", "", "", False, declaration.start_byte, clause))
                continue
            parts = prefix + written[1]
            found.append(
                _Import(
                    _use_kind(clause) or _use_kind(declaration) or "class",
                    "\\".join(parts),
                    _text(alias) if alias is not None else parts[-1],
                    alias is not None,
                    declaration.start_byte,
                    clause,
                )
            )
    return found


def _bound(
    imports: list[_Import], section: _Section, kind: str, alias: str, at: int, *, fold: bool
) -> tuple[list[_Import], bool]:
    """The imports of ``kind`` binding ``alias`` in ``section`` before ``at``,
    and whether one binds it at or after ``at``. An import that cannot be read
    counts as binding everything after it, so it can only refuse."""
    before: list[_Import] = []
    later = False
    for each in imports:
        if not section.start <= each.start < section.end:
            continue
        if each.kind == "unreadable":
            later = True
            continue
        if each.kind != kind:
            continue
        if (each.alias.lower() == alias.lower()) if fold else (each.alias == alias):
            if each.start < at:
                before.append(each)
            else:
                later = True
    return before, later


def _resolve_class(sections: list[_Section], imports: list[_Import], scope: Node) -> str | None:
    """The lowercased fully qualified name a class name means at ``scope``.

    None when it cannot be told: an import written after it, or one that
    cannot be read, could decide it, or two bind it (a fatal error PHP raises
    at compile time, so never in running code).
    """
    written = _segments(scope)
    section = _section_at(sections, scope.start_byte)
    if written is None or section is None:
        return None
    kind, parts = written
    if kind == "fq":
        return _join("", parts)
    if kind == "rel":
        return _join(section.namespace, parts)
    before, later = _bound(imports, section, "class", parts[0], scope.start_byte, fold=True)
    if later or len(before) > 1:
        return None
    if before:
        return _join("", [*before[0].target.split("\\"), *parts[1:]])
    return _join(section.namespace, parts)


# --- declarations -----------------------------------------------------------------


def _top_level(node: Node) -> bool:
    """Whether ``node`` is a statement of the file or of a braced namespace."""
    parent = node.parent
    if parent is None:
        return False
    if parent.type == "program":
        return True
    return (
        parent.type == "compound_statement"
        and parent.parent is not None
        and parent.parent.type == "namespace_definition"
    )


def _backing(enum: Node) -> str | None:
    """The backing type an enum declares (``string``, ``int``), lowercased;
    None for a pure enum."""
    typ = next((c for c in enum.named_children if c.type == "primitive_type"), None)
    return _text(typ).lower() if typ is not None else None


def _enum_entries(
    path: str, root: Node, source: str, flag_key: str
) -> tuple[list[xk.KeyDeclaration], list[xk.Refusal]]:
    """The provable cases holding ``flag_key``, and a refusal for every other one.

    A case is proven when its enum is string-backed and declared at the top of
    the file or of a braced namespace, its value is the key as a plain string,
    and the file parses whole. ``->value`` on a backed case is a built-in
    readonly property no enum can intercept (an enum declares no ``__get`` and
    cannot be extended), so it is the case's only accessor.
    """
    sections = _sections(root)
    held = xk.key_token(flag_key)
    found: list[xk.KeyDeclaration] = []
    refused: list[xk.Refusal] = []
    for enum in xk.walk(root):
        if enum.type != "enum_declaration":
            continue
        name = enum.child_by_field_name("name")
        body = enum.child_by_field_name("body")
        if name is None or body is None:
            continue
        holding = [
            case
            for case in body.named_children
            if case.type == "enum_case"
            and (value := case.child_by_field_name("value")) is not None
            and held.search(_text(value))
        ]
        section = _section_at(sections, enum.start_byte)
        for case in holding:
            case_name = _text(case.child_by_field_name("name"))
            entry = f"{_text(name)}::{case_name}"
            if not _top_level(enum) or section is None:
                refused.append(xk.refusal(path, case, xk.UNSUPPORTED_FORM, source, entry))
                continue
            if (
                root.has_error
                or _backing(enum) != "string"
                or _literal(case.child_by_field_name("value")) != flag_key
            ):
                refused.append(xk.refusal(path, case, xk.ENUM_UNPROVEN, source, entry))
                continue
            found.append(
                xk.KeyDeclaration(
                    path,
                    case_name,
                    _text(name).lower(),
                    section.namespace,
                    kind=xk.ENUM_ENTRY,
                    accessors=frozenset({"value"}),
                    entry_text=entry,
                )
            )
    return found, refused


def entry_findings(path: str, source: str, flag_key: str) -> list[xk.Refusal]:
    """The cases that cannot be proven, and mentions of proven ones in their own file.

    The reader invocation never rewrites the declaring file, and a mention
    there (``self::NAME->value``, ``const ALIAS = self::NAME;``, a
    ``constant('self::NAME')`` string) is a read or a second path to the case
    that no rule follows, so it is reported rather than left silently.
    """
    from flag_cleanup import cross_file_php_features as features

    root = syntax._parse(source, "php")
    found, refused = _enum_entries(path, root, source, flag_key)
    refused = refused + features.classes(path, root, source, flag_key)[1]
    for decl in found:
        token = xk.mention_pattern([decl.name])
        for node in xk.walk(root):
            if node.type == "name" and _text(node) == decl.name:
                if node.parent is not None and node.parent.type == "enum_case":
                    continue  # a case's own name
            elif not (node.type in _TEXT_NODES and token.search(_text(node))):
                continue
            refused.append(xk.refusal(path, node, xk.UNSUPPORTED_FORM, source, decl.entry))
            break
    return refused


def declarations(path: str, source: str, flag_key: str) -> list[xk.KeyDeclaration]:
    root = syntax._parse(source, "php")
    sections = _sections(root)
    found: list[xk.KeyDeclaration] = []
    for const in key_const.key_consts(root, source.encode("utf-8"), "php", flag_key):
        if not key_const_visibility.visible_key_consts([const], "php"):
            continue  # private outside a trait, or local: no other file can name it
        node = const.declaration
        body = node.parent
        if body is not None and body.type in _BODIES:
            owner = body.parent
            name = owner.child_by_field_name("name") if owner is not None else None
            if owner is None or owner.type not in _CLASS_LIKES or name is None or not _top_level(owner):
                continue  # an anonymous class, or one declared conditionally
            owner_name: str | None = _text(name).lower()
        elif _top_level(node):
            owner_name = None
        else:
            continue
        section = _section_at(sections, node.start_byte)
        if section is not None:
            found.append(
                xk.KeyDeclaration(path, const.name, owner_name, section.namespace, enclosed=_enclosed(const))
            )
    from flag_cleanup import cross_file_php_features as features

    entries, _refused = _enum_entries(path, root, source, flag_key)
    entries = entries + features.classes(path, root, source, flag_key)[0]
    if vendored(Path(path).resolve()):
        return [replace(d, third_party=True) for d in found + entries]
    return found + entries


def only_in_traits(source: str, flag_key: str) -> bool:
    """Whether every key constant ``source`` declares is a trait's."""
    consts = key_const.key_consts(syntax._parse(source, "php"), source.encode("utf-8"), "php", flag_key)
    return bool(consts) and all(key_const_visibility._in_php_trait(c.declaration) for c in consts)


def _enclosed(const: key_const.KeyConst) -> bool:
    """Whether ``const`` is a trait's private constant: read in the trait, the
    classes using it and the other traits those use, and nowhere else."""
    return key_const_visibility._in_php_trait(const.declaration) and any(
        c.type == "visibility_modifier" and _text(c).lower() == "private" for c in const.declaration.children
    )


def enclosed_in(repo_dir: str, paths: Iterable[str], flag_key: str) -> frozenset[str] | None:
    """:func:`enclosed_readers` for the key constants ``paths`` declare, or
    None when another file may read one of them from anywhere."""
    found: list[xk.KeyDeclaration] = []
    for path in paths:
        try:
            source = Path(path).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        declared = declarations(str(Path(path).resolve()), source, flag_key)
        root = syntax._parse(source, "php")
        visible = [
            c
            for c in key_const.key_consts(root, source.encode("utf-8"), "php", flag_key)
            if key_const_visibility.visible_key_consts([c], "php")
        ]
        if len(declared) != len(visible) or not all(d.enclosed for d in declared):
            return None  # an enum case, a feature class, or a conditional declaration too
        found += declared
    return enclosed_readers(tuple(found), repo_dir) if found else None


def _class_likes(
    root: Node, sections: list[_Section], nodes: dict[str, list[Node]] | None = None
) -> list[tuple[str, str, Node]]:
    """``(namespace, name as written, node)`` of every named class-like in the
    file, wherever it is declared: a conditional declaration competes too."""
    found: list[tuple[str, str, Node]] = []
    for node in _typed(root, _CLASS_LIKES, nodes):
        name = node.child_by_field_name("name")
        section = _section_at(sections, node.start_byte)
        if name is not None and section is not None:
            found.append((section.namespace, _text(name), node))
    return found


def _constant_names(class_like: Node) -> set[str]:
    """Every constant and enum case a class-like declares directly."""
    body = class_like.child_by_field_name("body") or next(
        (c for c in class_like.named_children if c.type == "declaration_list"), None
    )
    names: set[str] = set()
    for child in body.named_children if body is not None else []:
        if child.type == "const_declaration":
            for element in child.named_children:
                if element.type != "const_element":
                    continue
                name = next((c for c in element.named_children if c.type == "name"), None)
                if name is not None:
                    names.add(_text(name))
        elif child.type == "enum_case":
            name = child.child_by_field_name("name")
            if name is not None:
                names.add(_text(name))
    return names


def _literal(node: Node | None) -> str | None:
    """A plain string literal's text, backslashes unescaped and any leading
    one dropped; None for interpolation or anything that is not a string."""
    if node is None or node.type not in ("string", "encapsed_string"):
        return None
    raw = _text(node)
    if len(raw) < 2 or raw[0] not in "'\"" or raw[-1] != raw[0]:
        return None
    body = raw[1:-1]
    if raw[0] == '"' and ("$" in body or "{" in body):
        return None
    return body.replace("\\\\", "\\").lstrip("\\")


def _arguments(call: Node) -> list[Node | None]:
    """The value of each positional argument of a call; None for a named or
    spread one."""
    arguments = call.child_by_field_name("arguments")
    values: list[Node | None] = []
    for argument in arguments.named_children if arguments is not None else []:
        if argument.type != "argument" or len(argument.named_children) != 1:
            values.append(None)
            continue
        values.append(argument.named_children[0])
    return values


#: What starts a scope of local variables.
_FUNCTIONS = frozenset({"anonymous_function", "arrow_function", "method_declaration", "function_definition"})
#: Calls that write local variables they do not name.
_WRITES_LOCALS = frozenset({"extract", "parse_str", "mb_parse_str", "eval", "assert"})
#: What makes the closed world of :func:`_alias_keys` open: a variable or code
#: not written there, and a jump into the guarded block.
_OPEN_SCOPE = frozenset(
    {
        "dynamic_variable_name", "include_expression", "include_once_expression",
        "require_expression", "require_once_expression", "named_label_statement",
    }
)


def _function_of(node: Node) -> Node | None:
    """The function whose local variables ``node`` uses."""
    current = node.parent
    while current is not None and current.type != "declaration_list":
        if current.type in _FUNCTIONS:
            return current
        current = current.parent
    return None


def _called(call: Node | None) -> str:
    if call is None or call.type != "function_call_expression":
        return ""
    return _text(call.child_by_field_name("function")).rsplit("\\", 1)[-1].strip().lower()


def _assigned(variable: Node) -> bool:
    """Whether ``variable`` is what an ``=`` writes."""
    parent = variable.parent
    return parent.type == "assignment_expression" and _field(parent, variable) == "left"


def _renames_functions(root: Node) -> bool:
    """Whether the file imports a function under another name
    (``use function extract as pull;``), or one of its own as ``class_alias``:
    a call may then be another than its name says."""
    for clause in _typed(root, {"namespace_use_clause"}, None):
        around = [clause, clause.parent, clause.parent.parent]
        if any(c.type == "function" for node in around if node.type != "program" for c in node.children):
            words = [_text(c).lower() for c in clause.children]
            if "as" in words or words[-1].rsplit("\\", 1)[-1] == "class_alias":
                return True
    return False


def _only_read_locally(function: Node) -> bool:
    """Whether a local variable of ``function`` is only written where it is named."""
    return not any(n.type in _OPEN_SCOPE or _called(n) in _WRITES_LOCALS for n in xk.walk(function))


def _plain_key(node: Node) -> str | None:
    """:func:`_literal`, without a double-quoted escape other than ``\\\\``."""
    if _text(node)[:1] == '"' and "\\" in _text(node).replace("\\\\", ""):
        return None
    return _literal(node)


def _alias_keys(call: Node) -> list[tuple[str, Node]] | None:
    """The names ``class_alias($map[$name], $name)`` can make an alias, each
    with the key saying so, when they are written in the same function::

        $map = ['Old\\Name' => NewName::class];
        spl_autoload_register(static function (string $name) use ($map): void {
            if (isset($map[$name])) {
                class_alias($map[$name], $name);
            }
        });

    The call runs only inside that ``if``, so ``$name`` is a key of ``$map``
    there. Neither can have changed: every mention of either variable is
    listed here, and nothing in the functions can write one without naming it.
    None for anything else.
    """
    values = _arguments(call)
    alias = values[1] if len(values) > 1 else None
    inner = _function_of(call)
    if alias is None or alias.type != "variable_name" or inner is None:
        return None
    name = _text(alias)

    def lookup(node: Node | None) -> str | None:
        """``$map`` of ``$map[$name]``."""
        if node is None or node.type != "subscript_expression" or len(node.named_children) != 2:
            return None
        base, index = node.named_children
        if base.type != "variable_name" or index.type != "variable_name" or _text(index) != name:
            return None
        return _text(base)

    table = None
    child, parent = call, call.parent
    while parent is not None and child.id != inner.id:
        if parent.type == "if_statement" and _field(parent, child) == "body":
            condition = parent.child_by_field_name("condition")
            guard = condition.named_children if condition is not None else []
            if len(guard) == 1 and _called(guard[0]) == "isset":
                tested = _arguments(guard[0])
                table = lookup(tested[0]) if len(tested) == 1 else None
                if table is not None:
                    break
        child, parent = parent, parent.parent
    if table is None:
        return None

    def read(node: Node) -> bool:
        """Whether a mention of either variable in ``inner`` only reads it."""
        parent = node.parent
        if parent.type == "subscript_expression" and lookup(parent) == table:
            parent = parent.parent
        if parent.type != "argument" or _called(parent.parent.parent) not in ("isset", "class_alias"):
            return False
        # `\My\class_alias(…)` is the project's own, and may take it by reference.
        return "\\" not in _text(parent.parent.parent.child_by_field_name("function")).lstrip("\\")

    outer, assigned = inner, []
    for node in xk.walk(inner):
        if node.type != "variable_name" or _text(node) not in (name, table):
            continue
        parent = node.parent
        if parent.type == "simple_parameter" and _text(node) == name:
            if parent.child_by_field_name("reference_modifier") is not None:
                return None
        elif parent.type == "anonymous_function_use_clause" and _text(node) == table:
            if parent.parent.id == inner.id:
                outer = _function_of(inner)
        elif _text(node) == table and _assigned(node):
            assigned.append(node.parent)
        elif not read(node):
            return None
    if outer is None or not _only_read_locally(outer):
        return None
    if outer.id != inner.id:
        for node in xk.walk(outer):
            if node.type != "variable_name" or _text(node) != table:
                continue
            if inner.start_byte <= node.start_byte < inner.end_byte:
                continue
            if not _assigned(node):
                return None
            assigned.append(node.parent)
    if len(assigned) != 1 or assigned[0].parent.type != "expression_statement":
        return None
    literal = assigned[0].child_by_field_name("right")
    if (
        literal is None
        or literal.type != "array_creation_expression"
        or _function_of(assigned[0]).id != outer.id
    ):
        return None
    keys: list[tuple[str, Node]] = []
    for element in literal.named_children:
        if element.type == "comment":
            continue
        pair = [c for c in element.named_children if c.type != "comment"]
        key = _plain_key(pair[0]) if element.type == "array_element_initializer" and len(pair) == 2 else None
        if not key:
            return None
        keys.append((key, pair[0]))
    return keys


def _computed(call: Node) -> xk.DeclarationsUnreadable:
    return xk.DeclarationsUnreadable(call, xk.COMPUTED_NAME, call.start_point[0] + 1)


def _runtime_names(
    root: Node,
    sections: list[_Section],
    imports: list[_Import],
    nodes: dict[str, list[Node]] | None = None,
) -> tuple[set[xk.QualifiedName], dict[tuple[str, str], int]]:
    """What ``define()`` and ``class_alias()`` declare at run time.

    A constant ``define()``d, or a class aliased, under the owner's name can
    stand in for a declaration, so each counts against it. One whose name
    cannot be read might be anything, and makes the file unreadable. Each
    class comes with the line naming it.
    """
    names: set[xk.QualifiedName] = set()
    classes: dict[tuple[str, str], int] = {}
    for call in _typed(root, {"function_call_expression"}, nodes):
        written = _segments(call.child_by_field_name("function"))
        callee = written[1][-1].lower() if written is not None else ""
        if callee not in ("define", "class_alias"):
            continue
        values = _arguments(call)
        if callee == "define":
            target = _literal(values[0] if values else None)
            if not target:
                raise _computed(call)
            *namespace, name = target.split("\\")
            names.add((_join("", namespace), None, name))
            continue
        alias = values[1] if len(values) > 1 else None
        target = _literal(alias)
        if target is None and alias is not None and alias.type == "class_constant_access_expression":
            parts = alias.named_children
            if len(parts) == 2 and _text(parts[1]).lower() == "class":
                target = _resolve_class(sections, imports, parts[0])
        found = [(target, call)] if target else None if root.has_error or _renames_functions(root) else _alias_keys(call)
        if found is None:
            raise _computed(call)
        for target, at in found:
            *namespace, name = target.split("\\")
            classes.setdefault((_join("", namespace), name.lower()), at.start_point[0] + 1)
    return names, classes


def _vendored_or_unreadable(read):
    """``read`` for a file, except that a Composer ``vendor/`` file (see
    :func:`vendored`) this cannot read declares nothing instead of failing
    closed. A real vendor tree holds dozens of files this grammar cannot parse
    or whose ``define()`` names are computed, and each would void every key
    whose owner it happens to spell (``keys`` is a common word). A vendored
    file that does parse still competes: a path repository can copy the
    application's own classes there."""

    def guarded(path: str, source: str):
        try:
            return read(path, source)
        except xk.DeclarationsUnreadable:
            if vendored(Path(path)):
                return set()
            raise

    guarded.__doc__ = read.__doc__
    return guarded


#: An XML declaration or stylesheet line. The grammar takes its ``<?`` for a
#: short open tag. PHP prints it, or, with short tags on, stops on the syntax
#: error (``xml version="1.0"``) before anything of the file runs.
_XML_TAG = re.compile(r"""<\?(?=xml(?:-stylesheet)?\s+[\w:-]+\s*=\s*\\?["'])""", re.IGNORECASE)


def _parse_declaring(source: str) -> Node:
    """``source``'s tree for what it declares, XML declarations read as the
    text they are. Every line and byte stays where it was."""
    return syntax._parse(_XML_TAG.sub("< ", source), "php")


@functools.lru_cache(maxsize=1024)
def _declared(
    source: str,
) -> tuple[frozenset[xk.QualifiedName], dict[tuple[str, str], int]] | tuple[str, int]:
    """:func:`declared_names` and :func:`declared_classifiers` (each with its
    line) of one text, from one parse and one walk, or the reason and the line
    when they cannot all be read.

    Cached by text: the competition check asks both of every file that spells
    a name or an owner, for every flag of a run, and on a real Laravel
    checkout that is hundreds of vendored files spelling ``keys``.
    """
    root = _parse_declaring(source)
    if root.has_error:
        return xk.UNPARSED_FILE, _first_error(root)
    nodes = _by_type(root)
    sections = _sections(root)
    class_likes = _class_likes(root, sections, nodes)
    names: set[xk.QualifiedName] = {
        (namespace, name.lower(), member)
        for namespace, name, node in class_likes
        for member in _constant_names(node)
    }
    for node in nodes.get("const_declaration", ()):
        if node.parent is not None and node.parent.type in _BODIES:
            continue
        section = _section_at(sections, node.start_byte)
        for element in node.named_children:
            name = next((c for c in element.named_children if c.type == "name"), None)
            if element.type == "const_element" and name is not None and section is not None:
                names.add((section.namespace, None, _text(name)))
    try:
        defined, aliased = _runtime_names(root, sections, _imports(root, nodes), nodes)
    except xk.DeclarationsUnreadable as unreadable:
        return unreadable.reason, unreadable.line
    classifiers = dict(aliased)
    for namespace, name, node in reversed(class_likes):
        classifiers[(namespace, name.lower())] = node.child_by_field_name("name").start_point[0] + 1
    return frozenset(names | defined), classifiers


def _first_error(root: Node) -> int:
    """The 1-based line of the first thing the parser could not read."""
    lines, stack = [], [c for c in root.children if c.has_error or c.is_missing]
    while stack:
        node = stack.pop()
        if node.type == "ERROR" or node.is_missing:
            lines.append(node.start_point[0] + 1)
        stack.extend(c for c in node.children if c.has_error or c.is_missing)
    return min(lines, default=root.start_point[0] + 1)


def _all_declared(path: str, source: str) -> tuple[frozenset[xk.QualifiedName], dict[tuple[str, str], int]]:
    declared = _declared(source)
    if isinstance(declared[0], str):
        raise xk.DeclarationsUnreadable(path, *declared)
    return declared


def classifier_line(source: str, classifier: tuple[str, str]) -> int | None:
    """The line declaring one of :func:`declared_classifiers`."""
    return _all_declared("", source)[1].get(classifier)


@_vendored_or_unreadable
def declared_names(path: str, source: str) -> set[xk.QualifiedName]:
    """Every constant and enum case of every class-like here, every namespace
    constant, and every ``define()``, whatever its value or visibility."""
    return set(_all_declared(path, source)[0])


@_vendored_or_unreadable
def declared_classifiers(path: str, source: str) -> set[tuple[str, str]]:
    """``(namespace, name)`` of every class-like here and every ``class_alias()``."""
    return set(_all_declared(path, source)[1])


# --- the class index --------------------------------------------------------------


def vendored(path: Path) -> bool:
    """Whether ``path`` sits in a Composer ``vendor/`` directory: one beside a
    ``composer.json``. A dependency's code cannot name the application's own
    constants without a dependency cycle, and parsing it dominates the cost."""
    # Asked of every file each time the class index is consulted, so text
    # first: nearly every path has no such directory.
    text = str(path)
    at = 0 if text.startswith("vendor/") else text.find("/vendor/") + 1 or -1
    while at >= 0:
        if os.path.isfile(f"{text[:at]}composer.json"):
            return True
        at = text.find("/vendor/", at) + 1 or -1
    return False


@dataclass(frozen=True)
class _ClassInfo:
    fqn: str
    kind: str
    #: What it extends, implements and uses (traits), as lowercased fully
    #: qualified names; None for one that cannot be resolved.
    parents: tuple[str | None, ...]
    #: Its own constants and enum cases.
    constants: frozenset[str]
    #: ``parents`` with how each is reached (``extends``, ``implements``,
    #: ``uses``) and its last segment as written, lowercased.
    links: tuple[tuple[str, str | None, str], ...] = ()


@dataclass(frozen=True)
class _Share:
    classes: tuple[_ClassInfo, ...]
    #: Every name a ``class_alias()`` here makes an alias.
    aliases: frozenset[str] = frozenset()
    #: The anonymous classes, which no name reaches.
    anonymous: tuple[_ClassInfo, ...] = ()
    #: Of a file that did not parse whole, the names it declares a class-like
    #: under and every word in it, lowercased: what the parse may have missed.
    broken: tuple[frozenset[str], frozenset[str]] | None = None
    #: A ``class_alias()`` here makes a name that cannot be read an alias.
    any_alias: bool = False


def _links(
    node: Node, sections: list[_Section], imports: list[_Import]
) -> tuple[tuple[str, str | None, str], ...]:
    roles = {"base_clause": "extends", "class_interface_clause": "implements", "use_declaration": "uses"}
    body = node.child_by_field_name("body") or next(
        (c for c in node.named_children if c.type == "declaration_list"), None
    )
    clauses = [c for c in node.named_children if roles.get(c.type) in ("extends", "implements")]
    clauses += [c for c in (body.named_children if body is not None else []) if c.type == "use_declaration"]
    return tuple(
        (roles[clause.type], _resolve_class(sections, imports, n), _text(n).rsplit("\\", 1)[-1].lower())
        for clause in clauses
        for n in clause.named_children
        if n.type in _CLASS_NAMES
    )


def _class_info(fqn: str, node: Node, sections: list[_Section], imports: list[_Import]) -> _ClassInfo:
    links = _links(node, sections, imports)
    return _ClassInfo(
        fqn, node.type, tuple(parent for _role, parent, _simple in links), frozenset(_constant_names(node)), links
    )


#: What PHP allows between two tokens.
_GAP = r"(?:\s|/\*.*?\*/|(?://|\#)[^\n]*\n)"
#: A PHP name, in lowercased text.
_NAME = r"[a-z_\x80-\U0010ffff][0-9a-z_\x80-\U0010ffff]*"
_WORD = re.compile(_NAME)


def _declaring(keywords: str) -> re.Pattern[str]:
    """The names lowercased text declares with one of ``keywords``. A keyword
    may be the last word of a comment above the declaration (``// Its trait``),
    so each match takes the keyword alone and only looks at what follows."""
    return re.compile(rf"\b(?:{keywords})(?={_GAP}+({_NAME}))", re.DOTALL)


_DECLARED = _declaring("class|trait|enum|interface")


def _share(text: str) -> tuple[_Share, bool]:
    root = _parse_declaring(text)
    sections, imports = _sections(root), _imports(root)
    classes = tuple(
        _class_info(_join(namespace, [name]), node, sections, imports)
        for namespace, name, node in _class_likes(root, sections)
    )
    anonymous = tuple(
        _class_info("", node, sections, imports) for node in _typed(root, {"anonymous_class"}, None)
    )
    try:
        aliases = frozenset(
            _join(namespace, [name]) for namespace, name in _runtime_names(root, sections, imports)[1]
        )
    except xk.DeclarationsUnreadable:
        aliases = None  # an alias of anything, under any name
    broken = None
    if root.has_error:
        lowered = text.lower()
        broken = frozenset(_DECLARED.findall(lowered)), frozenset(_WORD.findall(lowered))
    return _Share(classes, aliases or frozenset(), anonymous, broken, aliases is None), aliases is not None and broken is None


@dataclass(frozen=True)
class _Index:
    by_fqn: dict[str, tuple[_ClassInfo, ...]]
    #: A PHP file could not be read or parsed whole: it may declare anything.
    incomplete: bool
    #: Names some ``class_alias()`` binds. Which class one stands for is a
    #: run-time fact, so it may be the owner, whatever else declares the name
    #: (an IDE stub, an ``if (false) { class X {} }`` shim).
    aliases: frozenset[str] = frozenset()
    #: Every anonymous class, for what it inherits and redeclares.
    anonymous: tuple[_ClassInfo, ...] = ()
    #: The path of every file with a :attr:`_Share.broken`, and that.
    broken: tuple[tuple[str, frozenset[str], frozenset[str]], ...] = ()
    any_alias: bool = False
    #: Some file could not be read at all.
    unreadable: bool = False
    #: Every class-like, the anonymous ones too, with its file.
    placed: tuple[tuple[_ClassInfo, str], ...] = ()

    def reaches(self, fqn: str, owner: str) -> bool:
        """Whether the class ``fqn`` may be, or inherit from, ``owner``.

        Fails closed: an incomplete index, or an ancestor outside it or that
        cannot be resolved (it may be a ``class_alias`` of the owner), may
        reach anything.
        """
        if self.incomplete:
            return True
        pending: list[str | None] = [fqn]
        seen: set[str] = set()
        while pending:
            current = pending.pop()
            if current is None or current == owner or current in self.aliases:
                return True
            if current in seen:
                continue
            seen.add(current)
            infos = self.by_fqn.get(current)
            if not infos:
                return True
            for info in infos:
                pending.extend(info.parents)
        return False

    def inherits(self, fqn: str, owner: str) -> bool:
        """Whether the class ``fqn`` is ``owner`` or provably inherits from it
        through repository classes: the strict counterpart of :meth:`reaches`,
        which fails open on an ancestor outside the index."""
        pending: list[str | None] = [fqn]
        seen: set[str] = set()
        while pending:
            current = pending.pop()
            if current == owner:
                return True
            if current is None or current in seen:
                continue
            seen.add(current)
            for info in self.by_fqn.get(current, ()):
                pending.extend(info.parents)
        return False

    def unrelated(self, fqn: str, owner: str) -> bool:
        """Whether ``fqn`` is surely a repository class that is not the owner
        and does not inherit from it: ``fqn::NAME`` is then its own constant."""
        return fqn != owner and fqn in self.by_fqn and not self.reaches(fqn, owner)


def _combine(shares: list[tuple[str, _Share]], incomplete: bool, unreadable: bool) -> _Index:
    by_fqn: dict[str, list[_ClassInfo]] = defaultdict(list)
    aliases: set[str] = set()
    anonymous: list[_ClassInfo] = []
    for _path, share in shares:
        for info in share.classes:
            by_fqn[info.fqn].append(info)
        aliases |= share.aliases
        anonymous.extend(share.anonymous)
    return _Index(
        {k: tuple(v) for k, v in by_fqn.items()}, incomplete, frozenset(aliases), tuple(anonymous),
        tuple((path, *share.broken) for path, share in shares if share.broken is not None),
        any(share.any_alias for _path, share in shares),
        unreadable,
        tuple((info, path) for path, share in shares for info in (*share.classes, *share.anonymous)),
    )


#: Every PHP class-like in a checkout, Composer's ``vendor/`` aside.
php_index = xk.CheckoutIndex("PHP", PHP_EXTENSIONS, _share, _combine, exclude=vendored)


# --- proving a read ---------------------------------------------------------------

#: Where a string's or an inline-HTML run's characters live. ``constant()`` and
#: ``defined()`` reach a constant through text, and a Blade echo is inline HTML.
_TEXT_NODES = frozenset({"string_content", "nowdoc_string", "text"})
#: Parents under which a ``name`` is never a constant read.
_NEVER_A_CONSTANT = frozenset(
    {
        "namespace_name", "namespace_use_clause", "named_type", "base_clause",
        "class_interface_clause", "use_declaration", "use_instead_of_clause",
        "use_as_clause", "object_creation_expression", "attribute", "type_list",
        "variable_name", "named_label_statement", "goto_statement", "declare_directive",
    }
)
#: Fields that never hold a constant read: a member, method, function,
#: declaration or named-argument name, a class scope, a type.
_NEVER_A_CONSTANT_FIELDS = frozenset({"name", "function", "scope", "type", "return_type"})


def _position(node: Node) -> str:
    """What a ``name`` (or a qualified name) is where it stands.

    ``member``: the constant of a class constant access. ``class``: the scope
    of one, which names a class. ``qualified``: a name inside a qualified
    constant read (``\\Ns\\NAME``). ``constant``: a bare constant read.
    ``other``: a declaration, member, function, type, label or import.
    Decided by elimination, so an unlisted position is read as a constant
    and can only refuse.
    """
    parent = node.parent
    if parent is None:
        return "other"
    if parent.type == "class_constant_access_expression":
        children = parent.named_children
        return "member" if len(children) > 1 and children[-1].id == node.id else "class"
    if parent.type in ("qualified_name", "relative_name"):
        return "qualified" if _position(parent) == "constant" else "other"
    if node.type == "name" and key_const._php_is_binding(node):
        return "other"
    field = _field(parent, node)
    if field in _NEVER_A_CONSTANT_FIELDS or parent.type in _NEVER_A_CONSTANT:
        return "other"
    if (
        parent.type == "binary_expression"
        and field == "right"
        and any(not c.is_named and c.type == "instanceof" for c in parent.children)
    ):
        return "other"
    return "constant"


def _read_call(node: Node, accessors: frozenset[str]) -> bool:
    """Whether ``node`` (the constant's name) is the WHOLE first argument of a
    read the reader rules fold: positional, so ``(argument . X .)`` matches."""
    parent = node.parent
    value = parent if parent is not None and parent.type == "class_constant_access_expression" else node
    argument = value.parent
    if argument is None or argument.type != "argument" or len(argument.named_children) != 1:
        return False
    # Also False inside string interpolation, which no rule folds.
    return key_const._php_is_removable_read(node, accessors)


def _read_value(value: Node, accessors: frozenset[str]) -> bool:
    """Whether ``value`` is the WHOLE first argument of a read the reader
    rules fold, as :func:`_read_call` asks of a constant's name."""
    argument = value.parent
    if argument is None or argument.type != "argument" or len(argument.named_children) != 1:
        return False
    return key_const._php_is_removable_argument(value, accessors)


#: What an expression on a case can be read through. Only a plain property
#: access can be proven; a nullsafe one or a method call is another shape.
_ACCESSES = frozenset(
    {
        "member_access_expression",
        "nullsafe_member_access_expression",
        "member_call_expression",
        "nullsafe_member_call_expression",
    }
)


def _entry_read(
    node: Node, decl: xk.KeyDeclaration, accessors: frozenset[str], owner_text: str
) -> xk.KeyReference | str:
    """``Owner::NAME`` resolved to the enum: proven only as ``Owner::NAME->value``,
    the whole first argument of a read. Anything else naming the case is refused."""
    access = node.parent  # the class_constant_access_expression
    outer = access.parent
    target = outer.child_by_field_name("object") if outer is not None else None
    if outer is None or outer.type not in _ACCESSES or target is None or target.id != access.id:
        return xk.NOT_A_READ  # the case itself, handed on as a value
    name = outer.child_by_field_name("name")
    accessor = _text(name) if name is not None and name.type == "name" else ""
    if outer.type != "member_access_expression" or accessor not in decl.accessors:
        return xk.UNSUPPORTED_FORM
    if not _read_value(outer, accessors):
        return xk.NOT_A_READ
    return xk.KeyReference("", owner_text, decl.name, accessor, decl)


def _in_read_position(node: Node, decl: xk.KeyDeclaration, accessors: frozenset[str]) -> bool:
    """Whether a mention spelled like ``decl``'s read sits where a clone of
    its rule would match it."""
    if decl.kind != xk.ENUM_ENTRY:
        return _read_call(node, accessors)
    access = node.parent
    outer = access.parent if access is not None else None
    target = outer.child_by_field_name("object") if outer is not None else None
    return (
        outer is not None
        and outer.type == "member_access_expression"
        and target is not None
        and target.id == access.id
        and _read_value(outer, accessors)
    )


#: What stops ``self``/``static``/``parent`` meaning the enclosing class: an
#: anonymous class, and a closure, whose scope ``Closure::bind``, ``bindTo``
#: and ``call`` can rebind (a ``static`` one included).
_SCOPE_BREAKS = frozenset({"object_creation_expression", "anonymous_function", "arrow_function"})


def _enclosing_class(node: Node) -> Node | None:
    """The named class-like whose body ``node`` is in. None inside an
    anonymous class or a closure (see :data:`_SCOPE_BREAKS`), or outside any
    class."""
    current = node.parent
    while current is not None:
        if current.type in _CLASS_LIKES:
            return current
        if current.type in _SCOPE_BREAKS:
            return None
        current = current.parent
    return None


def _is_trait(reader: _Reader, fqn: str) -> bool:
    return any(info.kind == "trait_declaration" for info in reader.index.by_fqn.get(fqn, ()))


def _fqn(decl: xk.KeyDeclaration) -> str:
    return _join(decl.module, [decl.owner or ""])


class _Reader:
    """One reader file: its sections, imports and names, and the checkout's
    class index, built only when a verdict needs it."""

    def __init__(self, root: Node, path: str, repo_dir: str):
        self.root = root
        self.path = path
        self.repo_dir = repo_dir
        self.sections = _sections(root)
        self.imports = _imports(root)
        self.names: dict[str, list[Node]] = defaultdict(list)
        self.texts: list[Node] = []
        for node in xk.walk(root):
            if node.type == "name":
                self.names[_text(node)].append(node)
            elif node.type in _TEXT_NODES or (
                # A Doctrine or Symfony annotation resolves `Keys::NAME`
                # through the file's imports at run time.
                node.type == "comment" and _text(node).startswith("/**")
            ):
                self.texts.append(node)
        self._index: _Index | None = None

    @property
    def index(self) -> _Index:
        if self._index is None:
            self._index = php_index(self.repo_dir)
        return self._index

    def resolve(self, scope: Node) -> str | None:
        return _resolve_class(self.sections, self.imports, scope)


def _judge_relative(reader: _Reader, scope: Node, decl: xk.KeyDeclaration) -> str | None:
    """``self::NAME``, ``static::NAME`` or ``parent::NAME``: skipped only when
    it surely names another class's constant; never proven."""
    keyword = _text(scope).lower()
    cls = _enclosing_class(scope)
    if cls is None or cls.type == "trait_declaration":
        return xk.UNSUPPORTED_FORM  # a trait's `self` is whichever class uses it
    name = cls.child_by_field_name("name")
    section = _section_at(reader.sections, cls.start_byte)
    if name is None or section is None:
        return xk.UNSUPPORTED_FORM
    here = _join(section.namespace, [_text(name)])
    owner = _fqn(decl)
    if keyword == "parent":
        parents = [
            reader.resolve(n)
            for clause in cls.named_children
            if clause.type == "base_clause"
            for n in clause.named_children
            if n.type in _CLASS_NAMES
        ]
        if len(parents) != 1 or parents[0] is None:
            return xk.UNSUPPORTED_FORM
        return None if reader.index.unrelated(parents[0], owner) else xk.UNSUPPORTED_FORM
    if keyword == "static" and any(
        reader.index.reaches(candidate, here) and reader.index.reaches(candidate, owner)
        for candidate in (owner, *reader.index.by_fqn)
    ):
        # `static` is whichever class the call was made on: one that extends
        # this class and reaches the owner (implements an owner interface,
        # or is the owner) reads its constant.
        return xk.UNSUPPORTED_FORM
    if decl.name in _constant_names(cls) or reader.index.unrelated(here, owner):
        return None
    return xk.UNSUPPORTED_FORM


def _in_closure(node: Node) -> bool:
    """Whether a closure stands between ``node`` and the class it is written in:
    ``Closure::bind`` can give it another ``self``."""
    current = node.parent
    while current is not None and current.type not in _CLASS_LIKES and current.type != "anonymous_class":
        if current.type in _SCOPE_BREAKS:
            return True
        current = current.parent
    return False


def _judge_through_trait(
    reader: _Reader, node: Node, scope: Node, decl: xk.KeyDeclaration, accessors: frozenset[str]
) -> xk.KeyReference | str | None:
    """``X::NAME`` against a constant declared in a trait: ours when every
    class ``X`` may be finds that declaration, not ours when none does."""
    from flag_cleanup import own_file_php

    if scope.type != "relative_scope":
        written = _segments(scope) if scope.type in _CLASS_NAMES else None
        if written is None or _text(scope) != _spelled(*written):
            return xk.UNSUPPORTED_FORM
        fqn = reader.resolve(scope)
        if fqn is None or fqn not in reader.index.by_fqn:
            return xk.IMPORT_UNRESOLVED
        if fqn == _fqn(decl):
            return xk.UNSUPPORTED_FORM  # an error in PHP
    elif _in_closure(scope):
        return xk.UNSUPPORTED_FORM
    owner = _fqn(decl)
    if reader.index.incomplete or len(reader.index.by_fqn.get(owner, ())) != 1:
        return xk.UNSUPPORTED_FORM
    classes = own_file_php._Classes(reader.root, reader.path, decl.name, reader.index)
    found = classes.candidates(scope, owner, False)
    if not found or any(None in each for each in found):
        return xk.UNSUPPORTED_FORM
    if not any(owner in each for each in found):
        return None
    if any(each != {owner} for each in found):
        return xk.UNSUPPORTED_FORM
    if not _read_call(node, accessors):
        return xk.NOT_A_READ
    return xk.KeyReference("", _text(scope), decl.name)


def _judge_member(
    reader: _Reader, node: Node, decl: xk.KeyDeclaration, accessors: frozenset[str]
) -> xk.KeyReference | str | None:
    scope = node.parent.named_children[0]
    if decl.kind == xk.CONSTANT and _is_trait(reader, _fqn(decl)):
        return _judge_through_trait(reader, node, scope, decl, accessors)
    if scope.type == "relative_scope":
        return _judge_relative(reader, scope, decl)
    written = _segments(scope) if scope.type in _CLASS_NAMES else None
    # The rule compares the scope's whole text, so it has to be spelled as
    # names and backslashes and nothing else.
    if written is None or _text(scope) != _spelled(*written):
        return xk.UNSUPPORTED_FORM  # `$x::NAME`, `(expr)::NAME`
    fqn = reader.resolve(scope)
    if fqn is None:
        return xk.IMPORT_UNRESOLVED
    owner = _fqn(decl)
    if fqn == owner:
        if decl.kind == xk.ENUM_ENTRY:
            return _entry_read(node, decl, accessors, _text(scope))
        if not _read_call(node, accessors):
            return xk.NOT_A_READ
        return xk.KeyReference("", _text(scope), decl.name)
    if reader.index.unrelated(fqn, owner):
        return None  # another repository class's own constant of the same name
    return xk.UNSUPPORTED_FORM if fqn in reader.index.by_fqn else xk.IMPORT_UNRESOLVED


def _const_target(imported: _Import) -> tuple[str, str]:
    """``(namespace, name)`` of a ``use const``: the namespace lowercased,
    the constant's own name as written."""
    *namespace, name = imported.target.split("\\")
    return _join("", namespace), name


def _judge_qualified_constant(reader: _Reader, qualified: Node, decl: xk.KeyDeclaration) -> str | None:
    """``\\Ns\\NAME``, ``Sub\\NAME`` or ``namespace\\NAME``: ours only when it
    resolves to the constant's namespace, and then refused, since no rule
    rewrites it. A qualified constant name has no global fallback."""
    written = _segments(qualified)
    section = _section_at(reader.sections, qualified.start_byte)
    if written is None or section is None:
        return xk.UNSUPPORTED_FORM
    kind, parts = written
    if kind == "fq":
        namespace = _join("", parts[:-1])
    elif kind == "rel":
        namespace = _join(section.namespace, parts[:-1])
    else:
        before, later = _bound(reader.imports, section, "class", parts[0], qualified.start_byte, fold=True)
        if later or len(before) > 1:
            return xk.IMPORT_UNRESOLVED
        if before:  # the first segment is an imported namespace
            namespace = _join("", [*before[0].target.split("\\"), *parts[1:-1]])
        else:
            namespace = _join(section.namespace, parts[:-1])
    return xk.UNSUPPORTED_FORM if namespace == decl.module else None


def _judge_constant(
    reader: _Reader, node: Node, decl: xk.KeyDeclaration, accessors: frozenset[str]
) -> xk.KeyReference | str | None:
    """A bare ``NAME`` against a namespace constant."""
    section = _section_at(reader.sections, node.start_byte)
    if section is None:
        return xk.UNSUPPORTED_FORM
    before, later = _bound(reader.imports, section, "const", decl.name, node.start_byte, fold=False)
    if later or len(before) > 1:
        return xk.IMPORT_UNRESOLVED
    if before:
        if _const_target(before[0]) != (decl.module, decl.name):
            return None  # another constant, imported under this name
    elif section.namespace != decl.module:
        # Unqualified, PHP tries `<section>\NAME` first and then the global
        # `NAME`: a global constant is reached only through that fallback,
        # which a `define()` anywhere can pre-empt.
        return xk.IMPORT_UNRESOLVED if decl.module == "" else None
    if not _read_call(node, accessors):
        return xk.NOT_A_READ
    return xk.KeyReference("", None, decl.name)


def _judge(
    reader: _Reader, node: Node, decl: xk.KeyDeclaration, accessors: frozenset[str]
) -> xk.KeyReference | str | None:
    """A proven read, a refusal reason, or None for a mention that is not ours."""
    position = _position(node)
    if decl.owner is not None:
        return _judge_member(reader, node, decl, accessors) if position == "member" else None
    if position == "qualified":
        return _judge_qualified_constant(reader, node.parent, decl)
    if position == "constant":
        return _judge_constant(reader, node, decl, accessors)
    return None


def _spelling(node: Node) -> tuple[str | None, str] | None:
    """What a reader rule would match a read here by: the scope's text and the
    name, or None and the name for a bare read."""
    position = _position(node)
    if position == "member":
        return _text(node.parent.named_children[0]), _text(node)
    if position == "constant":
        return None, _text(node)
    return None


def _vendored_mentions(
    reader: _Reader,
    path: str,
    source: str,
    declarations: tuple[xk.KeyDeclaration, ...],
    accessors: frozenset[str],
) -> list[xk.Refusal]:
    """A Composer ``vendor/`` file is never rewritten, and its classes are not
    in the index, so every class it names is unknown here. Only a mention that
    resolves to the owner itself, or text spelling the name and the owner's
    short name, refuses: PHP has no compile-time dependency graph, and a path
    repository copies application code into ``vendor/``."""
    refused: list[xk.Refusal] = []
    for decl in declarations:
        for node in reader.names.get(decl.name, ()):
            verdict = _judge(reader, node, decl, accessors)
            if isinstance(verdict, xk.KeyReference) or verdict == xk.NOT_A_READ:
                refused.append(xk.refusal(path, node, xk.UNSUPPORTED_FORM, source, decl.entry))
        owner = re.compile(xk.mention_pattern([decl.owner or decl.name]).pattern, re.IGNORECASE)
        token = xk.mention_pattern([decl.name])
        for node in reader.texts:
            if token.search(_text(node)) and owner.search(_text(node)):
                refused.append(xk.refusal(path, node, xk.UNSUPPORTED_FORM, source, decl.entry))
    return refused


def references(
    path: str,
    source: str,
    declarations: tuple[xk.KeyDeclaration, ...],
    accessors: frozenset[str],
    repo_dir: str,
) -> tuple[list[xk.KeyReference], list[xk.Refusal]]:
    from flag_cleanup import cross_file_php_features as features

    root = syntax._parse(source, "php")
    reader = _Reader(root, path, repo_dir)
    is_vendored = vendored(Path(path))
    classes = [d for d in declarations if d.kind == xk.FEATURE_CLASS]
    declarations = tuple(d for d in declarations if d.kind != xk.FEATURE_CLASS)
    reads: list[xk.KeyReference] = []
    refused: list[xk.Refusal] = []
    for decl in classes:
        found, kept = features.references(reader, path, source, decl, accessors, vendored=is_vendored)
        reads.extend(found)
        refused.extend(kept)
    if is_vendored:
        return [], refused + _vendored_mentions(reader, path, source, declarations, accessors)
    for decl in declarations:
        # Skipped mentions in read position, by the text a clone would match.
        skipped: list[tuple[Node, tuple[str | None, str]]] = []
        proven: set[tuple[str | None, str]] = set()
        for node in reader.names.get(decl.name, ()):
            verdict = _judge(reader, node, decl, accessors)
            spelling = _spelling(node)
            if verdict is None:
                if spelling is not None and _in_read_position(node, decl, accessors):
                    skipped.append((node, spelling))
                continue
            if isinstance(verdict, xk.KeyReference):
                reads.append(replace(verdict, path=path))
                proven.add(spelling)
            else:
                described = _written_mention(reader, node) if verdict == xk.NOT_A_READ else ""
                refused.append(replace(xk.refusal(path, node, verdict, source, decl.entry), described=described))
        # The reader rules match by TEXT across the whole file, not per
        # namespace section: a skipped read spelled like a proven one would be
        # folded with it.
        for node, spelling in skipped:
            if spelling in proven:
                refused.append(xk.refusal(path, node, xk.UNSUPPORTED_FORM, source, decl.entry))
        # `constant('Keys::NAME')`, `defined('NAME')`, a heredoc, a Blade echo:
        # the name reached through text, which no rule rewrites.
        token = xk.mention_pattern([decl.name])
        lines = source.splitlines()
        for node in reader.texts:
            text = _text(node)
            hit = token.search(text)
            if hit is not None:
                # At the mention's own line: a whole Blade view is one node.
                line = node.start_point[0] + text.count("\n", 0, hit.start())
                quoted = lines[line].strip() if line < len(lines) else ""
                refused.append(xk.Refusal(path, line + 1, xk.UNSUPPORTED_FORM, quoted, decl.entry))
        # Reads of `use const M\NAME as A` spell `A`, which no rule for NAME
        # matches; the import itself is the mention.
        if decl.owner is None:
            for imported in reader.imports:
                if (
                    imported.kind == "const"
                    and imported.alias != decl.name
                    and _const_target(imported) == (decl.module, decl.name)
                ):
                    refused.append(xk.refusal(path, imported.node, xk.UNSUPPORTED_FORM, source))
    if refused:
        return [], refused
    return reads, refused


#: Laravel Pennant's writes that state the flag's value for everyone.
_PENNANT_WRITES = frozenset(
    {"activate", "deactivate", "activateForEveryone", "deactivateForEveryone", "define"}
)


#: Pennant's route middleware, whose ``using(…)`` names flags.
_ROUTE_GATE = "laravel\\pennant\\middleware\\ensurefeaturesareactive"


def is_route_gate(call: Node, sections: list[_Section], imports: list[_Import]) -> bool:
    """Whether ``call`` is ``EnsureFeaturesAreActive::using(…)``."""
    if call.type != "scoped_call_expression":
        return False
    name, scope = call.child_by_field_name("name"), call.child_by_field_name("scope")
    return (
        name is not None
        and scope is not None
        and _text(name).lower() == "using"
        and scope.type in _CLASS_NAMES
        and _resolve_class(sections, imports, scope) == _ROUTE_GATE
    )


def written_key(reader: _Reader, value: Node) -> str:
    """``value``'s text when it is the key of a Pennant write standing as a
    statement or an arrow function's body, ``Feature::deactivate(Voucher::class);`` or, for one scope,
    ``Feature::for($user)->deactivate(Voucher::class);``, else ``""``.

    Such a write is no read, so it still keeps the declaration; in test code
    the test-double pass resolves it by this text, as it does a string key's.
    Only in a file with one namespace, where one spelling means one thing.

    So is the key of a route gate, for :mod:`flag_cleanup.php_route_gates`."""
    argument = value.parent
    if (
        len(reader.sections) == 1
        and argument is not None
        and argument.type == "argument"
        and argument.named_children[-1].id == value.id  # after its name, if it has one
        and is_route_gate(argument.parent.parent, reader.sections, reader.imports)
    ):
        return _text(value)
    if argument is not None and argument.type == "array_element_initializer" and len(argument.named_children) == 1:
        # One of several flags: `Feature::deactivate([Voucher::class, …]);`.
        argument = argument.parent.parent
    arguments = argument.parent if argument is not None and argument.type == "argument" else None
    call = arguments.parent if arguments is not None else None
    if (
        call is None
        or call.type not in ("scoped_call_expression", "member_call_expression")
        or arguments.named_children[0].id != argument.id
        or len(argument.named_children) != 1
        or call.parent is None
        or call.parent.type not in ("expression_statement", "arrow_function")
        or len(reader.sections) != 1
    ):
        return ""
    name, scope = call.child_by_field_name("name"), call
    while scope is not None and scope.type == "member_call_expression":
        scope = scope.child_by_field_name("object")
    scope = scope.child_by_field_name("scope") if scope is not None and scope.type == "scoped_call_expression" else None
    if scope is None or name is None or _text(name) not in _PENNANT_WRITES:
        return ""
    return _text(value) if _text(scope).rsplit("\\", 1)[-1] == "Feature" else ""


def _written_mention(reader: _Reader, node: Node) -> str:
    """:func:`written_key` for the constant or enum case ``node`` names."""
    value = node.parent if _position(node) == "member" else node
    outer = value.parent
    if outer is not None and outer.type == "member_access_expression":
        value = outer  # a backed enum's `Owner::NAME->value`
    return written_key(reader, value)


#: Static calls on a backed enum that reach its cases by value or as a list.
_DYNAMIC_CALLS = frozenset({"cases", "from", "tryfrom"})


def _owner_name(scope: Node | None) -> str | None:
    """The lowercased short name a class scope spells, or the enclosing
    enum's for ``self``/``static``."""
    if scope is None:
        return None
    if scope.type == "relative_scope":
        cls = _enclosing_class(scope)
        name = cls.child_by_field_name("name") if cls is not None else None
        if cls is None or cls.type != "enum_declaration" or name is None:
            return None
        return _text(name).lower()
    written = _segments(scope) if scope.type in _CLASS_NAMES else None
    return written[1][-1].lower() if written is not None else None


def enum_dynamic_uses(
    path: str, source: str, entries: tuple[xk.KeyDeclaration, ...], repo_dir: str
) -> list[xk.Refusal]:
    """``Flags::cases()``, ``Flags::from(...)``, ``Flags::tryFrom(...)``,
    ``Flags::{$expr}`` and ``Flags::class`` in ``path``, qualified or not, and
    ``self::cases()`` (or ``from``/``tryFrom``) inside the enum itself.

    Matched on the owner's short name, case-insensitively, without proving
    which class it means: a note only asks a reviewer to look, so
    over-reporting costs a line and under-reporting costs a missed read.
    """
    root = syntax._parse(source, "php")
    by_owner: dict[str, list[xk.KeyDeclaration]] = defaultdict(list)
    for decl in entries:
        if decl.owner is not None:
            by_owner[decl.owner].append(decl)
    notes: list[xk.Refusal] = []
    for node in xk.walk(root):
        owner: str | None = None
        if node.type == "scoped_call_expression":
            name = node.child_by_field_name("name")
            if name is not None and _text(name).lower() in _DYNAMIC_CALLS:
                owner = _owner_name(node.child_by_field_name("scope"))
        elif node.type == "class_constant_access_expression" and len(node.named_children) == 2:
            scope, member = node.named_children
            if member.named_children or _text(member).lower() == "class":
                owner = _owner_name(scope)
        elif node.type in ("string", "encapsed_string"):
            # The enum's name as a string (`$cls = 'App\Flags'; $cls::from(...)`,
            # `class_alias(...)`, `new ReflectionEnum(...)`) hands it on like
            # `Flags::class` does.
            named = (_literal(node) or "").lower()
            for decl in entries:
                if decl.owner is not None and named == _fqn(decl):
                    notes.append(xk.refusal(path, node, xk.ENUM_DYNAMIC, source, decl.entry))
        for decl in by_owner.get(owner or "", ()):
            notes.append(xk.refusal(path, node, xk.ENUM_DYNAMIC, source, decl.entry))
    return sorted(set(notes), key=lambda n: (n.line, n.entry))


# --- a class reached whole --------------------------------------------------------

#: A class name as a string spells it, lowercased: names and backslashes.
_CLASS_TEXT = re.compile(r"[a-z_\x80-￿][a-z0-9_\x80-￿]*(?:\\[a-z_\x80-￿][a-z0-9_\x80-￿]*)*")


#: The string-like nodes, and the child holding the body where it is not the node.
_STRINGS = {"string": None, "encapsed_string": None, "heredoc": "heredoc_body", "nowdoc": "nowdoc_body"}
#: The children of a string body that are its static text.
_STATIC = frozenset({"string_content", "escape_sequence", "nowdoc_string"})
#: A double-quoted or heredoc escape: one character, octal, hex or a code point.
_ESCAPE = re.compile(r'\\(?:([nrtvef\\$"])|([0-7]{1,3})|x([0-9A-Fa-f]{1,2})|u\{([0-9A-Fa-f]+)\})')
#: An escape that can stand for a letter of a name.
_NUMERIC_ESCAPE = re.compile(r"\\(?:[0-7]|x[0-9A-Fa-f]|u\{)")
_SIMPLE = {"n": b"\n", "r": b"\r", "t": b"\t", "v": b"\v", "e": b"\x1b", "f": b"\f", "\\": b"\\", "$": b"$", '"': b'"'}


def _unescaped(raw: str, quoted: bool) -> str:
    """``raw`` with PHP's double-quoted escapes decoded, as the run-time
    string's bytes read as UTF-8. ``\\"`` is an escape only in a quoted
    string, not in a heredoc."""
    out = bytearray()
    at = 0
    for hit in _ESCAPE.finditer(raw):
        simple, octal, hexa, point = hit.groups()
        out += raw[at:hit.start()].encode("utf-8", "surrogatepass")
        at = hit.end()
        if simple is not None:
            out += _SIMPLE[simple] if quoted or simple != '"' else hit.group().encode()
        elif octal is not None:
            out.append(int(octal, 8) & 0xFF)
        elif hexa is not None:
            out.append(int(hexa, 16))
        elif int(point, 16) <= 0x10FFFF:
            out += chr(int(point, 16)).encode("utf-8", "surrogatepass")
        else:
            out += hit.group().encode()  # a compile error in PHP; kept as written
    out += raw[at:].encode("utf-8", "surrogatepass")
    return out.decode("utf-8", "replace")


def _string_text(node: Node) -> tuple[str, bool] | None:
    """A string's run-time text, without a leading backslash, and whether
    that is all of it: an interpolated string or heredoc gives its text up to
    the first interpolation. A heredoc or nowdoc is stripped of the
    whitespace around it, its closing marker's indentation included. None for
    anything that is not a string.

    The static text is decoded from the source, not from the grammar's
    ``escape_sequence`` children: a heredoc's ``\\\\`` arrives as plain
    ``string_content``. A ``b`` prefix (``b'...'``) is outside the body."""
    if node.type not in _STRINGS:
        return None
    body = node
    if _STRINGS[node.type] is not None:
        body = next((c for c in node.named_children if c.type == _STRINGS[node.type]), None)
        if body is None:
            return "", True  # an empty heredoc
    start = end = None
    whole = True
    for child in body.children:
        if child.type in _STATIC:
            start = child.start_byte if start is None else start
            end = child.end_byte
        elif child.type not in ('"', "'"):
            whole = False
            break
    raw = "" if start is None else body.text[start - body.start_byte : end - body.start_byte].decode()
    if node.type == "string":
        text = re.sub(r"\\([\\'])", r"\1", raw)
    elif node.type == "nowdoc":
        text = raw
    else:
        text = _unescaped(raw, node.type == "encapsed_string")
    if node.type in ("heredoc", "nowdoc"):
        text = text.strip() if whole else text.lstrip()
    return text.lstrip("\\"), whole


def _lexical_class(node: Node) -> Node | None:
    """The class-like (or anonymous class) whose body ``node`` is in, through
    closures: their ``self`` is still the class they are written in."""
    current = node.parent
    while current is not None:
        if current.type in _CLASS_LIKES or current.type == "anonymous_class":
            return current
        current = current.parent
    return None


#: Functions that can read a constant, or anything of a class, by its name.
_BY_NAME_CALL = re.compile(
    r"constant|defined|get_\w+|class_\w+|is_a|is_subclass_of|\w+_exists|call_user_func(?:_array)?", re.IGNORECASE
)


def _only_named(node: Node) -> bool:
    """Whether ``Owner::class`` at ``node`` stands where nothing around it, up
    to its statement, builds a name from it or reflects over the class: no
    concatenation, no fetch from it, no argument of ``constant()`` or of a
    reflection class or function. Nor is it held in a variable, which may."""
    current = node.parent
    if current is not None and current.type == "assignment_expression":
        return False
    while current is not None and not current.type.endswith(("_statement", "_declaration", "declaration_list")):
        if current.type == "binary_expression" and any(c.type == "." for c in current.children):
            return False
        if current.type in ("class_constant_access_expression", "encapsed_string", "heredoc"):
            return False
        if current.type == "augmented_assignment_expression":
            return False
        if current.type == "function_call_expression":
            written = _segments(current.child_by_field_name("function"))
            if written is None or _BY_NAME_CALL.fullmatch(written[1][-1]):
                return False
        if current.type in ("object_creation_expression", "scoped_call_expression"):
            named = current.child_by_field_name("scope") or next(iter(current.named_children), None)
            if named is not None and "reflection" in _text(named).lower():
                return False
        current = current.parent
    return True


def constant_escapes(
    path: str, source: str, constants: tuple[xk.KeyDeclaration, ...], repo_dir: str
) -> list[tuple[str, xk.Refusal]]:
    """``(declaring file, refusal)`` at each place in ``path`` that takes the
    class owning one of ``constants`` as a whole, from which any of its
    constants can be read by a computed name.

    A class is taken whole by ``Owner::class``, a dynamic fetch
    (``Owner::{$n}``), or a string naming it (``'App\\Flags\\Keys'``, or
    ``'App\\Flags\\Keys::'`` to be completed at run time): reflection,
    ``constant()`` and ``$cls::{$n}`` all start from one. So is a class that
    inherits the constants, a subclass or an implementer, through its name or
    its own scope (``static::class``, ``$this::class``, ``__CLASS__``,
    ``get_called_class()``, ``get_class($this)``, ``get_parent_class()``,
    ``static::{$n}`` or ``'static::'``). ``static``, ``$this`` and a trait's ``self`` count for every
    class that may stand for them. Only an inheritance the class index proves
    counts: one through a class outside it is not followed.

    A string counts when it is the class's qualified name, or a name in the
    global namespace written with a capital (``'keys'`` is an array key far
    more often than a class), or the class and ``::`` with anything but one of
    its constants' whole names after it (``'Keys::NEW_' . $x``). A string
    spelling the whole name of the key constant is ``references``' to refuse.

    A namespace constant has no class to take, and is reached by a name built
    from its namespace instead: a string that is a proper prefix of its
    qualified name and holds a backslash (``'App\\Flags\\' . $n``,
    ``"App\\Flags\\$n"``, ``'App\\' . $a``, ``'App\\Flags\\NEW_' . $x``),
    ``__NAMESPACE__`` in that namespace, and ``get_defined_constants()``,
    which lists every user constant. That last one keeps every owner-less
    constant offered, so in the in-file-only check, where each arrives without
    its owner, it keeps a class constant too.

    Inline HTML, where a Blade view's code lives
    (``{{ constant(\\Ns\\Owner::class . '::' . $n) }}``), is matched by text
    (:func:`_text_fetches`).
    """
    owners: dict[str, set[str]] = defaultdict(set)
    #: Qualified name, lowercased, of each namespace (or global) constant.
    spaces: dict[str, set[str]] = defaultdict(set)
    namespaces: dict[str, set[str]] = defaultdict(set)
    for decl in constants:
        if decl.kind != xk.CONSTANT:
            continue
        if decl.owner is not None:
            owners[_fqn(decl)].add(decl.path)
        else:
            spaces[_join(decl.module, [decl.name])].add(decl.path)
            namespaces[decl.module.lower()].add(decl.path)
    if not owners and not spaces:
        return []
    root = syntax._parse(source, "php")
    sections, imports = _sections(root), _imports(root)
    built: list[_Index] = []

    def index() -> _Index:
        if not built:
            built.append(php_index(repo_dir))
        return built[0]

    def reaching(fqn: str | None) -> set[str]:
        """The declaring files whose owner the class ``fqn`` is or inherits from."""
        if fqn is None:
            return set()
        held = set(owners.get(fqn, ()))
        if fqn in index().by_fqn:
            for owner, paths in owners.items():
                if owner != fqn and index().inherits(fqn, owner):
                    held |= paths
        return held

    heirs: dict[str, set[str]] = {}
    relatives: dict[tuple[int, str], set[str]] = {}

    def relative(node: Node, keyword: str) -> set[str]:
        """What ``self``, ``static`` or ``parent`` at ``node`` may reach."""
        cls = _lexical_class(node)
        if cls is None:
            return set()
        if (cls.id, keyword) not in relatives:
            relatives[(cls.id, keyword)] = _relative(cls, keyword)
        return relatives[(cls.id, keyword)]

    def _relative(cls: Node, keyword: str) -> set[str]:
        if cls.type == "anonymous_class" or keyword == "parent":
            # An anonymous class has no name to reach it by but its parents'.
            parents = [
                _resolve_class(sections, imports, n)
                for clause in cls.named_children
                if clause.type in ("base_clause", "class_interface_clause")
                and (cls.type == "anonymous_class" or clause.type == "base_clause")
                for n in clause.named_children
                if n.type in _CLASS_NAMES
            ]
            return set().union(*(reaching(p) for p in parents))
        name = cls.child_by_field_name("name")
        section = _section_at(sections, cls.start_byte)
        if name is None or section is None:
            return set()
        here = _join(section.namespace, [_text(name)])
        held = reaching(here)
        if keyword == "static" or cls.type == "trait_declaration":
            # Whichever class the call was made on, or uses the trait.
            if here not in heirs:
                heirs[here] = set().union(
                    *(
                        reaching(candidate)
                        for candidate in index().by_fqn
                        if candidate != here and index().inherits(candidate, here)
                    )
                )
            held |= heirs[here]
        return held

    def instance_of(created: Node | None) -> set[str]:
        """What an instance of the class ``created`` names may reach."""
        if created is None:
            return set()
        keyword = _text(created).lower()
        if created.type == "name" and keyword in ("self", "static", "parent"):
            return relative(created, keyword)
        if created.type in _CLASS_NAMES:
            return reaching(_resolve_class(sections, imports, created))
        return set()

    def known(fqn: str) -> set[str]:
        """The constant names the class ``fqn`` and the owners hold."""
        names = {n for info in index().by_fqn.get(fqn, ()) for n in info.constants}
        for owner in owners:
            names |= {n for info in index().by_fqn.get(owner, ()) for n in info.constants}
        return names

    traits: list[set[str]] = []

    def by_instance(held: set[str]) -> set[str]:
        """``held`` without the constants declared in a trait. An instance, or
        a type receiving one, reaches a constant only by a name built at run
        time (``$k::{$n}``). Traits are mixed into services, which every
        constructor names: counting them would keep nearly every such constant."""
        if held and not traits:
            index_ = index().by_fqn
            traits.append(
                {
                    p
                    for owner, paths in owners.items()
                    if any(info.kind == "trait_declaration" for info in index_.get(owner, ()))
                    for p in paths
                }
            )
        return held - traits[0] if held else held

    found: set[tuple[str, xk.Refusal]] = set()
    # Inline HTML, a Blade view's text included, is no PHP this grammar reads.
    inline: list[tuple[str, int]] = []
    for node in xk.walk(root):
        held: set[str] = set()
        named = False
        if node.type == "text":
            inline.append((_text(node), node.start_point[0]))
        elif node.type == "class_constant_access_expression" and len(node.named_children) == 2:
            scope, member = node.named_children
            if member.named_children or _text(member).lower() == "class":
                if scope.type == "relative_scope":
                    held = relative(scope, _text(scope).lower())
                elif scope.type == "variable_name" and _text(scope) == "$this":
                    held = relative(scope, "static")
                elif scope.type in _CLASS_NAMES:
                    held = reaching(_resolve_class(sections, imports, scope))
                    named = bool(held) and _text(member).lower() == "class" and _only_named(node)
        elif node.type in _STRINGS:
            text = _string_text(node)
            written, whole = text if text is not None else ("", True)
            spelled, separator, rest = written.partition("::")
            head = spelled.lower()
            relative_head = head in ("self", "static", "parent")
            if not owners or not _CLASS_TEXT.fullmatch(head):
                pass
            elif separator:
                # `Keys::` with the rest built at run time; `Keys::OTHER` reads OTHER.
                held = relative(node, head) if relative_head else reaching(head)
                if held and whole and rest and rest in known(head):
                    held = set()
            elif whole and not relative_head and ("\\" in head or spelled[:1].isupper()):
                held = reaching(head)
            prefix = written.lower()
            if "\\" in prefix:
                # Completed at run time into a namespace constant's name.
                for full, paths in spaces.items():
                    if full != prefix and full.startswith(prefix):
                        held = held | paths
        elif node.type == "name" and _text(node).upper() == "__CLASS__" and _position(node) == "constant":
            held = relative(node, "self")
        elif node.type == "name" and _text(node).upper() == "__NAMESPACE__" and _position(node) == "constant":
            section = _section_at(sections, node.start_byte)
            held = set(namespaces.get(section.namespace, ())) if section is not None else set()
        elif node.type == "function_call_expression":
            written = _segments(node.child_by_field_name("function"))
            callee = written[1][-1].lower() if written is not None and len(written[1]) == 1 else ""
            arguments = _arguments(node)
            if callee == "get_called_class" or (
                callee == "get_class" and len(arguments) == 1 and arguments[0] is not None
                and _text(arguments[0]) == "$this"
            ):
                held = relative(node, "static")
            elif callee == "get_defined_constants":
                held = set().union(*spaces.values()) if spaces else set()
            elif callee == "get_class" and not arguments:
                held = relative(node, "self")
            elif callee == "get_parent_class" and not arguments:
                held = relative(node, "parent")
            elif (
                callee == "get_parent_class" and len(arguments) == 1 and arguments[0] is not None
                and _text(arguments[0]) == "$this"
            ):
                # The run-time class's parent: an ancestor of it, or this class's own.
                held = relative(node, "static") | relative(node, "parent")
        elif node.type in ("object_creation_expression", "named_type"):
            # An instance: `new Keys()`, `new static()`, or a type receiving one.
            held = by_instance(instance_of(next(iter(node.named_children), None)))
        elif node.type == "variable_name" and _text(node) == "$this" and not _used_in_place(node):
            # The instance handed on: `register($this)`, `return $this`.
            held = by_instance(relative(node, "static"))
        for holder in held:
            refusal = xk.refusal(path, node, xk.UNSUPPORTED_FORM, source)
            found.add((holder, replace(refusal, names_class_of=holder) if named else refusal))
    found |= _text_fetches(path, source, inline, owners, index)
    return sorted(found, key=lambda hit: (hit[0], hit[1].line, hit[1].text))


#: A class name in text, as written: qualified or not, with the backslashes in
#: runs, since a quoted string doubles them (Twig's ``'App\\\\Flags\\\\Keys'``).
_TEXT_CLASS = r"(?:[^\W\d]\w*\\+)*[^\W\d]\w*"
#: A class named in text, ending in ``::``.
_TEXT_FETCH = re.compile(r"(?<![\w\\$])\\*(%s)\s*::\s*" % _TEXT_CLASS)
#: A quoted string that is a class name and nothing else (``'App\\Flags\\Keys'``).
_TEXT_QUOTED = re.compile(r"""(['"])\\*(%s)\1""" % _TEXT_CLASS)
#: An import naming a class under another name: PHP's ``use Ns\Owner as K``
#: (in a Blade ``@php`` block) and Blade's ``@use('Ns\Owner', 'K')``.
_TEXT_ALIAS = re.compile(
    r"""\buse\s+\\?(%s)\s+as\s+([^\W\d]\w*)|@use\s*\(\s*['"]\\*(%s)['"]\s*,\s*['"]([^\W\d]\w*)['"]"""
    % (_TEXT_CLASS, _TEXT_CLASS),
    re.IGNORECASE,
)
#: Blade's ``@use(`` in front of a quoted class name: an import, not a use.
_TEXT_IMPORT = re.compile(r"@use\s*\(\s*$", re.IGNORECASE)
_MEMBER = re.compile(r"[^\W\d]\w*")
_CALL = re.compile(r"\s*\(")
#: After a whole name, a string closed and joined to more: Twig's ``~``, PHP's ``.``.
_JOINED = re.compile(r"""['"]\s*(?:~|\.(?!\.))""")


def _text_name(written: str) -> str:
    """A class name as text spells it, lowercased, backslash runs collapsed."""
    return re.sub(r"\\+", r"\\", written).lower()


def _text_fetches(
    path: str,
    source: str,
    chunks: list[tuple[str, int]],
    owners: dict[str, set[str]],
    index,
) -> set[tuple[str, xk.Refusal]]:
    """``(declaring file, refusal)`` at each place in ``chunks`` (text and the
    line it starts on, 0-based) where a class owning one of the constants, or
    one proven to inherit them, is taken whole: ``Owner::class``,
    ``Owner::{...}``, ``Owner::`` followed by anything but one of the
    constants' whole names, a static property (``Owner::$x``, outside a
    double-quoted string) or a method call (``Owner::all()``), or a quoted
    string that is the class's qualified name (``'Ns\\\\Owner' ~ '::' ~ name``,
    ``new ReflectionClass('Ns\\Owner')``), or a global class's name written with
    a capital. ``constant('Ns\\\\Owner::' ~ name)`` in Twig builds the name at
    run time.

    Matched by text, never parsed: a template is never rewritten, so a wrong
    guess keeps one constant and names the line. A qualified name before
    ``::`` counts when it is, or ends with, the class's qualified name; a bare
    one by its short name, in any case, or by an alias an import in the text
    gives it.
    """
    if not owners:
        return set()
    state: dict[str, object] = {}

    def setup() -> tuple[dict[str, set[str]], set[str]]:
        if not state:
            built = index()
            reach: dict[str, set[str]] = {owner: set(paths) for owner, paths in owners.items()}
            for fqn in built.by_fqn:
                for owner, paths in owners.items():
                    if fqn != owner and built.inherits(fqn, owner):
                        reach.setdefault(fqn, set()).update(paths)
            state["reach"] = reach
            state["known"] = {
                n for fqn in reach for info in built.by_fqn.get(fqn, ()) for n in info.constants
            }
        return state["reach"], state["known"]

    shorts = {fqn.rsplit("\\", 1)[-1] for fqn in owners}

    def held_by(name: str, aliases: dict[str, set[str]]) -> set[str]:
        reach, _known = setup()
        held = set(aliases.get(name, ()))
        for fqn, paths in reach.items():
            if fqn == name or fqn.endswith("\\" + name) or (
                "\\" not in name and fqn.rsplit("\\", 1)[-1] == name
            ):
                held |= paths
        return held

    def exactly(name: str, written: str) -> set[str]:
        """The class a quoted string names whole: a qualified name, or a
        global one with a capital (``'keys'`` is an array key)."""
        reach, _known = setup()
        if "\\" not in name and not written.lstrip("\\")[:1].isupper():
            return set()
        return set(reach.get(name.lstrip("\\"), ()))

    lines = source.split("\n")
    found: set[tuple[str, xk.Refusal]] = set()

    def refuse(held: set[str], text: str, first: int, at: int) -> None:
        line = first + text.count("\n", 0, at)
        quoted = lines[line].strip() if line < len(lines) else ""
        for holder in held:
            found.add((holder, xk.Refusal(path, line + 1, xk.UNSUPPORTED_FORM, quoted)))

    for text, first in chunks:
        if "::" not in text and "\\" not in text and not any(s in text.lower() for s in shorts):
            continue
        aliases: dict[str, set[str]] = defaultdict(set)
        for hit in _TEXT_ALIAS.finditer(text):
            target = _text_name(hit.group(1) or hit.group(3)).lstrip("\\")
            alias = (hit.group(2) or hit.group(4)).lower()
            held = held_by(target, {}) if "\\" in target else set(setup()[0].get(target, ()))
            if held:
                aliases[alias] |= held
        for hit in _TEXT_QUOTED.finditer(text):
            if _TEXT_IMPORT.search(text, max(0, hit.start() - 40), hit.start()):
                continue  # `@use('Ns\Owner')` imports it, as `use Ns\Owner;` does
            held = exactly(_text_name(hit.group(2)), hit.group(2))
            if held:
                refuse(held, text, first, hit.start())
        for hit in _TEXT_FETCH.finditer(text):
            name = _text_name(hit.group(1))
            held = held_by(name, aliases)
            if not held:
                continue
            at = hit.end()
            if text.startswith("$", at):
                # `"Ns\\Owner::$name"` interpolates; `Owner::$x` outside a
                # double-quoted string is a static property.
                opened = text.rfind("\n", 0, hit.start()) + 1
                if text.count('"', opened, hit.start()) % 2 == 0:
                    continue
            member = _MEMBER.match(text, at)
            if member is not None and member.group().lower() != "class":
                if _CALL.match(text, member.end()):
                    continue  # a static method call
                if member.group() in setup()[1] and not _JOINED.match(text, member.end()):
                    continue  # that constant alone: a reader's to judge
            refuse(held, text, first, hit.start())
    return found


def template_escapes(
    path: str, source: str, constants: tuple[xk.KeyDeclaration, ...], repo_dir: str
) -> list[tuple[str, xk.Refusal]]:
    """:func:`constant_escapes` for a file this tool does not parse (a Twig,
    Latte or Smarty template), by its text alone (:func:`_text_fetches`)."""
    owners: dict[str, set[str]] = defaultdict(set)
    for decl in constants:
        if decl.kind == xk.CONSTANT and decl.owner is not None:
            owners[_fqn(decl)].add(decl.path)
    found = _text_fetches(path, source, [(source, 0)], owners, lambda: php_index(repo_dir))
    return sorted(found, key=lambda hit: (hit[0], hit[1].line, hit[1].text))


def _used_in_place(this: Node) -> bool:
    """Whether ``$this`` is only the object of a member access or the scope
    of a static one (``$this->x``, ``$this->f()``, ``$this::NAME``), which
    hands the instance to nothing."""
    parent = this.parent
    if parent is None:
        return False
    for field in ("object", "scope"):
        held = parent.child_by_field_name(field)
        if held is not None and held.id == this.id:
            return True
    return parent.type == "class_constant_access_expression" and parent.named_children[0].id == this.id


def constant_module_pattern(constants: tuple[xk.KeyDeclaration, ...], repo_dir: str) -> re.Pattern[str]:
    """The short name, in any case, of every repository class that can take a
    class owning one of ``constants`` whole: the owner, every class that
    inherits from it, and every ancestor of one of those (whose ``static`` may
    be it). A file spelling none of them cannot name such a class. For a
    namespace constant, its namespace's first segment, ``__NAMESPACE__`` and
    ``get_defined_constants``."""
    index = php_index(repo_dir)
    owners = {_fqn(d) for d in constants if d.kind == xk.CONSTANT and d.owner is not None}
    heirs = owners | {fqn for fqn in index.by_fqn if any(index.inherits(fqn, o) for o in owners)}
    related = set(heirs)
    pending = list(heirs)
    while pending:
        for info in index.by_fqn.get(pending.pop(), ()):
            for parent in info.parents:
                if parent is not None and parent in index.by_fqn and parent not in related:
                    related.add(parent)
                    pending.append(parent)
    names = {fqn.rsplit("\\", 1)[-1] for fqn in related}
    # A namespace constant's name is built from its namespace, whose first
    # segment a prefix holding a backslash spells; or from `__NAMESPACE__`,
    # or listed by `get_defined_constants()`.
    loose = [d for d in constants if d.kind == xk.CONSTANT and d.owner is None]
    if loose:
        names |= {d.module.split("\\", 1)[0] for d in loose if d.module} | {"__NAMESPACE__", "get_defined_constants"}
    # Or a numeric escape, which can spell any of them (`"\x4Beys"`):
    # :func:`constant_escapes` decodes it.
    return re.compile(f"(?i:{xk.mention_pattern(names).pattern})|{_NUMERIC_ESCAPE.pattern}")


def enclosed_readers(constants: tuple[xk.KeyDeclaration, ...], repo_dir: str) -> frozenset[str] | None:
    """Every file with a class-like whose body may read one of ``constants``,
    each a trait's private one: the trait, whatever uses it through any chain,
    and the other traits those use. A class using a trait that may be an alias
    of one, or a file that did not parse whole and spells one of the names,
    may be on the way. None when a file could not be read at all.

    A class taken whole outside them (``Keys::class``) is not looked for, as
    for a class's own private constant."""
    index = php_index(repo_dir)
    if index.unreadable:
        return None

    def traits(info: _ClassInfo) -> list[str | None]:
        return [parent for role, parent, _simple in info.links if role == "uses"]

    users: dict[str, list[tuple[_ClassInfo, str]]] = defaultdict(list)
    pending: list[tuple[_ClassInfo, str]] = []
    for info, path in index.placed:
        for trait in traits(info):
            if trait is None or trait in index.aliases or (index.any_alias and trait not in index.by_fqn):
                pending.append((info, path))  # it may be one of them under another name
            else:
                users[trait].append((info, path))
    declared_in: dict[str, set[str]] = defaultdict(set)
    for info, path in index.placed:
        if info.fqn:
            declared_in[info.fqn].add(path)
    found = {d.path for d in constants}
    seen: set[str] = set()
    beside: set[str] = set()

    def follow(fqn: str) -> None:
        if fqn not in seen:
            seen.add(fqn)
            found.update(declared_in.get(fqn, ()))
            pending.extend(users.get(fqn, ()))

    for decl in constants:
        follow(_fqn(decl))
    while True:
        while pending:
            info, path = pending.pop()
            found.add(path)
            beside.update(t for t in traits(info) if t is not None)
            if info.fqn:
                follow(info.fqn)
        names = {fqn.rsplit("\\", 1)[-1] for fqn in seen | beside}
        for path, declared, words in index.broken:
            if path not in found and not names.isdisjoint(words):
                found.add(path)
                for fqn in (f for f in {*index.by_fqn, *users} if f.rsplit("\\", 1)[-1] in declared):
                    follow(fqn)
        if not pending:
            break
    # The other traits those use run in them too, but what else uses one does not.
    walked: set[str] = set()
    while beside:
        fqn = beside.pop()
        walked.add(fqn)
        found.update(declared_in.get(fqn, ()))
        beside.update(t for i in index.by_fqn.get(fqn, ()) for t in traits(i) if t is not None and t not in walked)
    return frozenset(found)


xk.register(
    "php",
    xk.Profile(
        language_family=frozenset({"php"}),
        declarations=declarations,
        references=references,
        declared_names=declared_names,
        declared_classifiers=declared_classifiers,
        classifier_line=classifier_line,
        reaches=frozenset({"php_guest"}),
        entry_findings=entry_findings,
        enum_dynamic_uses=enum_dynamic_uses,
        # A class can be taken whole (`Keys::class`, `Keys::{$n}`, its name in
        # a string): reflection reaches every constant without spelling one.
        constant_escapes=constant_escapes,
        constant_module_pattern=constant_module_pattern,
        escapes_match_module_pattern=True,
        enclosed_readers=enclosed_readers,
    ),
)
