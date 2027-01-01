"""TypeScript, TSX and JavaScript profile for cross-file key constants.

A declaration is a module-level ``const NAME = "<key>"`` (Gate 2's own reading
of a key constant) that another file can import, as decided by
:mod:`flag_cleanup.key_const_visibility`. Its module is the declaring file's
absolute path. Whether the declaring file may then lose it is not this
profile's question: a declaration exported any way other than ``export const``
(``export { K as X }``, ``export default K``, ``module.exports = ...``) is a
non-read reference in its own file, and the in-file check keeps it.

A member of an ``export enum`` holding the key as a plain string is an entry
(``Flags.EnableX``), read through a named import or destructured require of
the enum, or through a namespace of its file (``ns.Flags.EnableX``). An entry
is never deleted; a mention of it that is not a proven read is refused with
the entry named. The enum itself is a value that reaches every entry, so
every use of its file and of the enum, in any file, must be one
:func:`enum_escapes` follows. Any other refuses every entry of the enum.

A property of a top-level ``export const Flags = { EnableX: "<key>" } as
const`` is an entry the same way, and everything said of an enum holds for
the object. So is one written ``{ EnableX: "<key>" as const }``: the
property's own ``as const`` types it as the key, as the object's does. Only
``as const`` qualifies, on the object or the property, and only an object of
plain ``name: value`` pairs whose names are all known: a spread, a computed
key, a shorthand, a method or an accessor can supply or replace a property
unseen, and so can a second pair of the same name. A property of an exported
object with neither, whose value is the key, is refused by name.

A mention in another file is proven only when that file can mean nothing else:

* ``NAME`` or an alias of it -- bound by ``import { NAME }``,
  ``import { NAME as X }`` or ``const { NAME } = require(...)`` whose
  specifier resolves to the declaring file, at the top level of the file, and
  bound NOWHERE else in the
  file: not by a variable, a destructuring, a parameter of any function, arrow
  or method, a catch clause, a class, function, enum or namespace name, an
  enum member, an assignment, or a second import of any kind (an imported
  ``require`` included, which also stops the require route);
* ``ns.NAME`` -- ``ns`` bound exactly once, by ``import * as ns`` or
  ``const ns = require(...)`` resolving to the declaring file, and used
  nowhere except as ``ns.<member>``: a namespace object that escapes (passed
  along, enumerated, destructured, indexed) can reach the constant unseen.

Only the call shapes the reader rules in ``rules/ts_xconst.toml`` rewrite are
reads, and those are the shapes the shipped seeds fold: the first argument of a
non-optional ``boolVariation(...)``, ``useFeatureFlag(...)`` or
``useBooleanFlagValue(...)`` call, bare or as
a method, of ``await getBooleanValue(...)``, or of a configured accessor.

A bare name that the file binds only itself -- a local, a parameter, its own
``export const`` -- or imports by name from another module that declares that
name itself is another constant sharing the name, and is skipped without a
refusal. The check is file-wide, not scope-aware: a mention free where it
stands is skipped as well while the file binds the name somewhere, which is
safe because a free name can only be a global and an export never is. A
destructuring, a name bound nowhere in the file, or an import from a module
that may re-export ours is refused.

Everything else that names the constant is refused, and one refusal drops the
whole file's reads: a type-only import (never a read, never a binding of a
value), a renaming require destructure (``const { NAME: X } = require(...)``:
the fold removes the read but nothing removes ``NAME:`` from the pattern), a
default import, a re-export through a barrel (``export ... from``),
an import that resolves elsewhere or nowhere, an import left with no read to
remove (it would name a deleted export), a qualifier this profile cannot
prove, an alias of the constant (``import K = m.NAME``: no read through ``K``
is judged), the name inside a string (a dynamic member lookup), a ``with``
statement, an enum member whose name cannot be read (an escape in it, or a
computed name other than a plain string), any mention inside a TS
``namespace``/``module`` block (declaration
merging can supply the name from another file), and a file whose parse has
errors.

Specifiers resolve as the TypeScript compiler resolves them for relative paths
and for ``paths`` in the nearest ``tsconfig.json``/``jsconfig.json``, written
there or inherited through a relative ``extends``. Where the compiler and a
runtime could disagree -- two candidate files, a React Native platform file or
a ``.json`` beside the specifier or the answer (``keys.ios.ts`` beside
``keys/index.ts``, ``keys.json``), a directory with its own ``package.json``, a
config that extends a package or cannot otherwise be read for certain -- the
specifier does not resolve, and the mention is refused. A bare package specifier never
resolves to a file in the repository.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TypeVar

from tree_sitter import Node

from flag_cleanup import cross_file_keys as xk
from flag_cleanup import key_const, key_const_visibility, rule_synthesis, source_bytes, source_index, ts_barrels, ts_defaults_tables, ts_enum_spread, ts_enum_types, ts_flag_maps, ts_key_names, ts_saga_calls, ts_syntax

#: Callees whose FIRST argument the reader rules rewrite. `getBooleanValue`
#: only when awaited: the bare call is a `Promise<boolean>`, exactly as in
#: `ts.toml` and `key_const._ts_is_removable_read`.
_READ_CALLEES = frozenset({"boolVariation", "useFeatureFlag", "useBooleanFlagValue", "getBooleanValue"})
_AWAITED_ONLY_CALLEES = frozenset({"getBooleanValue"})

#: What the compiler tries for an extensionless specifier, in its order.
_PLAIN_EXTENSIONS = (
    ".ts", ".tsx", ".d.ts", ".mts", ".cts", ".d.mts", ".d.cts",
    ".js", ".jsx", ".mjs", ".cjs",
)
#: :data:`_PLAIN_EXTENSIONS` by last suffix, as a listing compares them
#: (``Path(".js").suffix`` is empty: a dot name has none).
_PLAIN_SUFFIXES = frozenset("." + e.rsplit(".", 1)[-1] for e in _PLAIN_EXTENSIONS)
#: A specifier written with a JavaScript extension names the TypeScript source
#: it compiles from, or the JavaScript file itself.
_WRITTEN_EXTENSIONS = {
    ".js": (".ts", ".tsx", ".d.ts", ".js", ".jsx"),
    ".jsx": (".tsx", ".jsx"),
    ".mjs": (".mts", ".d.mts", ".mjs"),
    ".cjs": (".cts", ".d.cts", ".cjs"),
    ".ts": (".ts",),
    ".tsx": (".tsx",),
    ".mts": (".mts",),
    ".cts": (".cts",),
}
#: The declaration file the compiler reads for a JavaScript file beside it,
#: by the JavaScript file's extension.
DECLARATION_SUFFIXES = {".js": ".d.ts", ".jsx": ".d.ts", ".mjs": ".d.mts", ".cjs": ".d.cts"}
#: React Native platform suffixes: a `<stem>.<platform>.<ext>` beside the
#: compiler's answer is what the bundler picks on that platform.
_PLATFORMS = ("ios", "android", "native", "web", "windows", "macos")
_CONFIG_NAMES = ("tsconfig.json", "jsconfig.json")
_JSONC_NOISE = re.compile(r'("(?:\\.|[^"\\])*")|//[^\n]*|/\*.*?\*/', re.DOTALL)
_TRAILING_COMMA = re.compile(r'("(?:\\.|[^"\\])*")|,(\s*[}\]])')
#: A TS `namespace`/`module` block. Inside one a bare name can resolve to a
#: member of the same namespace declared in ANOTHER file (declaration merging
#: in a global script), which no reading of this file can rule out.
_NAMESPACE_BLOCKS = ("internal_module", "module")
_NAME_LEAVES = frozenset({"identifier", "shorthand_property_identifier", "type_identifier"})
#: Expressions that hand their operand on unchanged at run time: `(X)`, `X!`,
#: `X as T`, `X satisfies T`, `<T>X`.
_TRANSPARENT = (
    "parenthesized_expression",
    "non_null_expression",
    "as_expression",
    "satisfies_expression",
    "type_assertion",
)


def _text(node: Node) -> str:
    return node.text.decode("utf-8", "replace")


def _language(path: str) -> str:
    """The `ts_syntax` grammar key the engine parses ``path`` with."""
    if path.endswith(".tsx"):
        return "tsx"
    if path.endswith((".js", ".jsx", ".mjs", ".cjs")):
        return "js"  # the TSX grammar, as the engine's JavaScript arm uses
    return "ts"


def _unwrap(node: Node | None) -> Node | None:
    """``node`` with every transparent wrapper (``(X)``, ``X!``, ``X as T``) taken off."""
    while node is not None and node.type in _TRANSPARENT:
        values = [c for c in node.named_children if c.type != "comment"]
        if not values:
            return None
        # `<T>X` puts the type first; every other wrapper, the operand.
        node = values[-1] if node.type == "type_assertion" else values[0]
    return node


def _member_spellings(root: Node, name: str) -> list[Node]:
    """Every node naming member ``name`` of some object, in any form.

    ``X.name``, ``X["name"]``, and a destructuring key ``{ name }`` or
    ``{ name: y }``.
    """
    found: list[Node] = []
    for node in _walk(root):
        parent = node.parent
        if parent is None:
            continue
        if node.type == "property_identifier" and _text(node) == name:
            if parent.type == "member_expression" and parent.child_by_field_name("property") == node:
                found.append(node)
            elif parent.type == "pair_pattern" and parent.child_by_field_name("key") == node:
                found.append(node)
        elif node.type == "shorthand_property_identifier_pattern" and _text(node) == name:
            found.append(node)
        elif (
            node.type == "string"
            and _string_value(node) == name
            and parent.type == "subscript_expression"
            and parent.child_by_field_name("index") == node
        ):
            found.append(node)
    return found


def _walk(node: Node):
    stack = [node]
    while stack:
        current = stack.pop()
        yield current
        stack.extend(current.children)


def declarations(path: str, source: str, flag_key: str) -> list[xk.KeyDeclaration]:
    language = _language(path)
    root = ts_syntax._parse(source, language)
    if root.has_error:
        return []  # an export hidden in the broken part could rename it
    found: list[xk.KeyDeclaration] = []
    data = source.encode("utf-8")
    consts = key_const.key_consts(root, data, language, flag_key)
    with key_const.go_file(path):
        withheld = key_const._ts_withholds(root, data, consts)
    if withheld:
        # A holder of the key this file cannot prove, or mentions: the file's
        # own gate keeps every declaration of the key in it.
        return []
    for const in consts:
        if not key_const_visibility.visible_key_consts([const], language):
            continue  # not exported: no other file can name it
        found.append(
            xk.KeyDeclaration(
                path, const.name, None, path, holder=key_const.ts_is_holder(const), key=flag_key
            )
        )
    entries, _refused = _enum_entries(path, root, source, flag_key)
    default = _default_declaration(path, root, {c.name for c in consts}, flag_key)
    return found + entries + ([default] if default is not None else [])


#: The name a module's default export is declared under. Never spelled by a
#: reader: each importer binds it as it likes.
DEFAULT_NAME = "default"


def _default_declaration(path: str, root: Node, key_names: set[str], flag_key: str) -> xk.KeyDeclaration | None:
    """The module's default export, when it provably IS the key: ``export
    default "<key>"``, or ``export default K`` / ``export { K as default }``
    for a top-level ``const K`` holding it.

    Nothing else: an expression, a call, an object, a ``let`` or ``var`` (a
    later write can change it), a re-export of another module's default, a
    declaration file (its types say nothing of the value) and a JavaScript
    file with one beside it. The declaration is never deleted: only the reads
    through it fold."""
    if path.endswith((".d.ts", ".d.mts", ".d.cts")):
        return None
    beside = declaration_file(path)
    if beside is not None and Path(beside).exists():
        return None
    found = _default_exports_of_key(root, key_names, flag_key)
    if len(found) != 1:
        return None
    statement = found[0]
    if statement.type != "export_statement":
        return None
    value = _unwrap(statement.child_by_field_name("value"))
    if value is not None:
        held = (
            _literal(value) == flag_key
            if value.type in ("string", "template_string")
            else value.type == "identifier" and _text(value) in key_names
        )
    else:
        clause = next((c for c in statement.named_children if c.type == "export_clause"), None)
        specifiers = [
            spec
            for spec in (clause.named_children if clause is not None else ())
            if spec.type == "export_specifier"
            and _text(spec.child_by_field_name("alias") or spec.child_by_field_name("name")) == DEFAULT_NAME
        ]
        held = (
            statement.child_by_field_name("source") is None
            and len(specifiers) == 1
            and _text(specifiers[0].child_by_field_name("name")) in key_names
            and specifiers[0].child_by_field_name("alias") is not None
        )
    if not held:
        return None
    return xk.KeyDeclaration(path, DEFAULT_NAME, None, path, kind=xk.DEFAULT_EXPORT, key=flag_key)


def _enum_entries(
    path: str, root: Node, source: str, flag_key: str
) -> tuple[list[xk.KeyDeclaration], list[xk.Refusal]]:
    """The provable members holding ``flag_key``, and a refusal for every other one.

    Provable: an ``export enum`` (or ``export const enum``) at the top of the
    file, not ``declare``d, whose name nothing else in the file declares (a
    second enum or a namespace of that name merges into it), and a member
    with an unquoted name whose initialiser is the key as a plain string.

    Or a property of an ``export const`` at the top of the file whose value
    is an object literal made only of ``name: value`` pairs with known names,
    the property's name unquoted and given once, and its value the key with
    the key's literal type (:func:`entry_string`): the object ``as const``
    (:func:`as_const_object`), or the property's own value ``"<key>" as
    const``. A top-level ``as const`` object that is not, or a ``let``, is
    refused like an unprovable enum, and so is every property of an exported
    object without ``as const`` (:func:`_plain_registry`) whose value is the
    key otherwise; an object anywhere else, or a property of a plain object
    that does not hold the key itself, is not considered at all.
    """
    names: dict[str, int] = {}
    for node in _walk(root):
        if node.type in ("enum_declaration", "internal_module", "module"):
            named = node.child_by_field_name("name")
            if named is not None:
                names[_text(named)] = names.get(_text(named), 0) + 1
    found: list[xk.KeyDeclaration] = []
    refused: list[xk.Refusal] = []
    for enum in _walk(root):
        if enum.type != "enum_declaration":
            continue
        body = enum.child_by_field_name("body")
        members = [m for m in body.named_children if m.type == "enum_assignment"] if body else []
        held = xk.key_token(flag_key)
        holding = [m for m in members if held.search(_text(m.child_by_field_name("value") or m))]
        if not holding:
            continue
        named = enum.child_by_field_name("name")
        owner = _text(named) if named is not None else "?"
        # `export declare enum` nests the enum in an `ambient_declaration`,
        # so its parent is not the export.
        exported = (
            enum.parent is not None
            and enum.parent.type == "export_statement"
            and enum.parent.parent is not None
            and enum.parent.parent.type == "program"
        )
        provable = exported and named is not None and names.get(owner, 0) == 1 and not root.has_error
        # Every member's name, to tell the entry's apart: a second member of
        # the same name (compiled under `@ts-ignore`) is assigned later and
        # wins, however it is spelled.
        spelled = [
            _key_name(_unbracketed(m.child_by_field_name("name") if m.type == "enum_assignment" else m))
            for m in (body.named_children if body else [])
            if m.type != "comment"
        ]
        for member in holding:
            name = member.child_by_field_name("name")
            if name is None or name.type != "property_identifier":
                label = _string_value(name) if name is not None else None
                refused.append(
                    xk.refusal(path, member, xk.UNSUPPORTED_FORM, source, f"{owner}.{label or '?'}")
                )
                continue
            entry = f"{owner}.{_text(name)}"
            if (
                not provable
                or None in spelled
                or spelled.count(_text(name)) != 1
                or _string_value(member.child_by_field_name("value")) != flag_key
            ):
                refused.append(xk.refusal(path, member, xk.ENUM_UNPROVEN, source, entry))
                continue
            found.append(
                xk.KeyDeclaration(
                    path, _text(name), owner, path, kind=xk.ENUM_ENTRY, accessors=frozenset({""}),
                    # A compiled enum is a plain object: `(Flags as any).X = "y"`
                    # changes what every read of the entry gets.
                    key=flag_key, mutable_owner=True,
                )
            )
    for statement in root.named_children:
        exported = statement.type == "export_statement"
        declaration = _declared(statement) if exported else statement
        if declaration is None or declaration.type not in ("lexical_declaration", "variable_declaration"):
            continue
        constant = any(c.type == "const" for c in declaration.children)
        for declarator in declaration.named_children:
            if declarator.type != "variable_declarator":
                continue
            value = declarator.child_by_field_name("value")
            obj = as_const_object(value)
            const_object = obj is not None
            plain = None if const_object else _plain_registry(value)
            if plain is not None:
                obj = plain
            if obj is None:
                continue
            pairs = [p for p in obj.named_children if p.type == "pair"]
            held = xk.key_token(flag_key)
            holding = [p for p in pairs if held.search(_text(p.child_by_field_name("value") or p))]
            if plain is not None:
                # An object without `as const` is a registry only where a
                # property's value IS the key (`X: "<key>"`, wrapped or not);
                # a key named deeper inside is configuration, and stays out
                # of it as before. And only when it is exported or a property
                # asks for its literal type (`"<key>" as const`): no other
                # file reads a plain local object, and the in-file gate
                # judges the file's own reads of it.
                holding = [p for p in holding if _string_value(_unwrap(p.child_by_field_name("value"))) == flag_key]
                if not exported and not any(entry_string(p.child_by_field_name("value"), False) for p in holding):
                    continue
            if not holding:
                continue
            named = declarator.child_by_field_name("name")
            owner = _text(named) if named is not None and named.type == "identifier" else "?"
            keys = [_key_name(p.child_by_field_name("key")) for p in pairs]
            # Only plain `name: value` pairs, each name known: a spread, a
            # computed key, a shorthand, a method or an accessor can supply or
            # replace a property under a name this reading cannot see, and a
            # `__proto__` pair gives the object a prototype whose getters can
            # hand the object itself out (`Flags.all`).
            closed = (
                len(pairs) == sum(1 for c in obj.named_children if c.type != "comment")
                and None not in keys
                and "__proto__" not in keys
            )
            # An annotation (`Flags: Record<string, string>`) is the type
            # other files see in place of the `as const` one, and it lets them
            # write the property.
            annotated = declarator.child_by_field_name("type") is not None
            provable = (
                exported
                and constant
                and not annotated
                and owner != "?"
                and closed
                and owner not in names
                and not root.has_error
                # `Object.freeze(...)` is a call: what it returns is its
                # callee's to say, and `Object` can be rebound.
                and obj.parent is not None
                and obj.parent.type != "arguments"
            )
            for member in holding:
                key = member.child_by_field_name("key")
                if key is None or key.type != "property_identifier":
                    label = _string_value(key) if key is not None else None
                    refused.append(
                        xk.refusal(path, member, xk.UNSUPPORTED_FORM, source, f"{owner}.{label or '?'}")
                    )
                    continue
                entry = f"{owner}.{_text(key)}"
                if (
                    not provable
                    or keys.count(_text(key)) != 1
                    or _string_value(entry_string(member.child_by_field_name("value"), const_object)) != flag_key
                ):
                    refused.append(xk.refusal(path, member, xk.ENUM_UNPROVEN, source, entry))
                    continue
                found.append(
                    xk.KeyDeclaration(
                        path, _text(key), owner, path, kind=xk.ENUM_ENTRY, accessors=frozenset({""}),
                        key=flag_key, mutable_owner=True,
                    )
                )
    _static_entries(path, root, source, flag_key, names, found, refused)
    return found, refused


#: The class declarations a top-level statement may be.
_CLASS_DECLARATIONS = frozenset({"class_declaration", "abstract_class_declaration"})


def _static_entries(
    path: str,
    root: Node,
    source: str,
    flag_key: str,
    names: dict[str, int],
    found: list[xk.KeyDeclaration],
    refused: list[xk.Refusal],
) -> None:
    """The ``static readonly`` fields of a top-level class holding
    ``flag_key``, read as ``Owner.FIELD`` exactly as an ``as const`` object's
    property is (:func:`_enum_entries`), and a refusal for every other one.

    Provable: an ``export class`` (or ``export abstract class``) at the top
    of the file, not ``default`` and not ``declare``d, with no decorator, no ``extends`` and no
    namespace or enum of its name, whose body is nothing but ``static
    readonly`` fields with known names and literal values (:func:`_inert_field`)
    and, at most, an empty constructor with no parameters. A class is a value
    whose body runs when it is defined, so anything else in it (a static
    block, a method or accessor that ``this`` reaches, an initialiser that
    calls, an instance member) could set the field, and a decorator or a base
    class can replace the class. The field's name is given once, unquoted,
    and its value is the key as a plain string or ``"<key>" as const``.

    A class field holding the key that is not provable is refused with the
    entry named, so a run that leaves its reads says why: a constructed
    holder (``static readonly X = new Feature("<key>")``) is
    ``unsupported-form``, anything else ``enum-unproven``.
    """
    held = xk.key_token(flag_key)
    classes: dict[str, int] = {}
    #: (the class, its export statement, ambient, the name it is read under,
    #: whether it is bound as a class expression should be: None for a
    #: declaration, else whether its binding is a lone, unannotated ``const``)
    tops: list[tuple[Node, Node | None, bool, Node | None, bool | None]] = []
    for statement in root.named_children:
        export = statement if statement.type == "export_statement" else None
        declaration = (
            next((c for c in statement.named_children if c.type not in ("comment", "decorator")), None)
            if export is not None
            else statement
        )
        # `declare class` holds no code of its own: its fields are whatever
        # the code it describes makes them, so it is named, never proven.
        ambient = declaration is not None and declaration.type == "ambient_declaration"
        if ambient:
            declaration = next((c for c in declaration.named_children if c.type in _CLASS_DECLARATIONS), None)
        if declaration is not None and declaration.type in ("lexical_declaration", "variable_declaration"):
            # `const F = class { ... }`: the class expression is the
            # initialiser itself, of a `const` (never reassigned), with no
            # type annotation (others would see that type) and no wrapping
            # call, assertion or mixin. A `let`/`var` can be reassigned.
            declarators = [c for c in declaration.named_children if c.type == "variable_declarator"]
            single_const = len(declarators) == 1 and any(c.type == "const" for c in declaration.children)
            for declarator in declarators:
                name_node = declarator.child_by_field_name("name")
                expression = declarator.child_by_field_name("value")
                if name_node is None or name_node.type != "identifier":
                    continue
                classes[_text(name_node)] = classes.get(_text(name_node), 0) + 1
                if expression is not None and expression.type == "class":
                    plain = single_const and declarator.child_by_field_name("type") is None
                    tops.append((expression, export, False, name_node, plain))
            continue
        if declaration is None or declaration.type not in _CLASS_DECLARATIONS:
            continue
        named = declaration.child_by_field_name("name")
        if named is not None:
            classes[_text(named)] = classes.get(_text(named), 0) + 1
        tops.append((declaration, export, ambient, named, None))
    def built(value: Node) -> bool:
        return key_const.ts_inert_construction(root, value, path)

    for declaration, export, ambient, named, bound_ok in tops:
        body = declaration.child_by_field_name("body")
        members = [m for m in body.named_children if m.type != "comment"] if body is not None else []
        holding = [
            m
            for m in members
            if m.type == "public_field_definition"
            and m.child_by_field_name("value") is not None
            and held.search(_text(m.child_by_field_name("value")))
        ]
        if not holding:
            continue
        owner = _text(named) if named is not None else "?"
        spelled = [_key_name(m.child_by_field_name("name")) for m in members if m.type == "public_field_definition"]
        heritage = any(
            c.type == "class_heritage" and any(h.type == "extends_clause" for h in c.named_children)
            for c in declaration.named_children
        )
        decorated = any(c.type == "decorator" for c in declaration.named_children) or (
            export is not None and any(c.type == "decorator" for c in export.named_children)
        )
        provable = (
            export is not None
            # `export default class` is imported under any name, which the
            # escape scan does not follow.
            and not any(c.type == "default" for c in export.children)
            and not ambient
            and bound_ok is not False
            and named is not None
            and not heritage
            and not decorated
            and classes.get(owner, 0) == 1
            and names.get(owner, 0) == 0
            and not root.has_error
            and None not in spelled
            and all(_inert_member(m, built) for m in members)
        )
        for member in holding:
            name = member.child_by_field_name("name")
            value = member.child_by_field_name("value")
            label = _key_name(name) if name is not None else None
            entry = f"{owner}.{label or '?'}"
            if name is None or name.type != "property_identifier":
                refused.append(xk.refusal(path, member, xk.UNSUPPORTED_FORM, source, entry))
                continue
            if value is not None and value.type == "new_expression":
                # A constructed holder (`new FeatureFlag("<key>")`) is read as
                # `Owner.FIELD.key`: provable when its class keeps the key in
                # a field it names (`key_const.ts_static_holder_fields`),
                # otherwise named as before.
                fields = key_const.ts_static_holder_fields(root, value, path)
                first = _first_argument(value)
                if fields is None or _literal_key(first) != flag_key:
                    refused.append(xk.refusal(path, member, xk.UNSUPPORTED_FORM, source, entry))
                elif not provable or spelled.count(_text(name)) != 1:
                    refused.append(xk.refusal(path, member, xk.ENUM_UNPROVEN, source, entry))
                else:
                    found.append(
                        xk.KeyDeclaration(
                            path, _text(name), owner, path, kind=xk.ENUM_ENTRY, accessors=fields,
                            holder=True, key=flag_key,
                        )
                    )
                continue
            if not provable or spelled.count(_text(name)) != 1 or _literal_key(value) != flag_key:
                refused.append(xk.refusal(path, member, xk.ENUM_UNPROVEN, source, entry))
                continue
            found.append(
                xk.KeyDeclaration(
                    path, _text(name), owner, path, kind=xk.ENUM_ENTRY, accessors=frozenset({""}), key=flag_key, mutable_owner=True
                )
            )
    _loose_classes(root, held, tops, source, path, refused)


def _loose_classes(
    root: Node, held, tops: list, source: str, path: str, refused: list[xk.Refusal]
) -> None:
    """A class expression holding the key that is not a top-level class or
    the initialiser of a binding (``mixin(class { ... })``, ``(class { ... })``,
    ``export default (class { ... })``): its fields are named and refused,
    never passed over. Function bodies are not entered."""
    seen = {t[0].id for t in tops}
    for statement in root.named_children:
        stack = [statement]
        while stack:
            node = stack.pop()
            if node.type in ("function_declaration", "function_expression", "arrow_function", "generator_function", "method_definition"):
                continue
            if node.type == "class" and node.id not in seen:
                body = node.child_by_field_name("body")
                holding = [
                    m
                    for m in (body.named_children if body is not None else [])
                    if m.type == "public_field_definition"
                    and m.child_by_field_name("value") is not None
                    and held.search(_text(m.child_by_field_name("value")))
                ]
                owner_node = node.parent
                while owner_node is not None and owner_node.type != "variable_declarator":
                    owner_node = owner_node.parent if owner_node.type not in ("program",) else None
                named = owner_node.child_by_field_name("name") if owner_node is not None else None
                owner = _text(named) if named is not None and named.type == "identifier" else "?"
                for member in holding:
                    label = _key_name(member.child_by_field_name("name"))
                    refused.append(
                        xk.refusal(path, member, xk.UNSUPPORTED_FORM, source, f"{owner}.{label or '?'}")
                    )
            stack.extend(node.children)


def _first_argument(value: Node) -> Node | None:
    """The first argument of a ``new C(…)``."""
    arguments = value.child_by_field_name("arguments")
    listed = [c for c in arguments.named_children if c.type != "comment"] if arguments is not None else []
    return listed[0] if listed else None


def _literal_key(value: Node | None) -> str | None:
    """A plain string's value, also as ``"<key>" as const``."""
    if value is not None and value.type == "as_expression" and any(c.type == "const" for c in value.children):
        value = next((c for c in value.named_children if c.type != "comment"), None)
    return _string_value(value) if value is not None and value.type == "string" else None


def _inert_member(member: Node, built: Callable[[Node], bool] | None = None) -> bool:
    """Whether a class member can neither run code nor be anything but a
    field fixed when the class is defined: a ``static readonly`` field with
    no decorator, ``declare``, ``accessor``, ``override``, ``?`` or ``!``,
    whose value is a literal (:func:`_inert_field`), or a constructor with no
    parameters and an empty body (which only ``new``, an escape, runs). With
    ``built``, a value that is a ``new C(…)`` it proves inert (a class that
    only stores its inert arguments) is one too."""
    tokens = {c.type for c in member.children}
    if member.type == "method_definition":
        name = member.child_by_field_name("name")
        parameters = member.child_by_field_name("parameters")
        body = member.child_by_field_name("body")
        return (
            name is not None
            and _text(name) == "constructor"
            and "static" not in tokens
            and parameters is not None
            and not parameters.named_children
            and body is not None
            and not [c for c in body.named_children if c.type != "comment"]
        )
    if member.type != "public_field_definition":
        return False
    if not {"static", "readonly"} <= tokens or tokens & {"decorator", "declare", "accessor", "override_modifier", "?", "!"}:
        return False
    value = member.child_by_field_name("value")
    if built is not None and value is not None and value.type == "new_expression":
        return built(value)
    return _inert_field(value)


def _inert_field(value: Node | None) -> bool:
    """A string, a number (signed too), ``true``/``false``/``null``, or a
    template with no substitution, alone or ``as const``."""
    if value is not None and value.type == "as_expression" and any(c.type == "const" for c in value.children):
        value = next((c for c in value.named_children if c.type != "comment"), None)
    if value is None:
        return False
    if value.type == "unary_expression" and _text(value)[:1] in "-+":
        value = next((c for c in value.named_children if c.type != "comment"), None)
        return value is not None and value.type == "number"
    if value.type == "template_string":
        return not any(c.type == "template_substitution" for c in value.named_children)
    return value.type in ("string", "number", "true", "false", "null")


def as_const_object(value: Node | None) -> Node | None:
    """The object literal of ``{ ... } as const``, or None.

    Also behind ``satisfies T`` (``{ ... } as const satisfies T``) and inside
    parentheses. Only ``as const`` makes the object a fixed set of entries to
    the compiler: a bare object literal is mutable, and nothing else about it
    tells a property it holds from one assigned later.
    """
    if value is not None and value.type == "satisfies_expression":
        value = next((c for c in value.named_children if c.type != "comment"), None)
    if value is None or value.type != "as_expression" or not any(c.type == "const" for c in value.children):
        return None
    operand = next((c for c in value.named_children if c.type != "comment"), None)
    while operand is not None and operand.type == "parenthesized_expression":
        inner = [c for c in operand.named_children if c.type != "comment"]
        operand = inner[0] if len(inner) == 1 else None
    return operand if operand is not None and operand.type == "object" else None


def entry_string(value: Node | None, const_object: bool) -> Node | None:
    """The string literal a property's ``value`` holds as its own literal
    type, or None.

    In an ``as const`` object (``const_object``) the plain string is one, and so is
    a string under ``as const`` or ``satisfies T``. In any other object only
    a string under ``as const`` (``X: "<key>" as const``, also behind
    ``satisfies T``) is: the object's ``as const`` and the property's give
    the property the same literal type, so the key is the only value the
    compiler lets any code write to it. ``satisfies`` alone checks the value
    and leaves its type ``string``, and any other assertion
    (``"<key>" as string``) widens it.
    """
    pinned = const_object
    while value is not None:
        if value.type == "parenthesized_expression":
            inner = [c for c in value.named_children if c.type != "comment"]
            value = inner[0] if len(inner) == 1 else None
        elif value.type == "satisfies_expression":
            value = next((c for c in value.named_children if c.type != "comment"), None)
        elif value.type == "as_expression" and any(c.type == "const" for c in value.children):
            pinned = True
            value = next((c for c in value.named_children if c.type != "comment"), None)
            while value is not None and value.type == "parenthesized_expression":
                inner = [c for c in value.named_children if c.type != "comment"]
                value = inner[0] if len(inner) == 1 else None
            return value if value is not None and value.type == "string" else None
        else:
            return value if pinned and value.type == "string" else None
    return None


def _plain_registry(value: Node | None) -> Node | None:
    """The object literal of an object written without ``as const``: bare,
    parenthesized, behind ``satisfies T``, or as ``Object.freeze({ ... })``;
    None for anything else.

    Its entries are only those :func:`entry_string` reads with
    ``const_object`` off, and a frozen one has none: every property holding
    the key in it is refused by name, so that a registry the run cannot read
    is never passed over as if it held nothing.
    """
    while value is not None and value.type in ("parenthesized_expression", "satisfies_expression"):
        value = next((c for c in value.named_children if c.type != "comment"), None)
    if value is not None and value.type == "call_expression":
        callee = value.child_by_field_name("function")
        arguments = value.child_by_field_name("arguments")
        args = [c for c in arguments.named_children if c.type != "comment"] if arguments is not None else []
        if callee is None or _text(callee) != "Object.freeze" or len(args) != 1:
            return None
        value = args[0]
    return value if value is not None and value.type == "object" else None


def _key_name(key: Node | None) -> str | None:
    """The property name a pair's key spells; None for a computed key or an
    escape, quoted or not (``Enabl\\u0065X``), which could spell any name."""
    if key is None:
        return None
    if key.type in ("property_identifier", "number"):
        return None if "\\" in _text(key) else _text(key)
    return _string_value(key)


def _unbracketed(name: Node | None) -> Node | None:
    """An enum member's name with a ``["K"]`` bracket taken off; anything
    else computed stays, and has no name :func:`_key_name` can read."""
    if name is not None and name.type == "computed_property_name":
        inner = [c for c in name.named_children if c.type != "comment"]
        if len(inner) == 1 and inner[0].type == "string":
            return inner[0]
    return name


def _declared(export: Node) -> Node | None:
    """What an ``export`` statement declares, past any comment before it
    (``export /* c */ enum Flags``)."""
    return next((c for c in export.named_children if c.type != "comment"), None)


def entry_findings(path: str, source: str, flag_key: str) -> list[xk.Refusal]:
    """What the declaring file says against its own entries.

    Every member holding the key that cannot be proven, and the first
    mention the file spells of a proven one (``X.<entry>``, ``X["<entry>"]``,
    ``{ <entry> } = X``): no reader judges the declaring file's own mentions,
    so one there is reported, never folded. Inside an enum body a member is
    also named bare: ``Legacy = EnableX`` gives ``Flags.Legacy`` the key, and
    no read of ``Flags.Legacy`` is ever judged against the entry.

    And the place keeping each of its key holders whose class's prototype
    some file reaches (:func:`key_const.ts_prototype_refusals`): the holder
    is never declared, so nothing else would say why its reads stay.
    """
    root = ts_syntax._parse(source, _language(path))
    found, refused = _enum_entries(path, root, source, flag_key)
    for site in key_const.ts_prototype_refusals(path, root, source.encode("utf-8"), flag_key):
        refused.append(xk.Refusal(site.path, site.line, xk.UNSUPPORTED_FORM, site.text))
    # A key constant spelled in a form the rules cannot read (`"k" as string`,
    # `"k"!`): never declared, so say why its reads stay.
    lines = source.splitlines()
    for line, _name in key_const.ts_unaccepted_key_forms(root, source.encode("utf-8"), flag_key):
        refused.append(xk.Refusal(path, line, xk.UNSUPPORTED_FORM, lines[line - 1].strip()))
    # A module's default export holding the key is imported under any local
    # name, which no reader rule spells: say why its reads stay. A file that
    # declares a key constant is judged by :func:`constant_module_escapes`
    # instead, which names each importer and keeps the constant's own reads.
    data = source.encode("utf-8")
    if not key_const.key_consts(root, data, _language(path), flag_key):
        for node in _default_exports_of_key(root, _string_consts(root, writable=True), flag_key):
            refused.append(xk.refusal(path, node, xk.UNSUPPORTED_FORM, source))
    for decl in found:
        spellings = _member_spellings(root, decl.name) + [
            node
            for node in _walk(root)
            if node.type == "identifier"
            and _text(node) == decl.name
            and _within(node, ("enum_body",)) is not None
        ]
        if spellings:
            first = min(spellings, key=lambda n: n.start_byte)
            refused.append(xk.refusal(path, first, xk.UNSUPPORTED_FORM, source, decl.entry))
    return refused


#: Default-exported values that never are the key an importer reads.
_NOT_KEY_VALUES = frozenset({"class", "function_expression", "arrow_function", "generator_function"})

#: The CommonJS spellings of a module's default export.
_COMMONJS_DEFAULTS = frozenset({"module.exports", "exports.default", "module.exports.default"})


def _string_consts(root: Node, writable: bool = False) -> set[str]:
    """The names of the file's top-level ``const`` declarators bound to a plain
    string, whatever it holds (a key constant among them). ``writable``: the
    ``let`` and ``var`` ones too."""
    found: set[str] = set()
    for statement in root.named_children:
        declaration = statement
        if statement.type == "export_statement":
            declaration = statement.child_by_field_name("declaration")
        if declaration is None or declaration.type not in ("lexical_declaration", "variable_declaration"):
            continue
        if not writable and (declaration.type != "lexical_declaration" or _text(declaration).split()[0] != "const"):
            continue
        for declarator in declaration.named_children:
            if declarator.type != "variable_declarator":
                continue
            name = declarator.child_by_field_name("name")
            value = _unwrap(declarator.child_by_field_name("value"))
            if (
                name is not None
                and name.type == "identifier"
                and value is not None
                and value.type in ("string", "template_string")
            ):
                found.add(_text(name))
    return found


def _default_exports_of_key(root: Node, names: set[str], flag_key: str | None) -> list[Node]:
    """Each top-level statement making the module's default export hold the
    key: ``export default "<key>"``, ``export default K`` or ``export { K as
    default }`` for one of the constants ``names``, ``export default { x:
    "<key>" }``, and ``module.exports = ...`` or ``exports.default = ...``
    holding either. ``flag_key`` None: only through ``names``.

    An importer binds a default export under a name of its own choosing
    (``import F from "./keys"``), so a read through it spells neither the key
    nor the constant, and the reads are never judged at all. Over-reports by
    design: a default export that merely contains the key is listed too.
    """

    def holds(node: Node | None) -> bool:
        if node is None:
            return False
        for n in _walk(node):
            if flag_key is not None and n.type == "string" and _string_value(n) == flag_key:
                return True
            if flag_key is not None and n.type == "template_string" and _text(n)[1:-1] == flag_key:
                return True
            if n.type in ("identifier", "shorthand_property_identifier") and _text(n) in names:
                return True
        return False

    found: list[Node] = []
    for statement in root.named_children:
        if statement.type == "export_statement":
            if any(c.type == "default" for c in statement.children):
                # A default class is judged as a holder of static fields, and
                # a function's key is no value an importer reads as the key.
                value = _unwrap(statement.child_by_field_name("value"))
                if value is not None and value.type not in _NOT_KEY_VALUES and holds(value):
                    found.append(statement)
                continue
            clause = next((c for c in statement.named_children if c.type == "export_clause"), None)
            if clause is not None and statement.child_by_field_name("source") is None and any(
                spec.type == "export_specifier"
                and _text(spec.child_by_field_name("alias") or spec.child_by_field_name("name")) == "default"
                and holds(spec.child_by_field_name("name"))
                for spec in clause.named_children
            ):
                found.append(statement)
        elif statement.type == "expression_statement":
            assignment = next((c for c in statement.named_children if c.type == "assignment_expression"), None)
            left = assignment.child_by_field_name("left") if assignment is not None else None
            if left is not None and "".join(_text(left).split()) in _COMMONJS_DEFAULTS:
                right = _unwrap(assignment.child_by_field_name("right"))
                if right is not None and right.type not in _NOT_KEY_VALUES and holds(right):
                    found.append(statement)
    return found


# --- specifier resolution ---------------------------------------------------------


class _Unknown(Exception):
    """A specifier whose target cannot be told with certainty."""


def declaration_file(path: str) -> str | None:
    """The hand-written declaration file of a JavaScript file: ``flags.d.ts``
    for ``flags.js`` (or ``flags.jsx``), ``.d.mts`` for ``.mjs``, ``.d.cts``
    for ``.cjs``; ``None`` for any other file."""
    suffix = Path(path).suffix
    if suffix not in DECLARATION_SUFFIXES:
        return None
    return path[: len(path) - len(suffix)] + DECLARATION_SUFFIXES[suffix]


#: Longest path (PATH_MAX) and path component (NAME_MAX) a probe may use.
_PATH_MAX = 4095
_NAME_MAX = 255


def probable_path(text: str) -> bool:
    """Whether ``text`` could name a file at all: no NUL or newline, within
    PATH_MAX, and every component within NAME_MAX. A string literal in code is
    judged as a specifier, so an over-long one (a minified blob, a data URL)
    must be told apart here, before any probe raises ``File name too long``
    (or ``embedded null byte``) and aborts the flag."""
    if "\0" in text or "\n" in text:
        return False
    try:
        raw = os.fsencode(text)
    except UnicodeEncodeError:
        return False
    return len(raw) <= _PATH_MAX and all(len(part) <= _NAME_MAX for part in raw.split(b"/"))


_T = TypeVar("_T")


def _settled(name: str, key: tuple, ask: Callable[[], _T]) -> _T:
    """What ``ask`` gives or the :class:`_Unknown` it raises, kept for the
    transform (:func:`flag_cleanup.source_index.within_transform`): for what
    depends only on which files exist and on compiler configs, which no
    removal writes. Every import of the program asks it, most of them of the
    same few modules."""
    memo = source_index.within_transform(name)
    if memo is None:
        return ask()
    if key not in memo:
        try:
            memo[key] = True, ask()
        except _Unknown as error:
            memo[key] = False, error.args
    found, answer = memo[key]
    if not found:
        raise _Unknown(*answer)
    return answer


def _candidates(base: str, beside_declarations: bool = False, suffixes: tuple[str, ...] = ("",)) -> list[str]:
    """The one existing file ``base`` names, as a one-item list, or ``[]``.

    Raises :class:`_Unknown` when more than one file could be meant. Under
    ``moduleSuffixes`` (``suffixes``) the compiler tries every suffix inside
    every extension (``keys.ios.ts``, ``keys.ts``, ``keys.ios.tsx``, ...) and
    takes the first file there is, where a bundler picks the file for its
    platform: more than one of them is more than one file. With
    ``beside_declarations``, a JavaScript file and its own declaration file
    (``flags.js`` and ``flags.d.ts``) are one file, the JavaScript: the
    compiler types the import from the declarations, and the code that runs
    is the JavaScript.
    """
    if not probable_path(base):
        return []  # not a module: no file can have this name
    try:
        return list(_settled(
            "cross_file_ts.candidates", (base, beside_declarations, suffixes),
            lambda: _probe_candidates(base, beside_declarations, suffixes),
        ))
    except (OSError, ValueError):
        return []  # ENAMETOOLONG / ELOOP / ENOTDIR / EINVAL: the OS cannot stat it


def _probe_candidates(base: str, beside_declarations: bool, suffixes: tuple[str, ...] = ("",)) -> list[str]:
    path = Path(base)
    suffix = path.suffix
    if suffix in _WRITTEN_EXTENSIONS and not base.endswith(".d.ts"):
        stem = str(path.with_suffix(""))
        tries = [f"{stem}{s}{ext}" for ext in _WRITTEN_EXTENSIONS[suffix] for s in suffixes]
    else:
        tries = [base + s + ext for ext in _PLAIN_EXTENSIONS for s in suffixes]
        if path.is_dir():
            if (path / "package.json").exists():
                raise _Unknown(base)
            tries += [str(path / f"index{s}{ext}") for ext in _PLAIN_EXTENSIONS for s in suffixes]
    found = [t for t in tries if Path(t).is_file()]
    hits = sorted({str(Path(t).resolve()) for t in found})
    if beside_declarations and len(hits) == 2:
        runs = [h for h in hits if declaration_file(h) is not None and declaration_file(h) in hits]
        hits = runs if len(runs) == 1 else hits
    if len(hits) > 1:
        raise _Unknown(base)
    # The specifier's own stem, and the stem of the file the compiler picked.
    # They differ for a directory index: React Native's bundler tries the
    # FILE `keys.ios.ts` before the directory `keys/index.ts` the compiler
    # settles on, so both are asked.
    stems = {base}
    if suffix in _WRITTEN_EXTENSIONS:
        stems.add(str(path.with_suffix("")))
    if found:
        ext = max((e for e in _PLAIN_EXTENSIONS if found[0].endswith(e)), key=len, default="")
        stems.add(found[0][: len(found[0]) - len(ext)])
    if any(_bundler_alternative(stem) for stem in stems):
        raise _Unknown(base)
    return hits


def _bundler_alternative(stem: str) -> bool:
    """Whether a bundler could load another file than the compiler for ``stem``.

    React Native's bundler resolves `./keys` to `keys.ios.ts` on iOS and to
    `keys.ts` only where no platform file exists, so the compiler's answer is
    one platform's at best; and it tries `.json` before `.ts`, so a
    `keys.json` (or `keys.ios.json`) wins there too. Only the platform names
    count: `keys.test.ts` is not a candidate for `./keys` anywhere.
    """
    if Path(f"{stem}.json").is_file():
        return True
    return any(
        Path(f"{stem}.{platform}{e}").is_file()
        for platform in _PLATFORMS
        for e in (*_PLAIN_EXTENSIONS, ".json")
    )


def _strip_jsonc(text: str) -> str:
    text = _JSONC_NOISE.sub(lambda m: m.group(1) or "", text)
    return _TRAILING_COMMA.sub(lambda m: m.group(1) or m.group(2), text)


@dataclass(frozen=True)
class _Options:
    """The module-resolution options a config compiles with, read through its
    ``extends`` chain (:func:`_options`)."""

    #: The ``paths`` in force, each target as the directory it resolves from
    #: and the rest as written, which may hold the ``*``.
    paths: dict[str, list[tuple[Path, str]]]
    #: The explicit ``baseUrl`` in force, as a directory; None when no config
    #: in the chain sets one.
    base_url: Path | None
    #: The ``moduleSuffixes`` in force; ``("",)`` when none is set. Anything
    #: else only where the caller asked for it (``suffixed``).
    suffixes: tuple[str, ...] = ("",)

    def targets(self, specifier: str) -> list[str] | None:
        """The paths of the pattern the compiler picks for ``specifier``,
        substituted; None when no pattern fits."""
        fit = _fit(specifier, self.paths)
        if fit is None:
            return None
        pattern, star = fit
        return [str(origin / rest.replace("*", star)) for origin, rest in self.paths[pattern]]


def _options(
    config: Path, stop: Path, strict: bool = True, referencing: bool = False, suffixed: bool = False
) -> _Options:
    """``config``'s ``paths`` and ``baseUrl``, as the compiler reads them.

    Each is the value of the nearest config in the ``extends`` chain that sets
    it (:func:`_inheriting`). ``baseUrl`` resolves from the config that
    declares it. A ``paths`` target resolves from the ``baseUrl`` in force, or
    else from the config that declares ``paths``. A ``${configDir}`` at the
    start of either is ``config``'s own directory. Raises :class:`_Unknown`
    for whatever :func:`_inheriting` and :func:`_in_force` refuse, for a
    ``paths`` that is not a map of string lists, for a misspelt
    ``${configDir}``, and for any ``moduleSuffixes`` but ``[""]``, under which
    ``keys.mobile.ts`` can answer ``@/keys``.

    Not ``strict``, it reads what a config MAY alias, for the questions that
    may only over-attribute a specifier to a file (:func:`_alias_keys`,
    :func:`_enum_escapes`): ``references``, ``moduleSuffixes``, a repeated key
    and U+2028/U+2029 are read past rather than refused. A refusal there would
    hide an alias, and with it a use of the file, which fails open.

    ``referencing``: ``config`` itself may have ``references``, because the
    caller has shown it compiles the reader (:func:`_referencing_options`).
    A config it extends still may not.

    ``suffixed``: the caller resolves through the ``moduleSuffixes`` in force
    (:attr:`_Options.suffixes`), so they are read rather than refused.
    """
    try:
        chain = _inheriting(config, stop, (), strict, referencing)
    except (OSError, UnicodeDecodeError, ValueError, RuntimeError) as error:
        # RuntimeError: a symlink loop, from `Path.resolve`.
        raise _Unknown(str(config)) from error
    paths, paths_in = _in_force(chain, "paths", {})
    if not isinstance(paths, dict):
        raise _Unknown(str(paths_in))
    for targets in paths.values():
        if not isinstance(targets, list) or not all(isinstance(t, str) for t in targets):
            raise _Unknown(str(paths_in))
    suffixes, suffixes_in = _in_force(chain, "moduleSuffixes", [""])
    read = _module_suffixes(suffixes)
    if read is None or strict and not (suffixed or _SUFFIXED_READ.get()) and read != ("",):
        if strict:
            raise _Unknown(str(suffixes_in))
        read = ("",)
    written, base_in = _in_force(chain, "baseUrl", None)
    base_url = None
    if base_in is not None:
        if not isinstance(written, str):
            raise _Unknown(str(base_in))
        base_url = _option_path(written, base_in.parent, config, base_in)
    origin = base_url if base_url is not None else paths_in.parent if paths_in is not None else config.parent
    resolved = {key: [_target(target, origin, config, paths_in) for target in targets] for key, targets in paths.items()}
    return _Options(resolved, base_url, read)


def _module_suffixes(value: object) -> tuple[str, ...] | None:
    """A ``moduleSuffixes`` value as the compiler reads it (an empty list is
    no suffix at all); None for anything but a list of ``""`` and ``.name``
    strings."""
    if not isinstance(value, list) or not all(
        isinstance(s, str) and (s == "" or s.startswith(".") and not re.search(r"[/\\*]", s)) for s in value
    ):
        return None
    return tuple(value) or ("",)


def _target(value: str, origin: Path, config: Path, declared_in: Path | None) -> tuple[Path, str]:
    """The directory path option ``value`` resolves from, and the rest of it:
    ``origin``, or, after a leading ``${configDir}``, ``config``'s directory.
    A misspelt template raises :class:`_Unknown`: the compiler tests for it
    ignoring case and replaces it only as written, so it would resolve from a
    third place."""
    rest = value[len(_CONFIG_DIR) :] if value.startswith(_CONFIG_DIR) else None
    if _CONFIG_DIR.lower() in (value if rest is None else rest).lower():
        raise _Unknown(str(declared_in))
    if rest is None:
        return origin, value
    # The compiler replaces the template with `./` and resolves that from the
    # config compiled with, wherever the option is written.
    return config.parent, f"./{rest}"


def _option_path(value: str, origin: Path, config: Path, declared_in: Path | None) -> Path:
    """The directory path option ``value`` names (see :func:`_target`)."""
    directory, rest = _target(value, origin, config, declared_in)
    return directory / rest


def _config(
    reader_dir: Path,
    stop: Path,
    strict: bool = True,
    solution: Path | None = None,
    reader: Path | None = None,
    suffixed: bool = False,
) -> _Options | None:
    """The options of the nearest config, or None when there is none.

    Raises :class:`_Unknown` when it cannot be read for certain (see
    :func:`_options`), or when two configs sit side by side. With
    ``solution`` (the reader's own path), a nearest config that delegates
    through ``references`` is read through the configs it names
    (:func:`_solution_options`) instead of being refused. With ``reader``
    alone, a nearest config with ``references`` is read only when it
    compiles the reader itself (:func:`_referencing_options`).
    """
    asked = (reader_dir, stop, strict, solution, reader, suffixed, _SUFFIXED_READ.get(), _PACKAGE_EXTENDS.get())
    return _settled(
        "cross_file_ts.config", asked, lambda: _read_config(reader_dir, stop, strict, solution, reader, suffixed)
    )


def _read_config(
    reader_dir: Path, stop: Path, strict: bool, solution: Path | None, reader: Path | None, suffixed: bool
) -> _Options | None:
    current = reader_dir
    while True:
        present = [current / name for name in _CONFIG_NAMES if (current / name).is_file()]
        if len(present) > 1:
            raise _Unknown(str(current))
        if present:
            asked = solution if solution is not None else reader
            if asked is not None and strict:
                delegated = _referencing_options(present[0], asked, stop, delegate=solution is not None)
                if delegated is not None:
                    return delegated
            return _options(present[0], stop, strict, suffixed=suffixed)
        if current == stop or current.parent == current:
            return None
        current = current.parent


def _strict_config(config: Path) -> dict:
    """``config`` parsed the way :func:`_inheriting` parses it strictly."""
    try:
        text = config.read_text(encoding="utf-8")
        if " " in text or " " in text:
            raise _Unknown(str(config))
        data = json.loads(_strip_jsonc(text), object_pairs_hook=_no_repeats)
    except (OSError, UnicodeDecodeError, ValueError) as error:
        raise _Unknown(str(config)) from error
    if not isinstance(data, dict):
        raise _Unknown(str(config))
    return data


def _solution_options(config: Path, reader: Path, stop: Path) -> _Options | None:
    """The options ``reader`` compiles with under a config with
    ``references``, or None when ``config`` has none; see
    :func:`_referencing_options`, which this asks with delegation allowed."""
    return _referencing_options(config, reader, stop, delegate=True)


def _referencing_options(config: Path, reader: Path, stop: Path, delegate: bool) -> _Options | None:
    """The options ``reader`` compiles with under ``config``, a config with
    ``references``; None when it has none.

    A SOLUTION config (`"files": []` plus ``references``, Vite's default
    layout) compiles nothing itself: each file belongs to whichever referenced
    config includes it. With ``delegate``, every referenced config that MAY
    compile ``reader`` (:func:`_may_compile`, which over-matches) is read
    strictly, and the answer stands only when they all read the same options.

    A config that also names files of its own (an ``include``, or a
    ``files`` list that is not empty) and may compile ``reader`` answers with
    its OWN options, read through its ``extends`` chain, ``delegate`` or not:
    its ``paths`` are the ones its files compile with. Every referenced config
    that may compile ``reader`` too must read the same options, since which of
    them compiles it is not told here.

    Raises :class:`_Unknown` when a reference cannot be read or lies outside
    the checkout; when the config may compile ``reader`` but names no files of
    its own (the compiler's default ``include`` would compile everything below
    it); when the options that may apply disagree; and when the config does
    not compile ``reader`` and either ``delegate`` is off or no reference may.
    """
    data = _strict_config(config)
    if "references" not in data:
        return None
    references = data["references"]
    if not isinstance(references, list):
        raise _Unknown(str(config))
    targets: list[Path] = []
    for reference in references:
        written = reference.get("path") if isinstance(reference, dict) else None
        if not isinstance(written, str):
            raise _Unknown(str(config))
        target = Path(os.path.normpath(config.parent / written))
        if target.is_dir():
            target = target / "tsconfig.json"
        if not target.is_file() or not target.resolve().is_relative_to(stop):
            raise _Unknown(str(config))
        targets.append(target)
    found: list[_Options] = []
    if _may_compile(config, data, reader, stop):
        if not _names_own_files(data):
            raise _Unknown(str(config))
        found.append(_options(config, stop, referencing=True))
    elif not delegate:
        raise _Unknown(str(config))
    for target in targets:
        if _may_compile(target, _strict_config(target), reader, stop):
            found.append(_options(target, stop))
    if not found or any(options != found[0] for options in found):
        raise _Unknown(str(config))
    return found[0]


def _names_own_files(data: dict) -> bool:
    """Whether a config lists files of its own to compile: an ``include`` of
    strings, or a ``files`` list of strings that is not empty."""
    files, include = data.get("files"), data.get("include")
    if include is not None:
        return isinstance(include, list) and all(isinstance(i, str) for i in include)
    return isinstance(files, list) and bool(files) and all(isinstance(f, str) for f in files)


def _may_compile(config: Path, data: dict, reader: Path, stop: Path) -> bool:
    """Whether ``config``'s ``files`` or ``include`` may hold ``reader``.

    Each of the two is the compiler's: the config's own, or else inherited
    through ``extends`` (:func:`_compile_lists`), each on its own and resolved
    from the config that writes it. Over-matches on purpose, since every
    config that may hold the reader has to agree: an ``include`` pattern
    counts as the directory before its first wildcard, ``exclude`` is ignored,
    and a config whose ``extends`` chain cannot be read counts.
    """
    try:
        lists = _compile_lists(config, data, stop, ())
    except (_Unknown, OSError, UnicodeDecodeError, ValueError, RuntimeError):
        return True
    target = reader.resolve()
    if not lists:
        # The compiler's default `include`: everything below the config.
        return target.is_relative_to(config.parent.resolve())
    if "files" in lists:
        files, origin = lists["files"]
        if not isinstance(files, list):
            return True
        for entry in files:
            if not isinstance(entry, str) or Path(os.path.normpath(origin / entry)).resolve() == target:
                return True
    if "include" in lists:
        include, origin = lists["include"]
        if not isinstance(include, list):
            return True
        for pattern in include:
            if not isinstance(pattern, str):
                return True
            pattern = pattern.replace("\\", "/")
            directory = origin
            if pattern.startswith(_CONFIG_DIR):
                # The directory of the config in use, wherever it is written.
                pattern, directory = "." + pattern[len(_CONFIG_DIR) :], config.parent
            literal = []
            for part in pattern.split("/"):
                if any(ch in part for ch in "*?[{$"):
                    break
                literal.append(part)
            base = Path(os.path.normpath(directory.joinpath(*literal))).resolve()
            if target == base or target.is_relative_to(base):
                return True
    return False


def _compile_lists(
    config: Path, data: dict, stop: Path, below: tuple[Path, ...]
) -> dict[str, tuple[object, Path]]:
    """``files`` and ``include`` as the compiler reads them for ``config``,
    each with the directory it resolves from: the config's own, or else the
    nearest in its ``extends`` chain to set it (an array ``extends`` merges
    left to right, so its last entry comes first). A key no config sets is
    absent. Raises :class:`_Unknown` when a link of the chain cannot be read
    (see :func:`_extended`), on a cycle, or deeper than :data:`_EXTENDS_DEPTH`."""
    found = {key: (data[key], config.parent) for key in ("files", "include") if key in data}
    if len(found) == 2:
        return found
    extends = data.get("extends", [])
    if isinstance(extends, str):
        extends = [extends]
    if not isinstance(extends, list) or not all(isinstance(e, str) for e in extends):
        raise _Unknown(str(config))
    identity = config.resolve()
    if identity in below or len(below) >= _EXTENDS_DEPTH:
        raise _Unknown(str(config))
    for name in reversed(extends):
        base = _extended(config, name, stop)
        for key, value in _compile_lists(base, _strict_config(base), stop, (*below, identity)).items():
            found.setdefault(key, value)
    return found


def _fit(specifier: str, patterns: Iterable[str]) -> tuple[str, str] | None:
    """The ``paths`` pattern the compiler picks for ``specifier``, with what
    its ``*`` stands for; None when none fits."""
    patterns = list(patterns)
    if specifier in patterns:
        return specifier, ""
    best: tuple[int, str, str] | None = None
    for pattern in patterns:
        if pattern.count("*") != 1:
            continue
        prefix, suffix = pattern.split("*")
        if (
            specifier.startswith(prefix)
            and specifier.endswith(suffix)
            and len(specifier) >= len(prefix) + len(suffix)
            and (best is None or len(prefix) > best[0])
        ):
            best = (len(prefix), pattern, specifier[len(prefix) : len(specifier) - len(suffix)])
    return None if best is None else (best[1], best[2])


def _resolve(
    reader_path: str,
    specifier: str,
    stop: Path,
    beside_declarations: bool = False,
    base_url: Callable[[str, str], bool] | None = None,
    strict: bool = True,
    solution: bool = False,
    workspace: bool = False,
) -> str | None:
    if not probable_path(specifier):
        return None  # no file has this name
    if workspace and not specifier.startswith((".", "/")):
        found = _resolve(reader_path, specifier, stop, beside_declarations, base_url, strict, solution)
        if found is not None:
            return found
        from flag_cleanup import ts_workspace

        return ts_workspace.resolve(reader_path, specifier, stop)
    reader_dir = Path(reader_path).parent
    try:
        if specifier in (".", "..") or specifier.startswith(("./", "../")):
            suffixes = _relative_suffixes(reader_dir, stop)
            hits = _candidates(os.path.normpath(reader_dir / specifier), beside_declarations, suffixes)
            return hits[0] if hits else None
        if specifier.startswith("/") or not specifier:
            return None
        options = _config(
            reader_dir, stop, strict, Path(reader_path) if solution else None, Path(reader_path), suffixed=True
        )
        if options is None:
            return None
        targets = options.targets(specifier)
        for target in targets or ():
            hits = _candidates(os.path.normpath(target), beside_declarations, options.suffixes)
            if hits:
                return hits[0]
        if targets is None and base_url is not None and options.base_url is not None:
            # No `paths` pattern fits, so the compiler tries the specifier
            # under an explicit `baseUrl` before any package. Where a pattern
            # fits and names nothing, it is left there: which of the two the
            # compiler falls back to is not worth betting a rewrite on.
            hits = _candidates(os.path.normpath(options.base_url / specifier), beside_declarations, options.suffixes)
            if hits and base_url(reader_path, specifier):
                return hits[0]
    except _Unknown:
        return None
    return None


#: :func:`_relative_suffixes` by nearest config and the state of its file.
_RELATIVE_SUFFIXES: dict[tuple[str, int, int], tuple[str, ...]] = {}


def _relative_suffixes(reader_dir: Path, stop: Path) -> tuple[str, ...]:
    """The ``moduleSuffixes`` a relative specifier resolves through: those of
    the nearest config, read past whatever :func:`_options` would refuse
    (more suffixes only refuse more, see :func:`_candidates`). ``("",)`` when
    there is no config, two side by side, or one this cannot read: a platform
    file beside the answer is refused there all the same
    (:func:`_bundler_alternative`)."""
    current = reader_dir
    while True:
        present = [current / name for name in _CONFIG_NAMES if (current / name).is_file()]
        if len(present) == 1:
            break
        if present or current == stop or current.parent == current:
            return ("",)
        current = current.parent
    try:
        stat = present[0].stat()
    except OSError:
        return ("",)
    key = (str(present[0]), stat.st_mtime_ns, stat.st_size)
    if key not in _RELATIVE_SUFFIXES:
        try:
            chain = _inheriting(present[0], stop, (), strict=False)
            suffixes, _at = _in_force(chain, "moduleSuffixes", [""])
            _RELATIVE_SUFFIXES[key] = _module_suffixes(suffixes) or ("",)
        except (_Unknown, OSError, UnicodeDecodeError, ValueError, RuntimeError):
            _RELATIVE_SUFFIXES[key] = ("",)
    return _RELATIVE_SUFFIXES[key]


def _stop_for(repo_dir: str) -> Path:
    # Asked of git once per run (:func:`flag_cleanup.source_index.run_scope`).
    from flag_cleanup.source_index import checkout_root

    return _settled("cross_file_ts.stop", (repo_dir,), lambda: Path(checkout_root(repo_dir)).resolve())


def resolve_specifier(
    reader_path: str,
    specifier: str,
    repo_dir: str,
    *,
    beside_declarations: bool = False,
    base_url: Callable[[str, str], bool] | None = None,
    solution: bool = False,
    workspace: bool = False,
) -> str | None:
    """The absolute path of the file ``specifier`` imports from ``reader_path``.

    ``None`` for a package, for anything the compiler and a runtime could read
    differently, and for anything that does not exist. The nearest
    ``tsconfig.json``/``jsconfig.json`` is looked for up to the root of the git
    checkout holding ``repo_dir``, and read with the options it inherits
    through ``extends`` (:func:`_options`). A bare specifier resolves only
    through ``paths`` (or an explicit ``baseUrl``, below), which both module
    resolution modes try first, so classic resolution's directory walk never
    changes an answer given here.

    Two readings are off unless asked for, since the key-constant
    resolution's candidate scans (:func:`enum_module_pattern`) do not account
    for them. ``beside_declarations`` takes a JavaScript file to be the answer
    where its own declaration file sits beside it (see :func:`_candidates`).
    ``base_url(reader_path, specifier)`` lets a bare specifier that no
    ``paths`` pattern fits resolve under the config's explicit ``baseUrl``,
    when it returns true: a runtime may still read such a specifier as a
    package, which only the caller can rule out. ``solution`` reads a nearest
    config that delegates through ``references`` by the configs it names
    (:func:`_solution_options`); otherwise such a config answers nothing.
    ``workspace`` lets a bare specifier nothing above resolves reach the
    source of a workspace package of the checkout
    (:func:`flag_cleanup.ts_workspace.resolve`); :func:`enum_module_pattern`
    accounts for it.
    """
    return _resolve(
        reader_path, specifier, _stop_for(repo_dir), beside_declarations, base_url, solution=solution,
        workspace=workspace,
    )


#: Every config a project can compile with, not only the two names
#: :func:`_config` looks for: `tsc -p tsconfig.app.json` is a Vite default.
_ANY_CONFIG = re.compile(r"^[tj]sconfig.*\.jsonc?$", re.IGNORECASE)


def names_package(reader_path: str, specifier: str, repo_dir: str, *, every_reading: bool = False) -> bool:
    """Whether no compiler config can read bare ``specifier`` as anything but
    a package.

    Which config compiles a file is not decidable here (a solution config's
    ``references``, a ``tsconfig.app.json`` beside the ``tsconfig.json``, a
    nested config that may or may not be the one in use), so EVERY
    ``tsconfig*.json`` and ``jsconfig*.json`` from the reader's directory up to
    the checkout root is asked, with the options it inherits through
    ``extends`` (:func:`_inheriting`). False when any of them has a ``paths``
    pattern that fits the specifier, whether or not it names a file, or a file
    under its ``baseUrl`` that answers it, and when any of them, or any config
    it extends, cannot be read for certain: unparseable, extending a package
    or a file outside the checkout, or delegating (``references``) to configs
    that cannot be read, that sit outside the checkout, or that read
    differently for the reader (:func:`_solution_options`). A config extending
    a package is read from the ``node_modules`` that holds it
    (:func:`_package_extended`); not installed, it cannot be read. Also False when a
    file answers the name in the reader's directory or one above it, which is
    where classic module resolution looks.

    ``every_reading``: a solution config whose references cannot pin the
    reader to one set of options (none of them compiles it, or several do
    and disagree) is asked under each of them and its own instead, and
    answers file when any one does. Only a test runner's question takes
    this (:func:`package_outside` with ``runner_scoped``): a test helper
    under no reference still runs, so some reading applies to it.
    """
    if not specifier or specifier.startswith((".", "/", "#")):
        return False
    reader = Path(reader_path)
    current = reader.parent
    stop = _stop_for(repo_dir)
    following = _PACKAGE_EXTENDS.set(True)
    suffixing = _SUFFIXED_READ.set(True)
    try:
        suffixes = _every_suffix(reader.parent, stop)
        while True:
            if _candidates(os.path.normpath(current / specifier), suffixes=suffixes):
                return False
            for config in sorted(current.iterdir()):
                if _ANY_CONFIG.match(config.name) and config.is_file() and _answers(
                    config, specifier, stop, reader, every_reading
                ):
                    return False
            if current == stop or current.parent == current:
                return True
            current = current.parent
    except (_Unknown, OSError, UnicodeDecodeError, ValueError):
        return False
    finally:
        _SUFFIXED_READ.reset(suffixing)
        _PACKAGE_EXTENDS.reset(following)


def _every_suffix(directory: Path, stop: Path) -> tuple[str, ...]:
    """Every ``moduleSuffixes`` entry any ``tsconfig*``/``jsconfig*`` from
    ``directory`` up to ``stop`` sets, through its ``extends`` chain, with
    ``""`` first: what a lookup beside the reader probes when the config in
    force cannot be told. Raises :class:`_Unknown` for a config that cannot
    be read, or whose ``moduleSuffixes`` is not a list of suffixes."""
    found: list[str] = [""]
    current = directory.resolve()
    while True:
        for config in sorted(current.iterdir()):
            if _ANY_CONFIG.match(config.name) and config.is_file():
                try:
                    chain = _inheriting(config, stop, (), strict=False)
                except (OSError, UnicodeDecodeError, ValueError, RuntimeError) as error:
                    raise _Unknown(str(config)) from error
                written, _at = _in_force(chain, "moduleSuffixes", [""])
                read = _module_suffixes(written)
                if read is None:
                    raise _Unknown(str(config))
                for suffix in read:
                    if suffix not in found:
                        found.append(suffix)
        if current == stop or current.parent == current or not current.is_relative_to(stop):
            return tuple(found)
        current = current.parent


def package_scope(reader_path: str, specifier: str, repo_dir: str) -> str | None:
    """The directory of the ``package.json`` a runtime looks bare
    ``specifier`` up from, when ``reader_path``'s compiler can read it only as
    a package; ``None`` otherwise.

    The nearest config, read as :func:`resolve_specifier` reads it with
    ``solution``, must have no ``paths`` pattern that fits the specifier and
    no ``baseUrl`` file that answers it, and no directory from the reader's
    up to that ``package.json`` may hold a file answering it (classic
    resolution) or, below the package's own, a ``node_modules`` (a nearer
    install). Two importers with one scope then load one module for it.
    """
    if not specifier or specifier.startswith((".", "/")):
        return None
    reader = Path(reader_path)
    stop = _stop_for(repo_dir)
    try:
        options = _config(reader.parent, stop, True, reader)
        if options is not None and (
            options.targets(specifier) is not None
            or options.base_url is not None
            and _candidates(os.path.normpath(options.base_url / specifier))
        ):
            return None
        current = reader.parent.resolve()
        while True:
            if _candidates(os.path.normpath(current / specifier)):
                return None
            if (current / "package.json").is_file():
                return str(current)
            if os.path.lexists(current / "node_modules") or current == stop or current.parent == current:
                return None
            current = current.parent
    except (_Unknown, OSError):
        return None


def _answers(config: Path, specifier: str, stop: Path, reader: Path, every_reading: bool = False) -> bool:
    """Whether ``config`` can read ``specifier`` as a file; raises
    :class:`_Unknown` when that cannot be told.

    A solution config (``references``) is read through the configs it names
    for ``reader`` (:func:`_solution_options`), the way :func:`resolve_specifier`
    reads it with ``solution``, so the two cannot disagree about it.

    ``every_reading`` (see :func:`names_package`): when that cannot pin the
    reader to one reading, ask every reading the solution can apply.
    """
    try:
        options = _solution_options(config, reader, stop)
        readings = [options if options is not None else _options(config, stop)]
    except _Unknown:
        if not every_reading:
            raise
        # Which config compiles the reader cannot be told: none of the
        # references includes it (a test or script directory beside a Vite
        # app's `src`), or several do and read differently. This question
        # only asks whether SOME reading makes the name a file, so ask every
        # reading the solution can apply, its own options and each
        # reference's, and answer yes when any one does. A reference that
        # cannot be read, or lies outside the checkout, still raises.
        readings = _every_reading(config, stop)
    for options in readings:
        if options.targets(specifier) is not None:
            return True
        if options.base_url is not None and _candidates(
            os.path.normpath(options.base_url / specifier), suffixes=options.suffixes
        ):
            return True
    return False


def _every_reading(config: Path, stop: Path) -> list[_Options]:
    """``config``'s own options and those of every config its ``references``
    name, for :func:`_answers`. Raises :class:`_Unknown` for whatever
    :func:`_referencing_options` would refuse about a reference itself."""
    data = _strict_config(config)
    references = data.get("references")
    if not isinstance(references, list):
        raise _Unknown(str(config))
    readings = [_options(config, stop, referencing=True)]
    for reference in references:
        written = reference.get("path") if isinstance(reference, dict) else None
        if not isinstance(written, str):
            raise _Unknown(str(config))
        target = Path(os.path.normpath(config.parent / written))
        if target.is_dir():
            target = target / "tsconfig.json"
        if not target.is_file() or not target.resolve().is_relative_to(stop):
            raise _Unknown(str(config))
        readings.append(_options(target, stop))
    return readings


#: The options naming what a classic-runtime JSX element and fragment call.
JSX_FACTORY_OPTIONS = ("jsxFactory", "jsxFragmentFactory")


def jsx_factories(reader_path: str, repo_dir: str) -> dict[str, frozenset[str | None]]:
    """Each of :data:`JSX_FACTORY_OPTIONS`, as the configs nearest
    ``reader_path`` set it, read through their ``extends`` chains.

    The nearest configs are every ``tsconfig*.json`` and ``jsconfig*.json`` in
    the first directory holding one, from the reader's up to the checkout
    root: which of them compiles the file is not decidable here (see
    :func:`names_package`). ``None`` among the values stands for the compiler's
    default. It is there when no config is found, when one leaves the option
    unset or sets it to anything but a string, and when one or a config it
    extends cannot be read: the caller keeps an import for every name in the
    answer, so an answer too wide costs a missed tidy and one too narrow
    breaks the build.
    """
    values: dict[str, set[str | None]] = {option: set() for option in JSX_FACTORY_OPTIONS}
    try:
        current = Path(reader_path).resolve().parent
        stop = _stop_for(repo_dir)
        while True:
            configs = sorted(c for c in current.iterdir() if _ANY_CONFIG.match(c.name) and c.is_file())
            if configs or current == stop or current.parent == current:
                break
            current = current.parent
    except (OSError, RuntimeError):
        # RuntimeError: a symlink loop, from `Path.resolve`. A config that
        # cannot be looked for may be the nearest, so none farther is used.
        return {option: frozenset({None}) for option in JSX_FACTORY_OPTIONS}
    for config in configs:
        chain = _loose_chain(config, stop, ())
        for option in JSX_FACTORY_OPTIONS:
            for options in chain:
                if options is None:
                    # An unreadable link could set it: its default stands in,
                    # and what a later link sets is read on as well.
                    values[option].add(None)
                    continue
                if option in options:
                    value = options[option]
                    values[option].add(value if isinstance(value, str) else None)
                    break
            else:
                values[option].add(None)
    return {option: frozenset(found or {None}) for option, found in values.items()}


#: The ``jsx`` settings of the automatic runtime, lowercased as the compiler
#: compares them: an element calls a function the compiler imports itself.
AUTOMATIC_JSX = frozenset({"react-jsx", "react-jsxdev"})

#: What reaches a module's top-level bindings by NAME from another file, as code
#: spells it: babel-plugin-rewire's API on a module (`__RewireAPI__`, `__Rewire__`,
#: `__ResetDependency__`, `__GetDependency__`, and the calls `__get__(`, `__set__(`,
#: `__with__(`), and a load of the `rewire` package or the plugin itself
#: (`require("rewire")`, `import … from "rewire"`, `import("babel-plugin-rewire")`).
#: Never the bare word: "nor rewire this resource's state" in a comment and an
#: `it("should rewire graph")` title are not a use.
_REWIRE = re.compile(
    rb"__(?:RewireAPI|Rewire|ResetDependency|GetDependency)__"
    rb"|__(?:get|set|with)__\s*\("
    rb"|(?:\brequire|\bimport)\s*\(\s*['\"`](?:babel-plugin-)?rewire['\"`]\s*\)"
    rb"|\b(?:from|import)\s*['\"](?:babel-plugin-)?rewire['\"]"
)
#: The packages whose presence in a manifest's dependencies is a use.
_REWIRE_PACKAGES = frozenset({"rewire", "babel-plugin-rewire"})
_DEPENDENCY_KEYS = ("dependencies", "devDependencies", "peerDependencies", "optionalDependencies")
#: Every suffix a TypeScript-family reader of a module can sit in.
_REFLECTION_SUFFIXES = (
    frozenset({".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs"})
    | source_index.COMPONENT_SUFFIXES
    | source_index.PAGE_SUFFIXES
)


def _is_babel_config(name: str) -> bool:
    """A Babel config file: ``.babelrc`` and ``.babelrc.*``, ``babel.config.*``."""
    return name == ".babelrc" or name.startswith((".babelrc.", "babel.config."))


def _manifest_uses_rewire(data: bytes) -> bool:
    """Whether a ``package.json`` depends on `rewire` or `babel-plugin-rewire`, or its
    ``"babel"`` key names `rewire`. One that does not parse answers yes."""
    try:
        manifest = json.loads(data)
    except ValueError:
        return True
    if not isinstance(manifest, dict):
        return True
    for key in _DEPENDENCY_KEYS:
        dependencies = manifest.get(key)
        if isinstance(dependencies, dict) and _REWIRE_PACKAGES & set(dependencies):
            return True
    return "babel" in manifest and "rewire" in json.dumps(manifest["babel"])


def _config_mentions_rewire(root: str) -> bool:
    """Whether any ``package.json`` in the checkout uses rewire
    (:func:`_manifest_uses_rewire`) or any Babel config spells ``rewire`` (as text:
    those files are small and only configure Babel). Every directory is walked but
    ``node_modules`` and ``.git``; an unreadable file answers yes."""
    for directory, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in ("node_modules", ".git")]
        for name in filenames:
            manifest = name == "package.json"
            if not manifest and not _is_babel_config(name):
                continue
            try:
                data = (Path(directory) / name).read_bytes()
            except OSError:
                return True
            if _manifest_uses_rewire(data) if manifest else b"rewire" in data:
                return True
    return False


def module_scope_reflection(repo_dir: str) -> bool:
    """Whether anything in the checkout may reach a module's top-level binding
    by name from another file, so that one file's spellings no longer prove the
    binding unused: a source calling the rewire API or loading the `rewire` package
    (``_REWIRE``), a ``package.json`` depending on `rewire` or `babel-plugin-rewire`
    or naming it in its `"babel"` key, or a Babel config naming it. Answered
    once per run. A file that cannot be read answers yes: the question is what a
    deletion may rely on, and doubt keeps the binding. Not seen: rewire turned on
    only inside a third-party preset or a config outside the checkout."""
    memo = source_index.run_memo("module_scope_reflection")
    root = source_index.checkout_root(repo_dir)
    if memo is not None and root in memo:
        return memo[root]
    found = _config_mentions_rewire(root)
    if not found:
        for source in source_index.files(repo_dir, _REFLECTION_SUFFIXES, with_ignored=True):
            try:
                data = source.path.read_bytes()
            except OSError:
                found = True
                break
            if _REWIRE.search(data):
                found = True
                break
    if memo is not None:
        memo[root] = found
    return found


def jsx_automatic(reader_path: str, repo_dir: str) -> bool:
    """Whether every config that may compile ``reader_path`` sets ``jsx`` to
    the automatic runtime (:data:`AUTOMATIC_JSX`), read through its
    ``extends`` chain.

    The configs are those :func:`jsx_factories` reads, narrowed to the ones
    whose ``files`` or ``include`` may hold the reader (:func:`_may_compile`,
    which over-matches): a solution config compiling nothing and a build
    script's config beside the app's do not count. False when none may
    compile it, when one leaves ``jsx`` unset or sets anything else, and when
    one or a config it extends cannot be read: the caller keeps imports a
    classic-runtime element could read unless this is True, so an answer
    wrongly False costs a missed tidy and one wrongly True breaks the build.
    """
    try:
        reader = Path(reader_path).resolve()
        current = reader.parent
        stop = _stop_for(repo_dir)
        while True:
            configs = sorted(c for c in current.iterdir() if _ANY_CONFIG.match(c.name) and c.is_file())
            if configs or current == stop or current.parent == current:
                break
            current = current.parent
        compiling = []
        for config in configs:
            data = json.loads(_strip_jsonc(config.read_text(encoding="utf-8")))
            if not isinstance(data, dict):
                return False
            if _may_compile(config, data, reader, stop):
                compiling.append(config)
    except (OSError, UnicodeDecodeError, ValueError, RuntimeError):
        return False
    if not compiling:
        return False
    for config in compiling:
        for options in _loose_chain(config, stop, ()):
            if options is None:
                return False
            if "jsx" in options:
                value = options["jsx"]
                if not isinstance(value, str) or value.lower() not in AUTOMATIC_JSX:
                    return False
                break
        else:
            return False
    return True


def _loose_chain(config: Path, stop: Path, below: tuple[Path, ...]) -> list[dict | None]:
    """``config``'s ``compilerOptions`` and those of every config it
    ``extends``, nearest first as :func:`_inheriting` orders them, with None
    standing for each link that cannot be read or followed (a package, a
    missing file, a cycle) rather than failing the whole chain."""
    try:
        identity = config.resolve()
        if identity in below or len(below) >= _EXTENDS_DEPTH:
            return [None]
        data = json.loads(_strip_jsonc(config.read_text(encoding="utf-8")))
    except (OSError, UnicodeDecodeError, ValueError, RuntimeError):
        return [None]
    if not isinstance(data, dict):
        return [None]
    options = data.get("compilerOptions", {})
    extends = data.get("extends", [])
    if isinstance(extends, str):
        extends = [extends]
    chain: list[dict | None] = [options if isinstance(options, dict) else None]
    if not isinstance(extends, list):
        return [*chain, None]
    for name in reversed(extends):
        try:
            extended = _extended(config, name, stop) if isinstance(name, str) else None
        except (_Unknown, OSError, RuntimeError):
            extended = None
        chain.extend([None] if extended is None else _loose_chain(extended, stop, (*below, identity)))
    return chain


#: The template TypeScript 5.5 replaces, at the start of a path option, with
#: the directory of the config a project is compiled with.
_CONFIG_DIR = "${configDir}"

#: How many configs deep an ``extends`` chain is followed before it counts as
#: unreadable.
_EXTENDS_DEPTH = 16


def _inheriting(
    config: Path, stop: Path, below: tuple[Path, ...], strict: bool = True, referencing: bool = False
) -> list[tuple[Path, dict]]:
    """``config``'s ``compilerOptions`` and those of every config it
    ``extends``, nearest first: the first that sets an option sets it.

    An array ``extends`` merges left to right, so its last entry comes first.
    Raises :class:`_Unknown` when any config in the chain cannot be read for
    certain, delegates (``references``), or extends what :func:`_extended`
    cannot follow, and on a cycle or a chain deeper than
    :data:`_EXTENDS_DEPTH`. ``below`` is the chain that led here, so a base
    two configs share is not taken for a cycle. Not ``strict``,
    ``references``, a repeated key and U+2028/U+2029 are read past (see
    :func:`_options`). ``referencing`` reads past ``references`` on
    ``config`` alone, never on a config it extends.
    """
    identity = config.resolve()
    if identity in below or len(below) >= _EXTENDS_DEPTH:
        raise _Unknown(str(config))
    text = config.read_text(encoding="utf-8")
    if strict and ("\u2028" in text or "\u2029" in text):
        # The compiler ends a line comment there; `_strip_jsonc` does not.
        raise _Unknown(str(config))
    data = json.loads(_strip_jsonc(text), object_pairs_hook=_no_repeats if strict else None)
    if not isinstance(data, dict) or (strict and "references" in data and not referencing):
        raise _Unknown(str(config))
    options = data.get("compilerOptions", {})
    extends = data.get("extends", [])
    if isinstance(extends, str):
        extends = [extends]
    if (
        not isinstance(options, dict)
        or not isinstance(extends, list)
        or not all(isinstance(e, str) for e in extends)
    ):
        raise _Unknown(str(config))
    chain = [(config, options)]
    for name in reversed(extends):
        audited = _audited_chain(config, name, stop)
        chain.extend(
            audited if audited is not None else _inheriting(_extended(config, name, stop), stop, (*below, identity), strict)
        )
    return chain


def _audited_chain(
    config: Path, name: str, stop: Path, directories: list[Path] | None = None, depth: int = 0
) -> list[tuple[Path, dict]] | None:
    """The chain an ``extends`` of a package the checkout does not hold reads
    through, from the published config audited for the one version its
    lockfiles pin (:func:`flag_cleanup.ts_config_audits.locked_audit`); None
    when :func:`_extended` follows ``name`` instead (a relative path, a
    workspace package, or an installed package while
    :func:`names_package` asks).

    Raises :class:`_Unknown` when the package or the version the lockfiles
    pin is not audited, as for any package before; for a subpath the audit
    does not list; and for an audited config that sets an option holding a
    path, which would resolve inside the uninstalled package. Each config in
    the chain is keyed by its path inside the package, under the checkout's
    ``node_modules``, where no file is read. While :func:`names_package`
    asks, an installed package is read from its install
    (:func:`_package_extended`) and one that is not from its audit.
    """
    spec = name.replace("\\", "/")
    if spec.startswith(("./", "../")):
        return None
    if _PACKAGE_EXTENDS.get() and _installed_extends(config, spec, stop):
        return None
    if directories is None:
        if _workspace_extended(config, spec, stop) is not None:
            return None
        directories = []
        current = config.parent.resolve()
        while current.is_relative_to(stop):
            directories.append(current)
            if current == stop or current.parent == current:
                break
            current = current.parent
    if depth >= _EXTENDS_DEPTH:
        raise _Unknown(name)
    from flag_cleanup import ts_config_audits

    package, subpath = _extends_package(spec)
    entry = ts_config_audits.locked_audit(package, directories)
    if entry is None or subpath not in entry.subpaths:
        raise _Unknown(name)
    home = stop / "node_modules" / package
    chain: list[tuple[Path, dict]] = []
    file = entry.subpaths[subpath]
    for _ in range(_EXTENDS_DEPTH):
        audited = entry.configs[file]
        options = audited["compilerOptions"]
        if ts_config_audits.PATH_OPTIONS & options.keys():
            raise _Unknown(name)
        chain.append((home / file, options))
        inner = list(audited["extends"])
        if not inner:
            return chain
        if len(inner) > 1:
            raise _Unknown(name)
        written = inner[0]
        if not written.startswith(("./", "../")):
            below = _audited_chain(home / file, written, stop, directories, depth + 1)
            if below is None:
                raise _Unknown(name)
            chain.extend(below)
            return chain
        file = os.path.normpath(os.path.join(os.path.dirname(file), written))
        if file not in entry.configs:
            file = f"{file}.json"
        if file not in entry.configs:
            raise _Unknown(name)
    raise _Unknown(name)


def _installed_extends(config: Path, spec: str, stop: Path) -> bool:
    """Whether a ``node_modules`` from ``config``'s directory up to ``stop``
    holds the package an ``extends`` names (:func:`_package_extended`'s
    lookup); True for a name that cannot be a package, which that then
    refuses."""
    try:
        package, _subpath = _extends_package(spec)
    except _Unknown:
        return True
    directory = config.parent.resolve()
    while True:
        if (directory / "node_modules" / package).exists():
            return True
        if directory == stop or directory.parent == directory or not directory.is_relative_to(stop):
            return False
        directory = directory.parent


def _no_repeats(pairs: list[tuple[str, object]]) -> dict:
    """A JSON object, refusing a repeated key: the compiler merges two
    ``compilerOptions`` objects where a JSON reader keeps the last."""
    data = dict(pairs)
    if len(data) != len(pairs):
        raise _Unknown("a repeated key")
    return data


def _extended(config: Path, name: str, stop: Path) -> Path:
    """The config file ``config``'s ``extends`` entry ``name`` names.

    A relative path is followed as the compiler reads it: from ``config``'s
    directory, with ``.json`` added when the name as written is not a file
    and does not end in it. A package is followed when it is a workspace
    package of the checkout that the package manager surely links for
    ``config`` (:func:`_workspace_extended`). Any other package lives in a
    ``node_modules`` the checkout does not hold (read from it only while
    :func:`names_package` asks: :func:`_package_extended`), and an absolute
    path is not followed; both raise :class:`_Unknown`, as does a file that
    is missing or outside the checkout.
    """
    spec = name.replace("\\", "/")
    if not spec.startswith(("./", "../")):
        found = _workspace_extended(config, spec, stop)
        if found is not None:
            return found
        if _PACKAGE_EXTENDS.get():
            return _package_extended(config, spec, stop)
        raise _Unknown(name)
    target = Path(os.path.normpath(config.parent / spec))
    if not target.is_file() and not spec.endswith(".json"):
        target = target.with_name(f"{target.name}.json")
    if not target.is_file() or not target.resolve().is_relative_to(stop):
        raise _Unknown(name)
    return target


#: Set while :func:`names_package` asks: every config's ``moduleSuffixes`` is
#: read (:func:`_options`) rather than refused, because the question probes
#: every file a ``baseUrl`` or ``paths`` reading could land on through those
#: suffixes (:func:`_answers`), and a bare package name is never
#: suffix-resolved into the checkout.
_SUFFIXED_READ: ContextVar[bool] = ContextVar("suffixed_read", default=False)


#: Set while :func:`names_package` asks: an ``extends`` naming a package is
#: read from the ``node_modules`` that holds it (:func:`_package_extended`).
_PACKAGE_EXTENDS: ContextVar[bool] = ContextVar("package_extends", default=False)


def _package_extended(config: Path, spec: str, stop: Path) -> Path:
    """The installed config an ``extends`` of a package (``astro/tsconfigs/strict``)
    names, looked up as the compiler does: the nearest ``node_modules`` above
    ``config`` holding the package, through its ``exports`` when it has them
    (an exact key, or one ``*`` pattern, to a string target), else the
    subpath as a file, then with ``.json``. A package named alone needs no
    ``tsconfig`` field and reads its ``tsconfig.json``. Raises
    :class:`_Unknown` when the package is not installed, cannot be read, or
    lands outside the checkout: a checkout with no install holds."""
    package, subpath = _extends_package(spec)
    directory = config.parent.resolve()
    while True:
        home = directory / "node_modules" / package
        if (home / "package.json").is_file():
            break
        if directory == stop or directory.parent == directory or not directory.is_relative_to(stop):
            raise _Unknown(spec)
        directory = directory.parent
    try:
        manifest = json.loads((home / "package.json").read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        raise _Unknown(spec) from None
    return _config_in_package(home, manifest, subpath, spec, stop)


def _extends_package(spec: str) -> tuple[str, str]:
    """``(package, subpath)`` of an ``extends`` naming a package
    (``("@a/b", "c/d.json")`` for ``@a/b/c/d.json``); raises
    :class:`_Unknown` for anything that cannot be one."""
    parts = spec.split("/")
    if not spec or spec.startswith(("/", "#")) or ":" in spec or any(p in ("", ".", "..") for p in parts):
        raise _Unknown(spec)
    count = 2 if spec.startswith("@") else 1
    if len(parts) < count:
        raise _Unknown(spec)
    return "/".join(parts[:count]), "/".join(parts[count:])


def _workspace_extended(config: Path, spec: str, stop: Path) -> Path | None:
    """The config file an ``extends`` of a workspace package of the checkout
    names (``"lago-configs/tsconfig"``, ``"@acme/tsconfig/base.json"``), read
    as the compiler reads the linked package: at its real path, through its
    ``exports`` as :func:`_config_in_package` reads them. None when the name
    is no such package or the link is not certain
    (:func:`flag_cleanup.ts_workspace.extended_package`); raises
    :class:`_Unknown` when it is, but the file cannot be told."""
    from flag_cleanup import ts_workspace

    # Manifests, links and configs: the run writes none of them.
    memo = source_index.run_memo("ts_workspace_extends")
    key = (str(config), spec, stop)
    if memo is not None and key in memo:
        found = memo[key]
        if isinstance(found, _Unknown):
            raise found
        return found
    try:
        package, subpath = _extends_package(spec)
    except _Unknown:
        found = None
    else:
        linked = ts_workspace.extended_package(config, package, stop)
        try:
            found = None if linked is None else _config_in_package(linked[0].resolve(), linked[1], subpath, spec, stop)
        except _Unknown as error:
            found = error
    if memo is not None:
        memo[key] = found
    if isinstance(found, _Unknown):
        raise found
    return found


def _config_in_package(home: Path, manifest: object, subpath: str, spec: str, stop: Path) -> Path:
    """The config file ``subpath`` names in the package at ``home``, looked
    up as the compiler does for an ``extends``: through ``exports`` when the
    manifest has them (an exact key, or the one ``*`` pattern that fits, to a
    string target; a conditions object or an array is not read), else the
    subpath with ``.json`` added unless it ends in it (not read when the name
    as written, or with ``.js``, is a file too, or when ``typesVersions`` may
    map it). A package named alone reads its ``tsconfig.json`` when it has no
    ``tsconfig`` field, no ``main`` but one naming that file, and no
    ``index.js``/``.json``/``.node`` (which Node's ``require.resolve`` takes
    first). Raises
    :class:`_Unknown` for anything else, and for a file that is missing or
    outside the package or the checkout."""
    if not isinstance(manifest, dict):
        raise _Unknown(spec)
    exports = manifest.get("exports")
    if exports is None and "typesVersions" in manifest:
        raise _Unknown(spec)  # the compiler maps the subpath through it first
    if exports is not None:
        if not isinstance(exports, dict) or not all(isinstance(k, str) and k.startswith(".") for k in exports):
            raise _Unknown(spec)
        key = "./" + subpath if subpath else "."
        target: object = exports.get(key)
        if target is None:
            fits = [k for k in exports if k.count("*") == 1 and key.startswith(k.split("*")[0]) and key.endswith(k.split("*")[1])
                    and len(key) >= len(k) - 1]
            if len(fits) != 1:
                raise _Unknown(spec)
            star = key[len(fits[0].split("*")[0]): len(key) - len(fits[0].split("*")[1])]
            pattern = exports[fits[0]]
            target = pattern.replace("*", star) if isinstance(pattern, str) and pattern.count("*") == 1 else None
        if not isinstance(target, str) or not target.startswith("./") or ".." in target.split("/"):
            raise _Unknown(spec)
        found = Path(os.path.normpath(home / target))
    elif subpath:
        found = Path(os.path.normpath(home / subpath))
        if not subpath.endswith(".json"):
            # The compiler adds `.json`; Node's `require.resolve` (which
            # `vite-tsconfig-paths` reads extends with) tries the name as
            # written and with `.js` first. Both must land on one file.
            if found.is_file() or found.with_name(f"{found.name}.js").is_file():
                raise _Unknown(spec)
            found = found.with_name(f"{found.name}.json")
    else:
        if "tsconfig" in manifest:
            raise _Unknown(spec)
        found = home / "tsconfig.json"
        # Node's `require.resolve` (tsconfck tries it first) loads the
        # package's `main`, else its `index.js`/`.json`/`.node`.
        main = manifest.get("main")
        if main is not None and not (
            isinstance(main, str) and Path(os.path.normpath(home / main)) == Path(os.path.normpath(found))
        ):
            raise _Unknown(spec)
        if any((home / f"index{suffix}").is_file() for suffix in (".js", ".json", ".node")):
            raise _Unknown(spec)
    if not found.is_file() or not found.resolve().is_relative_to(stop) or not found.resolve().is_relative_to(home.resolve()):
        raise _Unknown(spec)
    # The compiler reads an extended config at its real path, so a relative
    # option in it (`paths`, `baseUrl`, `include`) is read from where the
    # file is, not from the `node_modules` link to it.
    return found.resolve()


def _in_force(chain: list[tuple[Path, dict]], option: str, default: object) -> tuple[object, Path | None]:
    """The value of ``option`` the first config in ``chain`` to set it gives,
    with that config; ``default`` and None when none sets it. An option set to
    ``null`` raises :class:`_Unknown`: whether that clears an inherited value or
    leaves it in force is not worth betting a deletion on."""
    for config, options in chain:
        if option in options:
            if options[option] is None:
                raise _Unknown(str(config))
            return options[option], config
    return default, None


# --- what the reader binds --------------------------------------------------------


@dataclass(frozen=True)
class _Binding:
    """One import or require that introduces a local name."""

    node: Node
    local: str
    #: The declaration a named binding is of; None for a namespace or a name
    #: that is not one of the declarations.
    declaration: xk.KeyDeclaration | None
    #: The declaring module a namespace binding is of.
    namespace_of: str | None
    #: A value binding at the top of the file: what a proof needs, besides
    #: being the ONLY binding of its name.
    provable: bool
    type_only: bool = False
    #: A require of the declaring file through a `require` the file binds
    #: itself: whatever it returns, it is not proven to be that module.
    require_rebound: bool = False
    #: A form the reader rules cannot clean up after: the declaration's name
    #: would survive the fold in the file, naming an export the run deletes.
    unsupported: bool = False
    #: The file a named import resolves to, whatever it is.
    module: str | None = None
    #: A named import or destructured require of an enum holding a key:
    #: ``Flags`` in ``Flags.EnableX``. (module, enum name).
    enum_of: tuple[str, str] | None = None


def _string_value(node: Node | None) -> str | None:
    """The text of a plain string literal; None for one with escapes or none."""
    if node is None or node.type != "string":
        return None
    parts = node.named_children
    if not parts:
        return ""
    if len(parts) != 1 or parts[0].type != "string_fragment":
        return None
    return _text(parts[0])


def _import_bindings(
    statement: Node,
    resolve,
    declared: dict[tuple[str, str], xk.KeyDeclaration],
    modules: frozenset[str],
    enums: dict[tuple[str, str], dict[str, xk.KeyDeclaration]],
    through=None,
    through_enum=None,
) -> list[_Binding]:
    top = statement.parent is not None and statement.parent.type == "program"
    type_only = any(c.type == "type" for c in statement.children)
    spec = _string_value(statement.child_by_field_name("source"))
    module = resolve(spec) if spec is not None else None
    found: list[_Binding] = []
    for part in statement.named_children:
        if part.type == "import_require_clause":
            name = next((c for c in part.named_children if c.type == "identifier"), None)
            if name is not None:
                found.append(_Binding(name, _text(name), None, None, False))
            continue
        if part.type != "import_clause":
            continue
        for clause in part.named_children:
            if clause.type == "identifier":  # a default import
                decl = declared.get((module, DEFAULT_NAME)) if module is not None else None
                if decl is None and through is not None and module is not None:
                    decl = through(module, DEFAULT_NAME)
                found.append(
                    _Binding(
                        clause,
                        _text(clause),
                        decl,
                        None,
                        top and not type_only and decl is not None,
                        type_only,
                        module=module,
                    )
                )
            elif clause.type == "namespace_import":
                name = next((c for c in clause.named_children if c.type == "identifier"), None)
                if name is None:
                    continue
                ours = module if module in modules else None
                found.append(
                    _Binding(name, _text(name), None, ours, top and not type_only and ours is not None, type_only)
                )
            elif clause.type == "named_imports":
                for specifier in clause.named_children:
                    if specifier.type != "import_specifier":
                        continue
                    imported = specifier.child_by_field_name("name")
                    alias = specifier.child_by_field_name("alias")
                    local = alias if alias is not None else imported
                    if imported is None or local is None or local.type != "identifier":
                        continue
                    spec_type_only = type_only or any(c.type == "type" for c in specifier.children)
                    decl = (
                        declared.get((module, _text(imported)))
                        if module is not None and imported.type == "identifier"
                        else None
                    )
                    if decl is None and through is not None and imported.type == "identifier":
                        decl = through(module, _text(imported))
                    enum_of = (
                        (module, _text(imported))
                        if decl is None and module is not None and (module, _text(imported)) in enums
                        else None
                    )
                    if enum_of is None and decl is None and through_enum is not None and imported.type == "identifier":
                        enum_of = through_enum(module, _text(imported))
                    found.append(
                        _Binding(
                            local,
                            _text(local),
                            decl,
                            None,
                            top and not spec_type_only and (decl is not None or enum_of is not None),
                            spec_type_only,
                            module=module,
                            enum_of=enum_of,
                        )
                    )
    return found


def _require_bindings(
    declarator: Node,
    resolve,
    declared: dict[tuple[str, str], xk.KeyDeclaration],
    modules: frozenset[str],
    require_is_global: bool,
    enums: dict[tuple[str, str], dict[str, xk.KeyDeclaration]],
    through=None,
    through_enum=None,
) -> list[_Binding]:
    value = declarator.child_by_field_name("value")
    if value is None or value.type != "call_expression":
        return []
    function = value.child_by_field_name("function")
    args = value.child_by_field_name("arguments")
    if function is None or function.type != "identifier" or _text(function) != "require":
        return []
    if args is None or len(args.named_children) != 1:
        return []
    spec = _string_value(args.named_children[0])
    module = resolve(spec) if spec is not None else None
    # `modules` holds the enums' files as well. Any other module is a barrel
    # when it re-exports one of our names: only a destructuring of it is read
    # (`const { X } = require("./barrel")`); the module object itself is not.
    barrel = module is not None and module not in modules
    target = declarator.child_by_field_name("name")
    if module is None or (barrel and (through is None or target is None or target.type != "object_pattern")):
        return []
    if barrel and any(c.type in ("rest_pattern", "object_assignment_pattern") for c in target.named_children):
        return []  # a rest takes the names the run deletes; a default is a second read
    lexical = declarator.parent
    provable = (
        require_is_global
        and lexical is not None
        and lexical.type == "lexical_declaration"
        and any(c.type == "const" for c in lexical.children)
        and lexical.parent is not None
        and lexical.parent.type == "program"
    )
    found: list[_Binding] = []
    if target is None:
        return found
    rebound = not require_is_global

    def declaration(name: str) -> xk.KeyDeclaration | None:
        found_decl = declared.get((module, name))
        if found_decl is None and barrel:
            found_decl = through(module, name)
        return found_decl

    def enum_named(name: str) -> tuple[str, str] | None:
        if (module, name) in enums:
            return (module, name)
        return through_enum(module, name) if barrel and through_enum is not None else None
    if target.type == "identifier":
        found.append(_Binding(target, _text(target), None, module, provable, require_rebound=rebound))
    elif target.type == "object_pattern":
        for prop in target.named_children:
            if prop.type == "shorthand_property_identifier_pattern":
                decl = declaration(_text(prop))
                enum_of = enum_named(_text(prop)) if decl is None else None
                if barrel and decl is None and enum_of is None:
                    continue
                found.append(
                    _Binding(
                        prop,
                        _text(prop),
                        decl,
                        None,
                        provable and (decl is not None or enum_of is not None),
                        require_rebound=rebound,
                        enum_of=enum_of,
                    )
                )
            elif prop.type == "pair_pattern":
                key = prop.child_by_field_name("key")
                local = prop.child_by_field_name("value")
                if key is None or local is None or local.type != "identifier":
                    continue
                decl = declaration(_text(key)) if key.type == "property_identifier" else None
                # `{ NAME: X }`: the fold removes the read of `X`, and nothing
                # removes `NAME:` from the pattern, so the file would go on
                # naming an export the same run deletes. An enum is never
                # deleted, so `{ Flags: F }` names nothing that goes away.
                enum_of = enum_named(_text(key)) if decl is None and key.type == "property_identifier" else None
                if barrel and decl is None and enum_of is None:
                    continue
                found.append(
                    _Binding(
                        local,
                        _text(local),
                        decl,
                        None,
                        provable and (decl is not None or enum_of is not None),
                        require_rebound=rebound,
                        unsupported=decl is not None,
                        enum_of=enum_of,
                    )
                )
    return found


def _within(node: Node, kinds: tuple[str, ...]) -> Node | None:
    parent = node.parent
    while parent is not None:
        if parent.type in kinds:
            return parent
        parent = parent.parent
    return None


def _is_read(argument: Node, accessors: frozenset[str], *, positioned: bool = True, holder: bool = False) -> bool:
    """The key of a call the reader rules rewrite.

    Mirrors `key_const._ts_is_removable_read` and the seeds in `ts.toml`: no
    optional call, no optional member callee, and `getBooleanValue` only under
    an `await`. The key is the first argument, or the argument at the index a
    positioned accessor (``get[1]``) names; ``positioned=False`` for a key that
    has no positioned reader rule (an enum entry's). A ``holder`` (a
    constructed object holding the key) is read by a configured accessor
    only: an SDK call takes the key itself.
    """
    if ts_flag_maps.is_flag_map_read(argument):
        # `flags[KEY]` for a `flag-maps` name, in a position the reader rules fold.
        return not holder
    if ts_saga_calls.is_saga_read(argument, accessors):
        # `yield call(accessor, KEY)`, redux-saga's (`ts_saga_calls`).
        return not holder
    if ts_defaults_tables.is_proven_entry_key(argument):
        # `[KEY]: false` forcing the flag off in a listed map, deleted with a
        # flag removed as off (`ts_forced_off`).
        return not holder
    slot = ts_syntax.read_slot(argument)
    if slot is None:
        return False
    call, index = slot
    if (index and not positioned and not isinstance(index, str)) or call.type != "call_expression":
        return False
    if isinstance(index, str):
        if ts_syntax.declined_by_object_key_rules(call, index):
            return False
    elif ts_syntax.declined_by_const_rules(call, positioned=bool(index)):
        return False
    function = call.child_by_field_name("function")
    if function is None:
        return False
    if function.type == "member_expression":
        if ts_syntax.chain_is_optional(function):
            return False
        function = function.child_by_field_name("property")
    if function is None or function.type not in ("identifier", "property_identifier"):
        return False
    callee = _text(function)
    if index:
        return rule_synthesis.positions_of(accessors).get(callee) == index
    if callee not in accessors and (holder or callee not in _READ_CALLEES):
        return False
    if callee in _AWAITED_ONLY_CALLEES and callee not in accessors:
        parent = call.parent
        return parent is not None and parent.type == "await_expression"
    return True


def _literal(node: Node | None) -> str | None:
    """A plain string's text, or a template literal's with nothing substituted."""
    if node is not None and node.type == "template_string":
        parts = node.named_children
        if not parts:
            return ""
        if len(parts) == 1 and parts[0].type == "string_fragment":
            return _text(parts[0])
        return None
    return _string_value(node)


def _is_take(node: Node | None, member: str) -> bool:
    """Whether ``node`` takes ``member`` off something: ``<expr>.member`` or
    ``<expr>["member"]``."""
    if node is None:
        return False
    if node.type == "member_expression":
        prop = node.child_by_field_name("property")
        return prop is not None and _text(prop) == member
    if node.type == "subscript_expression":
        return _literal(node.child_by_field_name("index")) == member
    return False


#: What a binder may sit in on its way up to the declaration binding it.
_PATTERN_PARTS = frozenset(
    {"object_pattern", "array_pattern", "pair_pattern", "object_assignment_pattern", "assignment_pattern", "rest_pattern"}
)


def _takes_member(binder: Node, member: str) -> bool:
    """Whether ``binder`` is declared as ``member`` taken off something:
    ``const F = <expr>.member`` or ``= <expr>["member"]``.

    Only the one take a name may hold, ``const F = require("./flags").Flags``,
    is followed to the reads through it. Every other take is refused where it
    is taken, this one included when it is not that exact shape."""
    holder = binder.parent
    return (
        holder is not None
        and holder.type == "variable_declarator"
        and holder.child_by_field_name("name") == binder
        and _is_take(_unwrap(holder.child_by_field_name("value")), member)
    )


#: Nodes below which a name is a type, erased before the code runs.
_TYPE_CONTEXTS = frozenset(
    {
        "type_annotation", "adding_type_annotation", "opting_type_annotation",
        "omitting_type_annotation", "type_predicate_annotation", "type_query",
        "type_arguments", "type_parameters", "type_parameter", "type_alias_declaration",
        "interface_declaration", "nested_type_identifier", "index_type_query",
        "implements_clause", "extends_type_clause", "mapped_type_clause",
        "ambient_declaration", "array_type", "conditional_type", "constructor_type",
        "default_type", "existential_type", "flow_maybe_type", "function_type",
        "generic_type", "infer_type", "intersection_type", "literal_type", "lookup_type",
        "object_type", "optional_type", "parenthesized_type", "predefined_type",
        "readonly_type", "rest_type", "template_literal_type", "template_type",
        "this_type", "tuple_type", "union_type",
    }
)


def _in_type(node: Node) -> bool:
    """Whether ``node`` sits in a type (``let k: Flags.X``, ``keyof typeof Flags``)."""
    current: Node | None = node
    while current is not None:
        if current.type in _TYPE_CONTEXTS:
            return True
        current = current.parent
    return False


def _member_of(node: Node) -> Node | None:
    """The ``node.<name>`` that ``node`` is the object of, if any: never ``node[...]``."""
    parent = node.parent
    if parent is None or parent.type != "member_expression":
        return None
    obj = parent.child_by_field_name("object")
    prop = parent.child_by_field_name("property")
    if obj is None or obj.id != node.id or prop is None or prop.type != "property_identifier":
        return None
    return parent


#: Members every plain object answers, whatever the module exports. A CommonJS
#: module object is one, so ``m.valueOf()`` hands it straight back, and
#: ``m.hasOwnProperty``, ``m.constructor`` and ``m.__proto__`` reach it or its
#: prototype too. A whole module followed as ``m.<export>`` must treat any of
#: these as handing the module on, not as "another export".
_OBJECT_MEMBERS = frozenset(
    {
        "valueOf",
        "toString",
        "toLocaleString",
        "hasOwnProperty",
        "isPrototypeOf",
        "propertyIsEnumerable",
        "constructor",
        "__proto__",
        "__defineGetter__",
        "__defineSetter__",
        "__lookupGetter__",
        "__lookupSetter__",
    }
)


def _outer(node: Node) -> Node:
    """``node`` with every cast, ``!``, ``satisfies`` and parenthesis around it."""
    cur = node
    while cur.parent is not None and cur.parent.type in _TRANSPARENT:
        cur = cur.parent
    return cur


def _taken_member(node: Node) -> Node | None:
    """The ``<node>.<name>`` that ``node``, its casts and parentheses
    unwrapped, is the object of: ``(Flags as any).X`` is a member of
    ``Flags`` like ``Flags.X``. Never ``node[...]``."""
    outer = _outer(node)
    parent = outer.parent
    if parent is None or parent.type != "member_expression":
        return None
    obj = parent.child_by_field_name("object")
    prop = parent.child_by_field_name("property")
    if obj is None or obj.id != outer.id or prop is None or prop.type != "property_identifier":
        return None
    return parent


def _written_access(access: Node) -> bool:
    """Whether the member access ``access`` (casts unwrapped) is written:
    assigned, a pattern's target, the left of ``for ... in``, updated or
    deleted. Calling it is not."""
    outer = _outer(access)
    holder = outer.parent
    if holder is None:
        return False
    if holder.type in ("assignment_expression", "augmented_assignment_expression", "for_in_statement"):
        return holder.child_by_field_name("left") == outer
    if holder.type in _PATTERN_PARTS or holder.type == "update_expression":
        return True
    if holder.type == "unary_expression":
        operator = holder.child_by_field_name("operator")
        return operator is not None and _text(operator) == "delete"
    return False


def _outer_inner(node: Node) -> Node:
    """``node`` with its casts, ``!`` and parentheses taken off."""
    while node.type in _TRANSPARENT and node.named_children:
        node = node.named_children[0]
    return node


#: The comparisons that only compare two values.
_COMPARISONS = frozenset({"===", "!==", "==", "!=", "instanceof"})


#: Suffixes of a specifier that names no script, whatever a bundler loads
#: it as.
_ASSET_SUFFIXES = frozenset(
    {
        ".css", ".scss", ".sass", ".less", ".styl", ".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp",
        ".avif", ".ico", ".bmp", ".json", ".yaml", ".yml", ".md", ".txt", ".html", ".woff", ".woff2",
        ".ttf", ".otf", ".eot", ".mp4", ".webm", ".mp3", ".wav", ".graphql", ".gql", ".wasm",
    }
)


def _bare_reach(spec: str, repo_dir: str):
    """What a bare ``spec`` may load past the run's resolver, wherever it is
    imported: True for any file (a Babel alias matches it), else a
    :class:`_Reaches` of a workspace package with no proven entry, a runner
    alias's target and a Jest module directory's file, or False."""
    memo = source_index.run_memo("ts_bare_reach")
    key = (repo_dir, spec)
    if memo is not None and key in memo:
        return memo[key]
    from flag_cleanup import ts_workspace

    answer: object
    if _babel_alias_matches(spec, repo_dir):
        answer = True  # a Babel alias's target is not followed: it may be any file
    else:
        reaches: list = []
        package = ts_workspace.reach(spec, repo_dir)
        if package is not None and package.entry is None:
            reaches.append(package)
        reaches += _alias_targets(spec, repo_dir)
        reaches += _module_directory_targets(spec, repo_dir)
        answer = _Reaches(tuple(reaches)) if reaches else False
    if memo is not None:
        memo[key] = answer
    return answer


@dataclass(frozen=True)
class _Target:
    """A file (or, ``tree``, every file under a directory) a specifier may load."""

    path: str
    tree: bool

    def reaches(self, module: str) -> bool:
        target = Path(module).resolve()
        here = Path(self.path)
        return target == here or target.with_suffix("") == here or (self.tree and here in target.parents)


@dataclass(frozen=True)
class _Reaches:
    """Any of several :class:`_Target` or workspace packages."""

    parts: tuple

    def reaches(self, module: str) -> bool:
        return any(part.reaches(module) for part in self.parts)


def _babel_alias_matches(spec: str, repo_dir: str) -> bool:
    """Whether a Babel ``module-resolver`` alias (or root) of the checkout,
    in a config file or a ``package.json``'s ``babel`` key, matches ``spec``
    (:func:`resolver_configs.babel_resolver_matches`). Its target is not
    resolved, so a match may load any file. A config that cannot be read
    adds nothing, as before this was asked."""
    from flag_cleanup import resolver_configs

    memo = source_index.run_memo("ts_babel_alias_matches")
    key = (repo_dir, spec)
    if memo is not None and key in memo:
        return memo[key]
    try:
        babel, manifests = _manifests(Path(source_index.checkout_root(repo_dir)).resolve())
    except (OSError, UnicodeDecodeError, ValueError):
        babel, manifests = (), []
    found = any(resolver_configs.babel_resolver_matches(config, spec) for config in babel) or any(
        isinstance(data, dict) and resolver_configs.babel_resolver_matches(None, spec, data.get("babel"))
        for data in manifests
    )
    if memo is not None:
        memo[key] = found
    return found


@dataclass(frozen=True)
class _DirectoryName:
    """``spec`` looked up under any directory called ``name`` (a Jest
    ``moduleDirectories`` entry, searched in every directory above the
    importer, as ``node_modules`` is)."""

    name: str
    spec: str

    def reaches(self, module: str) -> bool:
        target = Path(module).resolve()
        parts = target.parts
        for index, part in enumerate(parts[:-1]):
            if part == self.name and _Target(str(Path(*parts[: index + 1]) / self.spec), True).reaches(module):
                return True
        return False


def _module_directories(repo_dir: str) -> list[tuple[str, str]]:
    """Every Jest ``moduleDirectories`` entry but ``node_modules`` as
    ``("name", entry)``, and every ``modulePaths`` entry as ``("path",
    absolute)``, of every runner config of the checkout
    (``ts_driven_clients._runner_configs``, a ``package.json``'s ``jest``
    key included). An entry, or a config, that cannot be read adds nothing."""
    from flag_cleanup import ts_driven_clients, ts_mock_config, ts_scope

    memo = source_index.run_memo("ts_module_directories")
    if memo is not None and repo_dir in memo:
        return memo[repo_dir]
    found: list[tuple[str, str]] = []

    def add(key: str, entries: list[str], home: Path) -> None:
        for entry in entries:
            if key == "moduleDirectories":
                if entry != "node_modules" and "<rootDir>" not in entry and "/" not in entry:
                    found.append(("name", entry))
                elif entry != "node_modules":
                    value = entry.replace("<rootDir>", str(home))
                    found.append(("path", str((home / value).resolve())))
            else:
                value = entry.replace("<rootDir>", str(home))
                found.append(("path", str((home / value).resolve())))

    for config in ts_driven_clients._runner_configs(repo_dir):
        text = ts_driven_clients._read(str(config))
        if text is None or not re.search(r"\bmodule(?:Directories|Paths)\b", text):
            continue
        home = config.parent
        if config.suffix == ".json":
            try:
                data = json.loads(text)
            except ValueError:
                continue
            if config.name == "package.json":
                data = data.get("jest") if isinstance(data, dict) else None
            pending = [data]
            while pending:
                item = pending.pop()
                if isinstance(item, dict):
                    for key, value in item.items():
                        if key in ("moduleDirectories", "modulePaths") and isinstance(value, list):
                            add(key, [v for v in value if isinstance(v, str)], home)
                        else:
                            pending.append(value)
                elif isinstance(item, list):
                    pending += item
            continue
        try:
            root = ts_scope.parse(text, str(config))
        except Exception:  # noqa: BLE001 - a config that cannot be read adds nothing
            continue
        for node in _walk(root):
            if node.type != "pair":
                continue
            label = node.child_by_field_name("key")
            name = (
                ts_mock_config.plain_string(label) if label is not None and label.type == "string"
                else _text(label) if label is not None else ""
            )
            value = node.child_by_field_name("value")
            if name not in ("moduleDirectories", "modulePaths") or value is None or value.type != "array":
                continue
            entries = [ts_driven_clients._path_value(item) for item in value.named_children if item.type != "comment"]
            add(name, [e for e in entries if e is not None], home)
    if memo is not None:
        memo[repo_dir] = found
    return found


def _module_directory_targets(spec: str, repo_dir: str) -> list:
    """Where a Jest ``moduleDirectories``/``modulePaths`` entry
    (:func:`_module_directories`) may resolve the bare ``spec`` to a script
    of the checkout: a file, or the directory holding one. None where no
    listed script sits there (``@testing-library/react`` under ``public/``)."""
    entries = _module_directories(repo_dir)
    if not entries:
        return []
    under = _scripts_under_names(repo_dir, frozenset(v for k, v in entries if k == "name"))
    found: list = []
    for kind, value in entries:
        if kind == "name":
            if (value, spec) in under:
                found.append(_DirectoryName(value, spec))
        else:
            target = Path(value) / spec
            if _target_holds_script(target, repo_dir):
                found.append(_Target(str(target), True))
    return found


def _script_paths(repo_dir: str) -> frozenset[str]:
    """Every script of the checkout, resolved, ignored build output included;
    once per run."""
    memo = source_index.run_memo("ts_script_paths")
    if memo is not None and repo_dir in memo:
        return memo[repo_dir]
    suffixes = (_MODULE_EXTENSIONS - {""}) & source_index.all_suffixes()
    answer = frozenset(s.resolved or str(s.path) for s in source_index.files(repo_dir, suffixes, with_ignored=True))
    if memo is not None:
        memo[repo_dir] = answer
    return answer


def _target_holds_script(target: Path, repo_dir: str) -> bool:
    """Whether a listed script is ``target`` (with or without its suffix) or
    under it."""
    return os.path.normpath(os.path.abspath(target)) in _script_places(repo_dir)


def _script_places(repo_dir: str) -> frozenset[str]:
    """Each listed script's path, with and without its suffix, and every
    directory above it; once per run."""
    memo = source_index.run_memo("ts_script_places")
    if memo is not None and repo_dir in memo:
        return memo[repo_dir]
    found: set[str] = set()
    for script in _script_paths(repo_dir):
        found.add(script)
        found.add(os.path.splitext(script)[0])
        parent = os.path.dirname(script)
        while parent and parent not in found:
            found.add(parent)
            parent, previous = os.path.dirname(parent), parent
            if parent == previous:
                break
    answer = frozenset(found)
    if memo is not None:
        memo[repo_dir] = answer
    return answer


def _scripts_under_names(repo_dir: str, names: frozenset[str]) -> frozenset[tuple[str, str]]:
    """``(name, rest)`` for each listed script below a directory called
    ``name``: ``rest`` its path from there without suffix, and each of its
    directories (a package or ``index``), as a bare specifier would name it."""
    memo = source_index.run_memo("ts_scripts_under_names")
    key = (repo_dir, names)
    if memo is not None and key in memo:
        return memo[key]
    found: set[tuple[str, str]] = set()
    for script in _script_paths(repo_dir):
        parts = Path(os.path.splitext(script)[0]).parts
        for index, part in enumerate(parts[:-1]):
            if part in names:
                rest = parts[index + 1:]
                for end in range(1, len(rest) + 1):
                    found.add((part, "/".join(rest[:end])))
    answer = frozenset(found)
    if memo is not None:
        memo[key] = answer
    return answer


def _alias_targets(spec: str, repo_dir: str) -> list[_Target]:
    """Where a test runner or bundler alias of the checkout (a Jest
    ``moduleNameMapper``, a Vite or Vitest ``resolve.alias``/``test.alias``
    entry: what :func:`ts_driven_clients.every_alias` reads) maps ``spec``,
    a registry package's name included (``"^react$": "<rootDir>/src/flags"``):
    the file it names, or every file under the directory. An alias whose
    target is code that cannot be read, or a config that cannot be read, adds
    nothing: the residual this leaves, as before it."""
    from flag_cleanup import ts_driven_clients

    memo = source_index.run_memo("ts_alias_targets")
    key = (repo_dir, spec)
    if memo is not None and key in memo:
        return memo[key]
    aliases = source_index.run_memo("ts_every_alias")
    if aliases is not None and repo_dir in aliases:
        every = aliases[repo_dir]
    else:
        every = ts_driven_clients.every_alias(repo_dir) or ()
        if aliases is not None:
            aliases[repo_dir] = every
    found: list[_Target] = []
    for alias in every:
        value = ts_driven_clients._mapped(alias, spec)
        if not isinstance(value, str):
            continue
        target = ts_driven_clients._target_file(alias.config.parent, value)
        if target is not None:
            found.append(_Target(target, False))
            continue
        base = alias.config.parent
        rooted = "<rootDir>" in value
        value = value.replace("<rootDir>", str(base))
        directory = Path(value) if rooted or Path(value).is_absolute() else base / value.lstrip("/")
        if directory.is_dir():
            found.append(_Target(str(directory.resolve()), True))
    if memo is not None:
        memo[key] = found
    return found


#: A name a file may bind to a whole module by a default or namespace import
#: or a ``require``/``import()`` of one: the candidates
#: :mod:`flag_cleanup.ts_unresolved_modules` asks about.
_LOAD_QUERIES: dict[str, object] = {}


def _load_nodes(root: Node, language: str) -> list[Node]:
    """Every import or export statement and every call of ``import`` or of
    a ``require`` at ``root``, found by a tree-sitter query rather than a
    walk."""
    from tree_sitter import Query, QueryCursor

    query = _LOAD_QUERIES.get(language)
    if query is None:
        query = _LOAD_QUERIES[language] = Query(
            ts_syntax._parser(language).language,
            "(import_statement) @n (export_statement) @n (call_expression function: (import)) @n"
            ' ((call_expression function: (identifier) @f) @n (#eq? @f "require"))',
        )
    return QueryCursor(query).captures(root).get("n", [])


def _module_bindings(root: Node, nodes: list[Node] | None = None) -> list[tuple[Node, str, bool]]:
    """Each name ``root`` binds to a whole module, with its specifier: the
    default and namespace imports (``import U, * as N from "s"``,
    ``import { default as D } from "s"``) of a statement that is not
    type-only, ``import U = require("s")``, and a declaration's single name
    given ``require("s")`` or ``await import("s")``; True with a default
    import, which holds the default export only."""
    found: list[tuple[Node, str, bool]] = []
    for node in nodes if nodes is not None else _walk(root):
        if node.type == "call_expression":
            if nodes is None:
                continue  # its declarator is walked
            # From :func:`_load_nodes`: the declarator it is the value of.
            value = _outer(node)
            if value.parent is not None and value.parent.type == "await_expression":
                value = _outer(value.parent)
            holder = value.parent
            if holder is None or holder.type != "variable_declarator" or holder.child_by_field_name("value") != value:
                continue
            node = holder
        if node.type == "import_statement":
            if _type_only(node):
                continue
            spec = _literal(node.child_by_field_name("source"))
            clause = next((c for c in node.named_children if c.type == "import_clause"), None)
            require = next((c for c in node.named_children if c.type == "import_require_clause"), None)
            if require is not None:
                name = next((c for c in require.named_children if c.type == "identifier"), None)
                spec = _literal(require.child_by_field_name("source"))
                if name is not None and spec is not None:
                    found.append((name, spec, False))
                continue
            if clause is None or spec is None:
                continue
            for part in clause.named_children:
                if part.type == "identifier":
                    found.append((part, spec, True))
                elif part.type == "namespace_import":
                    name = next((c for c in part.named_children if c.type == "identifier"), None)
                    if name is not None:
                        found.append((name, spec, False))
                elif part.type == "named_imports":
                    for specifier in part.named_children:
                        if specifier.type != "import_specifier" or _type_only(specifier):
                            continue
                        imported = specifier.child_by_field_name("name")
                        alias = specifier.child_by_field_name("alias")
                        if imported is not None and _text(imported) in ("default", '"default"', "'default'"):
                            found.append((alias if alias is not None else imported, spec, True))
        elif node.type == "variable_declarator":
            name = node.child_by_field_name("name")
            value = _outer_inner(node.child_by_field_name("value")) if node.child_by_field_name("value") else None
            if value is not None and value.type == "await_expression" and value.named_children:
                value = _outer_inner(value.named_children[0])
            if name is None or name.type != "identifier" or value is None or value.type != "call_expression":
                continue
            function = value.child_by_field_name("function")
            args = value.child_by_field_name("arguments")
            first = next((c for c in args.named_children if c.type != "comment"), None) if args is not None else None
            if function is not None and (function.type == "import" or _text(function) == "require"):
                spec = _literal(first)
                if spec is not None:
                    found.append((name, spec, False))
    return found


def _unbound_loads(root: Node, nodes: list[Node] | None = None) -> list[tuple[Node, str]]:
    """Each ``require("s")``, ``import("s")`` or ``export * as N from "s"``
    at ``root`` whose module goes somewhere :func:`_module_bindings` does not
    follow, with ``s``: anything but the value of a declaration of one name
    (directly or awaited, cast or parenthesized), a member read of it that is
    not written, a declaration destructuring it into names with no
    ``...rest``, or a statement of its own (``require("s");``, ``await
    import("s");``). ``import("s").then((m) => ...)`` is one."""
    found: list[tuple[Node, str]] = []
    for node in nodes if nodes is not None else _walk(root):
        if node.type == "export_statement":
            source = node.child_by_field_name("source")
            if source is not None and any(c.type == "namespace_export" for c in node.named_children):
                spec = _literal(source)
                if spec is not None:
                    found.append((node, spec))
            continue
        if node.type != "call_expression":
            continue
        function = node.child_by_field_name("function")
        if function is None or not (function.type == "import" or _text(function) == "require"):
            continue
        args = node.child_by_field_name("arguments")
        first = next((c for c in args.named_children if c.type != "comment"), None) if args is not None else None
        spec = _literal(first)
        if spec is None:
            continue
        value = _outer(node)
        if value.parent is not None and value.parent.type == "await_expression":
            value = _outer(value.parent)
        holder = value.parent
        if holder is None or holder.type == "expression_statement":
            continue
        if holder.type == "variable_declarator" and holder.child_by_field_name("value") == value:
            name = holder.child_by_field_name("name")
            if name is not None and name.type == "identifier":
                continue  # a binding: its uses are judged
            if name is not None and name.type == "object_pattern" and not any(
                c.type == "rest_pattern" for c in name.named_children
            ):
                continue  # names: each taken as an import of it is
        if (
            holder.type == "member_expression"
            and holder.child_by_field_name("object") == value
            and not _written_access(holder)
            and (holder.parent is None or holder.parent.type != "call_expression"
                 or holder.parent.child_by_field_name("function") != holder)
        ):
            continue
        found.append((node, spec))
    return found


def _whole_module_kept(use: Node) -> bool:
    """Whether ``use`` of a name bound to a module the run cannot follow
    gives nothing of it to code: a member read or call that is not a write
    (the constant's reading judges ``U.Flags`` itself), a call or
    construction of it, ``typeof``, a comparison, a type, a JSX tag."""
    if _in_type(use):
        return True
    outer = _outer(use)
    holder = outer.parent
    if holder is None:
        return False
    if holder.type == "member_expression" and holder.child_by_field_name("object") == outer:
        prop = holder.child_by_field_name("property")
        return (
            prop is not None
            and prop.type == "property_identifier"
            and _text(prop) not in _OBJECT_MEMBERS
            and not _written_access(holder)
        )
    if holder.type == "call_expression":
        return holder.child_by_field_name("function") == outer
    if holder.type == "new_expression":
        return holder.child_by_field_name("constructor") == outer
    if holder.type in ("jsx_opening_element", "jsx_closing_element", "jsx_self_closing_element"):
        return holder.child_by_field_name("name") == outer
    if holder.type == "unary_expression":
        operator = holder.child_by_field_name("operator")
        return operator is not None and _text(operator) == "typeof"
    if holder.type == "binary_expression":
        operator = holder.child_by_field_name("operator")
        return operator is not None and _text(operator) in _COMPARISONS and _text(operator) != "instanceof"
    return False


#: Declaring-file text that may give an owner code a value read runs: an
#: accessor, ``toJSON``, a property defined by a call.
_OWNER_CODE = re.compile(r"\btoJSON\b|(?<![\w$])[gs]et\s+[\w$\[\"'#]|defineProperty|__define[GS]etter__")


def _owner_runs_code(module: str) -> bool:
    """Whether the declaring file ``module`` may give an owner a getter that
    a destructuring declaration (:func:`_destructured`) would run: by its
    text, an unreadable file included."""
    try:
        return bool(_OWNER_CODE.search(Path(module).read_text(encoding="utf-8", errors="replace")))
    except OSError:
        return True


#: The values a destructuring default may have and run no code.
_INERT_DEFAULTS = frozenset({"string", "number", "true", "false", "null", "undefined"})


def _destructured(node: Node) -> bool:
    """Whether ``node`` (casts unwrapped) is the value of a declaration whose
    name is an object pattern that only binds names: ``const { A, B: b,
    ...rest } = Flags``, a default a literal at most (``{ A = "x" }``). Each
    gets a value of the object's (``...rest`` a fresh copy of them), never
    the object itself. Not a nested or computed pattern, and not an
    assignment, whose targets can be anything."""
    outer = _outer(node)
    declarator = outer.parent
    if (
        declarator is None
        or declarator.type != "variable_declarator"
        or declarator.child_by_field_name("value") != outer
        or declarator.parent is None
        or declarator.parent.type not in ("lexical_declaration", "variable_declaration")
    ):
        return False
    pattern = declarator.child_by_field_name("name")
    if pattern is None or pattern.type != "object_pattern":
        return False

    def inert(default: Node | None) -> bool:
        return default is not None and (
            default.type in _INERT_DEFAULTS
            or (default.type == "template_string" and not any(c.type == "template_substitution" for c in default.children))
        )

    for part in pattern.named_children:
        if part.type in ("comment", "shorthand_property_identifier_pattern"):
            continue
        if part.type == "rest_pattern":
            if not any(c.type == "identifier" for c in part.named_children):
                return False
            continue
        if part.type == "object_assignment_pattern":
            if not inert(part.child_by_field_name("right")):
                return False
            continue
        if part.type == "pair_pattern":
            key = part.child_by_field_name("key")
            value = part.child_by_field_name("value")
            if key is None or key.type not in ("property_identifier", "string") or value is None:
                return False
            if value.type == "assignment_pattern":
                if not inert(value.child_by_field_name("right")):
                    return False
                value = value.child_by_field_name("left")
            if value is None or value.type != "identifier":
                return False
            continue
        return False
    return True


def _copied(node: Node) -> bool:
    """Whether ``node`` (casts unwrapped) is spread directly into an object
    literal, ``{ ...Flags }``: its properties are read into a fresh object,
    which is never the object itself. Not an array's or an argument's spread,
    which runs an iterator, and not JSX's."""
    outer = _outer(node)
    spread = outer.parent
    literal = spread.parent if spread is not None and spread.type == "spread_element" else None
    return (
        literal is not None
        and literal.type == "object"
        and not (
            literal.parent is not None
            and literal.parent.type in ("assignment_expression", "for_in_statement")
            and literal.parent.child_by_field_name("left") == literal
        )
    )


def _plain_enum(decl: xk.KeyDeclaration, once: bool = False) -> bool:
    """Whether the owner of ``decl`` is an ``enum`` in every declaration its
    module has of the name (no namespace merged into it), in a file that gives
    nothing a getter (:func:`_owner_runs_code`); with ``once``, in its only one."""
    if _owner_runs_code(decl.path):
        return False
    try:
        source = Path(decl.path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return False
    owner = decl.entry.rpartition(".")[0]
    root = ts_syntax._parse(source, _language(decl.path))
    declared: list[Node] = []
    for statement in root.named_children:
        if statement.type == "export_statement":
            statement = statement.child_by_field_name("declaration") or statement
        while statement.type in ("ambient_declaration", "expression_statement") and statement.named_children:
            statement = statement.named_children[0]
        parts = statement.named_children if statement.type in ("lexical_declaration", "variable_declaration") else [statement]
        named = [(p, p.child_by_field_name("name")) for p in parts]
        declared += [p for p, name in named if name is not None and _text(name) == owner]
    return (
        not root.has_error
        and bool(declared)
        and all(d.type == "enum_declaration" for d in declared)
        and not (once and len(declared) > 1)
    )


def _read_only_use(node: Node) -> bool:
    """Whether the whole-object use at ``node`` (casts unwrapped) only reads
    it, by an operator that calls no function: ``typeof``, ``'k' in``,
    ``for (k in Flags)``, or a computed member read (``Flags[k]``) that is not
    written, updated, deleted or called. Every other use, any call's
    argument included (``Object.values(Flags)``: a builtin may be replaced by
    any code that runs first), a spread, a property of an object or array
    literal, a return, an alias, may reach code that writes the object."""
    cur = _outer(node)
    parent = cur.parent
    if parent is None:
        return False
    if parent.type == "subscript_expression" and parent.child_by_field_name("object") == cur:
        return _hands_on_member(parent)
    if parent.type == "for_in_statement":
        operator = parent.child_by_field_name("operator")
        return operator is not None and _text(operator) == "in" and parent.child_by_field_name("right") == cur
    if parent.type == "unary_expression":
        operator = parent.child_by_field_name("operator")
        return operator is not None and _text(operator) == "typeof"
    if parent.type == "binary_expression":
        operator = parent.child_by_field_name("operator")
        return operator is not None and _text(operator) == "in" and parent.child_by_field_name("right") == cur
    return False


def _hands_on_member(member: Node) -> bool:
    """Whether the access ``member`` hands on only the member's value.

    Not when it is written (assigned, a pattern's target, updated, deleted),
    and not when it is called: ``F.valueOf()`` runs with the object as
    ``this`` and hands it straight back.
    """
    outer = member
    while outer.parent is not None and outer.parent.type in _TRANSPARENT:
        outer = outer.parent
    holder = outer.parent
    if holder is None:
        return True
    if holder.type in ("assignment_expression", "augmented_assignment_expression", "for_in_statement"):
        return holder.child_by_field_name("left") != outer
    if holder.type in _PATTERN_PARTS or holder.type == "update_expression":
        return False
    if holder.type == "unary_expression":
        operator = holder.child_by_field_name("operator")
        return operator is None or _text(operator) != "delete"
    if holder.type == "call_expression":
        return holder.child_by_field_name("function") != outer
    return True


#: The extensions a specifier of a TypeScript or JavaScript module can end in.
_MODULE_EXTENSIONS = frozenset({"", ".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs"})


def _may_be_module(spec: str) -> bool:
    """Whether ``spec`` can name a script at all: ``./C.module.css`` or
    ``./en.json`` is a stylesheet or data, whatever a bundler does with it."""
    return Path(spec.rstrip("/")).suffix in _MODULE_EXTENSIONS


def _type_only(node: Node) -> bool:
    """``import type ...``, ``export type ... from``, or an ``import { type X }`` specifier."""
    return any(c.type == "type" for c in node.children)


def _single_const(declarator: Node) -> bool:
    """``declarator`` is the only one of a ``const`` that is not exported."""
    lexical = declarator.parent
    return (
        lexical is not None
        and lexical.type == "lexical_declaration"
        and any(c.type == "const" for c in lexical.children)
        and [c.id for c in lexical.named_children if c.type == "variable_declarator"] == [declarator.id]
        and (lexical.parent is None or lexical.parent.type != "export_statement")
    )


def _is_qualified(node: Node) -> bool:
    """``ns.member`` as an expression, or as the value of ``import K = ns.member``.

    The grammar spells the alias's value as a ``nested_identifier`` with the
    same fields. One elsewhere (a ``namespace a.b`` name, an ``a.b.T`` type)
    is a declaration or a type, and stays the general walk's.
    """
    if node.type == "member_expression":
        return True
    return node.type == "nested_identifier" and node.parent is not None and node.parent.type == "import_alias"


def _is_plain_member(node: Node) -> bool:
    """``ns.member`` with nothing optional about it."""
    return node.child_by_field_name("optional_chain") is None and not any(
        c.type == "?." for c in node.children
    )


#: The answers :func:`package_outside` keeps while a caller holds a store
#: open (:func:`keeping_package_answers`), innermost last.
_KEPT_ANSWERS: list[dict] = []


@contextmanager
def keeping_package_answers(store: dict) -> Iterator[None]:
    """Keep :func:`package_outside`'s answers in ``store`` (by reader,
    specifier and ``declared_only``), and the alias scan it runs, while the
    block runs. The answers read the checkout's configs, manifests and
    ``node_modules``, so the caller empties ``store`` whenever one of those
    may have changed; nothing else does."""
    _KEPT_ANSWERS.append(store)
    try:
        yield
    finally:
        _KEPT_ANSWERS.pop()


class _AliasReader:
    """What :func:`ts_constant_params._aliased_package` asks of a resolver."""

    def __init__(self, repo_dir: str) -> None:
        self.repo_dir = repo_dir


def package_outside(
    reader_path: str, specifier: str, repo_dir: str, *, declared_only: bool = False,
    runner_scoped: bool = False, aliases_apply: bool = True, third_party: bool = False,
    workspace: bool = False,
) -> bool:
    """Whether bare ``specifier``, which resolves to no file, names a package
    that cannot be a file of the checkout, so an ``export *`` from it supplies
    none of this run's constants.

    All of these must hold, and any doubt is a no:

    * no segment is ``..`` (a package name followed by ``..`` is a path);
    * no ``tsconfig``/``jsconfig`` ``paths`` pattern or ``baseUrl`` can read it
      as a file (:func:`names_package`);
    * no ``package.json`` of the checkout (outside ``node_modules``) is named
      for it: a workspace package IS in the checkout;
    * no config of a bundler or test runner aliases it
      (``ts_constant_params._aliased_package``);
    * it is a Node built-in, or declared in a ``package.json`` above the reader
      by a version (not ``file:``/``link:``/``portal:``/``workspace:``) or
      installed in a ``node_modules`` above it as a real directory (a symlink
      into the checkout is a workspace link). ``declared_only=True`` keeps
      only the declaration: an install alone proves nothing, since a bundler
      config nobody here reads can alias an installed name.

    ``aliases_apply=False``: the reader is loaded only while a runner or
    bundler reads its own config, by Node's resolution, before any alias or
    plugin of that config applies; the config alias scan is skipped.

    ``runner_scoped``: the question is a test runner's resolution of
    ``reader_path``, and the caller has applied that runner's own alias
    entries itself; the alias scan is then the precise one
    ``ts_constant_params._aliased_package`` documents, and a same-named
    package of the checkout is set aside when :func:`_installs_alone`.

    ``third_party=True`` replaces the declaration above the reader: the name
    may be undeclared (a hoisted install) when it is installed from the
    registry in a ``node_modules`` above the reader (:func:`_registry_install`:
    not a link into the checkout's code, nothing under it tracked; not
    installed is unknown), no ``package.json`` anywhere in the checkout is
    named for it (no exception) or declares, overrides or resolves it by
    anything but a registry version (:data:`_LINKED_SPECS`, ``portal:``), no
    ``pnpm-workspace.yaml`` spells it, no bundler config dedupes it, and the
    checkout shows no way of redirecting bare names (:func:`_redirect_signal`).
    Such a name resolves only to that install, never to the checkout's code.

    ``workspace=True`` asks every question above but two: a ``package.json``
    of the checkout named for it is allowed, and it need not be declared or
    installed. True then means nothing but a package's own resolution can
    give the name a meaning (no ``paths``, alias, Babel config, mapper or
    linked override), so it loads that package of the checkout, or a copy
    from the registry: the caller over-attributes it to the package's files.
    """
    if specifier.startswith("node:"):
        return True
    if not specifier or specifier.startswith((".", "/", "#")):
        return False
    if any(part.lower().replace("%2e", ".") == ".." for part in specifier.split("/")):
        # `pkg/../../app/flags`: Node joins it onto `node_modules/pkg` and
        # lands in the checkout, whether or not `pkg` is installed.
        return False
    if not _KEPT_ANSWERS:
        return _package_outside(
            reader_path, specifier, repo_dir, declared_only, _AliasReader(repo_dir), runner_scoped, aliases_apply,
            third_party, workspace,
        )
    store = _KEPT_ANSWERS[-1]
    asked = (reader_path, specifier, declared_only, repo_dir, runner_scoped, aliases_apply, third_party, workspace)
    if asked not in store:
        reader = store.setdefault(("aliases", repo_dir), _AliasReader(repo_dir))
        store[asked] = _package_outside(
            reader_path, specifier, repo_dir, declared_only, reader, runner_scoped, aliases_apply, third_party,
            workspace,
        )
    return store[asked]


def _package_outside(
    reader_path: str, specifier: str, repo_dir: str, declared_only: bool, aliases: _AliasReader,
    runner_scoped: bool = False, aliases_apply: bool = True, third_party: bool = False, workspace: bool = False,
) -> bool:
    import json

    from flag_cleanup import ts_constant_params

    if not names_package(reader_path, specifier, repo_dir, every_reading=runner_scoped):
        return False
    parts = specifier.split("/")
    package = "/".join(parts[:2]) if specifier.startswith("@") else parts[0]
    root = Path(source_index.checkout_root(repo_dir)).resolve()
    try:
        babel, manifests = _manifests(root)
    except (OSError, UnicodeDecodeError, ValueError):
        return False
    from flag_cleanup import resolver_configs

    if any(resolver_configs.babel_maps(config, specifier) for config in babel):
        return False  # a Babel config this cannot read, or one that may map the package
    alone: bool | None = None
    for data in manifests:
        if not isinstance(data, dict):
            return False
        if data.get("name") == package and not workspace:
            if third_party:
                return False
            if alone is None:
                alone = runner_scoped and _installs_alone(Path(reader_path).resolve().parent, package, root)
            if not alone:
                return False
        jest = data.get("jest")
        if jest is not None and not isinstance(jest, dict):
            return False
        if isinstance(jest, dict) and "moduleNameMapper" in jest and resolver_configs.jest_maps(
            jest["moduleNameMapper"], specifier
        ):
            return False
        if "babel" in data and resolver_configs.babel_maps(None, specifier, data["babel"]):
            return False
        if _linked_override(data, package):
            return False
        if third_party and _declares_linked(data, package):
            return False
    if third_party and (_pnpm_names(root, package) or _redirect_signal(root) is not None or _dedupes(root, package)):
        return False

    if aliases_apply and ts_constant_params._aliased_package(aliases, specifier, runner_scoped):
        return False
    if workspace:
        return True
    directory = Path(reader_path).resolve().parent
    installed = False
    declared = False
    #: A registry install of the package in a `node_modules` above the reader.
    from_registry = False
    while True:
        linked = directory / "node_modules" / package
        if linked.exists() or linked.is_symlink():
            if not linked.exists():
                return False  # a dangling link: what an install makes of it is unknown
            resolved = linked.resolve()
            if resolved.is_relative_to(root) and "node_modules" not in resolved.relative_to(root).parts:
                return False  # a workspace link into the checkout
            installed = True
            if third_party:
                if not _registry_install(linked, root, package):
                    return False
                from_registry = True
        manifest = directory / "package.json"
        if manifest.is_file():
            try:
                data = json.loads(manifest.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, ValueError):
                return False
            if isinstance(data, dict):
                for field in ("dependencies", "devDependencies", "peerDependencies", "optionalDependencies"):
                    wanted = data.get(field)
                    if isinstance(wanted, dict) and package in wanted:
                        if not isinstance(wanted[package], str) or wanted[package].startswith(
                            ("file:", "link:", "portal:", "workspace:", ".", "/", "~/")
                        ):
                            return False
                        installed = True
                        declared = True
        if directory == root or directory.parent == directory or not directory.is_relative_to(root):
            if third_party:
                return from_registry  # not installed: what it will be is unknown
            return declared if declared_only else installed
        directory = directory.parent


#: Fields of a ``package.json`` that declare a dependency by name.
_DEPENDENCY_SECTIONS = ("dependencies", "devDependencies", "peerDependencies", "optionalDependencies")


def _declares_linked(manifest: dict, package: str) -> bool:
    """Whether ``manifest`` declares ``package`` by anything but a registry
    version: a path, a link, a workspace, a portal, an ``npm:`` alias, a git
    or tarball URL, or a value that is not a string."""
    for field in _DEPENDENCY_SECTIONS:
        section = manifest.get(field)
        if section is None:
            continue
        if not isinstance(section, dict):
            return True
        if package in section:
            wanted = section[package]
            if not isinstance(wanted, str) or wanted.startswith((*_LINKED_SPECS, "portal:")) or ":" in wanted:
                return True
    return False


def _pnpm_names(root: Path, package: str) -> bool:
    """Whether a ``pnpm-workspace.yaml`` of the checkout (outside
    ``node_modules``) spells ``package``: its ``overrides``, ``catalog`` and
    ``packageExtensions`` can link a name to the checkout."""
    memo = source_index.run_memo("ts_pnpm_workspaces")
    cache = memo if memo is not None else _PNPM_WORKSPACES
    if root not in cache:
        texts: list[str | None] = []
        for directory, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in ("node_modules", ".git")]
            for name in filenames:
                if name in ("pnpm-workspace.yaml", "pnpm-workspace.yml"):
                    try:
                        texts.append((Path(directory) / name).read_text(encoding="utf-8"))
                    except (OSError, UnicodeDecodeError):
                        texts.append(None)
        cache[root] = texts
    return any(text is None or package in text for text in cache[root])


_PNPM_WORKSPACES: dict = {}


def _registry_install(linked: Path, root: Path, package: str) -> bool:
    """Whether ``linked`` (``node_modules/<name>``) is a package a package
    manager installed from the registry: its ``package.json`` exists and is
    named ``package`` (a directory an install helper copied in is named for
    whatever it was), it resolves to a path inside a ``node_modules`` (a
    symlink into pnpm's store does; one into the checkout's own code does
    not), and git tracks nothing under it (a committed
    ``node_modules/<name>`` is the checkout's own code)."""
    import subprocess

    try:
        manifest = json.loads((linked / "package.json").read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return False
    if not isinstance(manifest, dict) or manifest.get("name") != package:
        return False
    resolved = linked.resolve()
    if not resolved.is_relative_to(root) or "node_modules" not in resolved.relative_to(root).parts:
        return False
    try:
        relative = linked.relative_to(root).as_posix()
        return not source_index._ls_files(str(root), "--", relative)
    except (ValueError, OSError, subprocess.SubprocessError):
        return False


#: Extensions of files whose text can configure how a bare name resolves:
#: code, config, JSON, shell and YAML. A file with no extension (`Dockerfile`,
#: `.npmrc`, an env file, a script) is read too.
_SIGNAL_SUFFIXES = frozenset(
    {
        ".js", ".mjs", ".cjs", ".jsx", ".ts", ".mts", ".cts", ".tsx", ".vue", ".svelte", ".astro",
        ".json", ".jsonc", ".json5", ".yml", ".yaml", ".toml", ".ini", ".cfg", ".conf", ".properties",
        ".sh", ".bash", ".zsh", ".fish", ".ps1", ".cmd", ".bat", ".mk", ".env", ".local", ".dockerfile",
        # deployment config that sets a process environment
        ".service", ".socket", ".tf", ".tfvars", ".hcl", ".nomad", ".tpl", ".j2", ".jinja", ".jinja2",
    }
)
#: Text that adds a place bare names resolve from, wherever it is written:
#: `NODE_PATH`, a loader or preload a Node process starts with, Jest's or a
#: bundler's module directories, webpack's `resolve.modules` (also changed in
#: place: `config.resolve.modules.unshift(…)`), esbuild's `nodePaths`, and
#: module-alias's `_moduleAliases`.
_REDIRECT_TEXT = re.compile(
    r"NODE_PATH"
    r"|\bmoduleDirectories\b|\bmodulePaths\b|\bnodePaths\b|_moduleAliases"
    r"|\.\s*modules\s*\.\s*(?:unshift|push|splice|concat)\b"
)
#: webpack's `resolve.modules`, in any spelling (`resolve: { modules }`,
#: `Object.assign(config.resolve, { modules })`, a spread of an object that
#: holds it): a file that says `resolve` and has a `modules` token.
_RESOLVE_WORD = re.compile(r"\bresolve\b")
_MODULES_WORD = re.compile(r"\bmodules\b")
#: `NODE_OPTIONS`, and the value assigned to it on the same line
#: (`NODE_OPTIONS=…`, `NODE_OPTIONS: …`, `"NODE_OPTIONS": "…"`,
#: `env.NODE_OPTIONS = '…'`).
_NODE_OPTIONS = re.compile(r"NODE_OPTIONS")
_ASSIGNED = re.compile(r"""^["'`]?\s*(?::|=|\+=)\s*""")
#: An option `NODE_OPTIONS` may carry that changes no resolution.
_PLAIN_OPTION = re.compile(r"^--[A-Za-z0-9][A-Za-z0-9-]*(?:=[A-Za-z0-9._,:/+-]*)?$")
_LOADER_OPTIONS = frozenset({"--require", "--import", "--loader", "--experimental-loader"})
#: A Node flag that starts a process with a loader or preload of its own,
#: read only in a file that can launch node (:func:`_launches_node`): a
#: Ruby `.rspec` takes `--require` too.
_LOADER_FLAGS = re.compile(r"--(?:experimental-)?loader\b|--import\b|--require\b")
#: Files that can launch node: manifests (their scripts), shell scripts, CI
#: configs, Dockerfiles, make and Procfiles, npm config, env files, and
#: JavaScript or TypeScript (comments included).
_LAUNCHER_FILE = re.compile(
    r"(?:^|/)(?:package\.json|Dockerfile[^/]*|[^/]*\.dockerfile|Makefile|GNUmakefile|[^/]*\.mk|Procfile|\.npmrc|\.env[^/]*"
    r"|[^/]*\.(?:sh|bash|zsh|fish|ps1|cmd|bat|js|mjs|cjs|jsx|ts|mts|cts|tsx)"
    r"|\.gitlab-ci\.ya?ml|azure-pipelines[^/]*\.ya?ml|bitbucket-pipelines\.ya?ml|Jenkinsfile|\.travis\.ya?ml)$"
    r"|(?:^|/)\.(?:github/workflows|circleci|buildkite)/[^/]+$"
)
#: An import map: Deno's config, or any file named like one.
_IMPORT_MAP_NAME = re.compile(r"^(?:deno\.jsonc?|.*import.*map.*)$", re.IGNORECASE)
#: Jest's `roots`, read where Jest reads it.
_JEST_ROOTS = re.compile(r"\broots\b")
#: Scripts a package manager runs on install, and what in one may put the
#: checkout's own code where a bare name resolves: a mention of
#: `node_modules`, a link or copy, or a script of the checkout run
#: (`node scripts/link.js`), whose effect is not read.
_INSTALL_SCRIPTS = ("preinstall", "install", "postinstall", "prepare", "postprepare")
_INSTALL_REDIRECT = re.compile(
    r"node_modules|\bln\b|symlink|\bcp\b|\bnode\b|\bsh\b|\bbash\b|\btsx\b|\bts-node\b|\bnpx\b|(?:^|[\s;&|])\.{0,2}/"
)


def _redirect_signal(root: Path) -> str | None:
    """Why bare names in this checkout may resolve somewhere other than a
    registry install, or ``None``. Every file git lists (tracked, or
    untracked and not ignored) outside ``node_modules`` with a code, config,
    JSON, shell or YAML extension, or none, is read, a symlink through its
    target (one that leaves the checkout, or cannot be read, counts): any
    :data:`_REDIRECT_TEXT`, a Node loader flag (:data:`_LOADER_FLAGS`) in a
    file that can launch node (:data:`_LAUNCHER_FILE`), a ``NODE_OPTIONS``
    that may load code (:func:`_node_options_redirect`), a ``modules`` token
    in a file that says ``resolve``, or
    ``"imports"`` in an import map (``deno.json``, ``import_map.json``)
    turns the narrowing off. So do an install script that touches
    ``node_modules`` or links or copies files, Yarn ``packageExtensions``,
    Plug'n'Play (``.pnp.cjs``, ``.pnp.loader.mjs``), and Jest ``roots`` in a
    Jest config or a manifest's ``jest``. Read once per checkout."""
    memo = source_index.run_memo("ts_redirect_signal")
    cache = memo if memo is not None else _REDIRECT_SIGNALS
    if root not in cache:
        cache[root] = _find_redirect_signal(root)
    return cache[root]


_REDIRECT_SIGNALS: dict = {}


def _listed_with_links(root: Path) -> list[str]:
    """Every path git lists under ``root`` (tracked, or untracked and not
    ignored), symlinks included; a walk outside git."""
    import subprocess

    try:
        return sorted(source_index._ls_files(str(root), "-co", "--exclude-standard"))
    except (OSError, subprocess.SubprocessError):
        found: list[str] = []
        for directory, dirnames, filenames in os.walk(root):
            dirnames[:] = sorted(d for d in dirnames if d not in ("node_modules", ".git"))
            found.extend((Path(directory) / n).relative_to(root).as_posix() for n in sorted(filenames))
        return found


def _node_options_redirect(text: str) -> bool:
    """Whether some ``NODE_OPTIONS`` in ``text`` may preload or load code: its
    value carries a loader flag (``--require``, ``-r``, ``--import``,
    ``--loader``, ``--experimental-loader``), or it is not a value this can
    read (a variable, a substitution, a read of ``process.env.NODE_OPTIONS``,
    anything but plain ``--option[=value]`` words)."""
    for found in _NODE_OPTIONS.finditer(text):
        rest = text[found.end():].split("\n", 1)[0]
        assigned = _ASSIGNED.match(rest)
        if assigned is None:
            return True
        rest = rest[assigned.end():]
        if rest[:1] in ("'", '"', "`"):
            end = rest.find(rest[0], 1)
            if end < 0:
                return True
            value = rest[1:end]
        else:
            value = rest.split(None, 1)[0] if rest.strip() else ""
            value = value.rstrip(",;")
        words = value.split()
        if not words:
            return True
        for word in words:
            if _PLAIN_OPTION.match(word) is None or word.split("=", 1)[0] in _LOADER_OPTIONS:
                return True
    return False


def _signal_file(name: str) -> bool:
    suffix = Path(name).suffix.lower()
    return not suffix or suffix in _SIGNAL_SUFFIXES or name.lower().startswith(".env")


def _find_redirect_signal(root: Path) -> str | None:
    for relative in _listed_with_links(root):
        parts = relative.split("/")
        if "node_modules" in parts:
            continue
        path = root / relative
        name = parts[-1]
        lower = name.lower()
        if lower.startswith(".pnp."):
            return f"{relative} (Plug'n'Play)"
        if not _signal_file(name):
            continue
        if path.is_symlink():
            target = path.resolve()
            if not target.is_relative_to(root):
                return f"{relative} links outside the checkout"
        elif not path.is_file():
            continue  # a submodule's gitlink, a directory
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return f"{relative} cannot be read"
        found = _REDIRECT_TEXT.search(text)
        if found is None and _LAUNCHER_FILE.search(relative):
            found = _LOADER_FLAGS.search(text)
        if found is not None:
            return f"{relative} ({found.group(0)})"
        if _node_options_redirect(text):
            return f"{relative} (NODE_OPTIONS)"
        if _RESOLVE_WORD.search(text) and _MODULES_WORD.search(text):
            return f"{relative} (resolve and modules)"
        if _IMPORT_MAP_NAME.match(name) and '"imports"' in text:
            return f"{relative} (import map)"
        if lower.startswith(".yarnrc") and "packageExtensions" in text:
            return f"{relative} (packageExtensions)"
        if lower.startswith(("jest.config", "jest-config", "jest-preset")) and _JEST_ROOTS.search(text):
            return f"{relative} (Jest roots)"
        if name != "package.json":
            continue
        try:
            data = json.loads(text)
        except ValueError:
            return f"{relative} cannot be read"
        if not isinstance(data, dict):
            return f"{relative} cannot be read"
        jest_options = data.get("jest")
        if jest_options is not None and (not isinstance(jest_options, dict) or _JEST_ROOTS.search(json.dumps(jest_options))):
            return f"{relative} (Jest roots)"
        scripts = data.get("scripts")
        if scripts is not None and not isinstance(scripts, dict):
            return f"{relative} cannot be read"
        for key in _INSTALL_SCRIPTS:
            value = (scripts or {}).get(key)
            if value is not None and (not isinstance(value, str) or _INSTALL_REDIRECT.search(value)):
                return f"{relative} ({key} script)"
    return None


def _dedupes(root: Path, package: str) -> bool:
    """Whether a tool config of the checkout spells ``dedupe`` and the quoted
    name: the bundler then resolves the package from a root of its own."""
    quoted = re.compile(r"""['"`]""" + re.escape(package) + r"""['"`/]""")
    for path in _config_scripts(root):
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return True
        if "dedupe" in text and quoted.search(text):
            return True
    return False


def _config_scripts(root: Path) -> list[Path]:
    """Every script of the checkout named like a tool's config
    (``vite.config.ts``, ``vitest.workspace.mjs``), outside ``node_modules``."""
    memo = source_index.run_memo("ts_config_scripts")
    cache = memo if memo is not None else _CONFIG_SCRIPTS
    if root not in cache:
        found: list[Path] = []
        for directory, dirnames, filenames in os.walk(root):
            dirnames[:] = sorted(d for d in dirnames if d not in ("node_modules", ".git"))
            for name in sorted(filenames):
                if re.search(r"(?:^|[.\-_])(?:config|workspace)(?:[.\-_]|$)", name.lower()) and name.endswith(
                    (".js", ".mjs", ".cjs", ".ts", ".mts", ".cts")
                ):
                    found.append(Path(directory) / name)
        cache[root] = found
    return cache[root]


_CONFIG_SCRIPTS: dict = {}


#: Files that make a directory part of a workspace other than by ``workspaces``.
_WORKSPACE_FILES = ("pnpm-workspace.yaml", "pnpm-workspace.yml", "lerna.json", "rush.json")
#: Lockfiles that show a package scope is installed on its own.
_LOCKFILES = ("package-lock.json", "npm-shrinkwrap.json", "yarn.lock", "pnpm-lock.yaml", "bun.lock", "bun.lockb")
#: Version specs that install from somewhere other than the registry.
_LINKED_SPECS = ("file:", "link:", "portal:", "workspace:", ".", "/", "~/", "npm:", "git", "github:", "http:", "https:")


def _installs_alone(directory: Path, package: str, root: Path) -> bool:
    """Whether the package scope holding ``directory`` (its nearest
    ``package.json``) installs ``package`` from the registry into its own
    ``node_modules``, so Node finds that copy before any workspace link an
    ancestor's ``node_modules`` holds: the manifest declares it by a plain
    version range in ``dependencies``, ``devDependencies`` or
    ``optionalDependencies``, holds a lockfile of its own, has no
    ``workspaces`` of its own, and no ``workspaces`` glob of a
    ``package.json`` above it (a glob with braces, classes or extglob
    syntax is taken to match), nor any pnpm, Lerna or Rush workspace file
    at or above it, can make it a member. Any doubt is a no."""
    import fnmatch
    import json

    scope = directory
    while not (scope / "package.json").is_file():
        if scope == root or scope.parent == scope or not scope.is_relative_to(root):
            return False
        scope = scope.parent
    try:
        own = json.loads((scope / "package.json").read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return False
    if not isinstance(own, dict) or "workspaces" in own:
        return False
    declared = [
        wanted[package] for field in ("dependencies", "devDependencies", "optionalDependencies")
        if isinstance(wanted := own.get(field), dict) and package in wanted
    ]
    if not declared or not all(isinstance(v, str) and v and not v.startswith(_LINKED_SPECS) for v in declared):
        return False
    if not any((scope / lock).is_file() for lock in _LOCKFILES):
        return False  # nothing shows the scope is installed on its own
    current = scope
    while True:
        if any((current / name).exists() for name in _WORKSPACE_FILES):
            return False
        if current != scope and (current / "package.json").is_file():
            try:
                data = json.loads((current / "package.json").read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, ValueError):
                return False
            globs = data.get("workspaces") if isinstance(data, dict) else None
            if isinstance(globs, dict):
                globs = globs.get("packages")
            if globs is not None:
                if not isinstance(globs, list) or not all(isinstance(g, str) for g in globs):
                    return False
                rel = scope.relative_to(current).as_posix()
                for glob in globs:
                    pattern = glob.strip().removeprefix("./").rstrip("/")
                    if re.search(r"[{}()\[\]!+@?]", pattern) or fnmatch.fnmatch(rel, pattern) or fnmatch.fnmatch(rel, pattern + "/**") or (
                        "**" in pattern and fnmatch.fnmatch(rel, pattern.replace("/**", "*"))
                    ):
                        return False
        if current == root or current.parent == current:
            return True
        current = current.parent


_MANIFESTS: dict[Path, tuple[bool, list]] = {}


def _manifests(root: Path) -> tuple[tuple[Path, ...], list]:
    """Every Babel config file (``.babelrc*``, ``babel.config.*``), and every
    ``package.json`` of the checkout parsed. Every directory is walked but ``node_modules`` (and git's
    own): ignored, generated and vendored ones included, since a manifest there
    is still in the checkout. Cached per root for the run in progress
    (:func:`flag_cleanup.source_index.run_scope`), or for the process when there
    is none."""
    import json

    memo = source_index.run_memo("ts_manifests")
    cache = memo if memo is not None else _MANIFESTS
    if root in cache:
        return cache[root]
    babel: list[Path] = []
    found: list = []
    for directory, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in ("node_modules", ".git"))
        for name in sorted(filenames):
            if name.startswith((".babelrc", "babel.config")):
                babel.append(Path(directory) / name)
            elif name == "package.json":
                found.append(json.loads((Path(directory) / name).read_text(encoding="utf-8")))
    cache[root] = (tuple(babel), found)
    return cache[root]


def _linked_override(manifest: dict, package: str) -> bool:
    """Whether ``overrides``, ``resolutions`` or ``pnpm.overrides`` point
    ``package`` at a path or workspace (``link:``, ``file:``, ``portal:``,
    ``workspace:``), anywhere in their (possibly nested) entries."""

    def mentions(node, inside: bool) -> bool:
        if isinstance(node, dict):
            return any(
                mentions(value, inside or key == package or key.startswith(f"{package}@") or key.endswith(f"/{package}"))
                for key, value in node.items()
            )
        if isinstance(node, str):
            return inside and node.startswith(("link:", "file:", "portal:", "workspace:", ".", "/"))
        return False

    pnpm = manifest.get("pnpm")
    return any(
        mentions(node, False)
        for node in (
            manifest.get("overrides"),
            manifest.get("resolutions"),
            pnpm.get("overrides") if isinstance(pnpm, dict) else None,
        )
    )


def generated_target(from_file: str, specifier: str, repo_dir: str) -> bool:
    """Whether the relative ``specifier`` names a file that is absent from the
    checkout and gitignored as a TypeScript module: a generated file that has
    not been generated.

    Labelled so only when the ignored candidate is the ``.ts``/``.tsx`` file or
    the ``index.ts``/``index.tsx`` of a directory of that name, or a directory
    rule covers the directory the target would sit in. An ignore of ``*.js``
    says nothing about a target that does not exist for another reason (a typo).
    """
    import subprocess

    if not specifier.startswith((".", "..")):
        return False
    base = os.path.normpath(Path(from_file).parent / specifier)
    try:
        if _candidates(base):
            return False
    except _Unknown:
        return False  # several files could answer it: not an absent one
    stem = re.sub(r"\.(?:js|jsx|mjs|cjs)$", "", base)
    variants = [
        stem + ext for ext in (".ts", ".tsx")
    ] + [f"{stem}/index{ext}" for ext in (".ts", ".tsx")]
    try:
        if any(Path(v).exists() for v in [base, *variants]):
            return False
    except (OSError, ValueError):
        return False  # a name the OS cannot stat names no absent file either
    root = Path(source_index.checkout_root(repo_dir)).resolve()
    directory = os.path.dirname(base)
    try:
        done = subprocess.run(
            ["git", "-C", str(root), "check-ignore", "--", *variants, directory],
            capture_output=True,
            check=False,
            text=True,
        )
    except OSError:
        return False
    return done.returncode == 0 and bool(done.stdout.strip())


def _aliases_of(repo_dir: str, names: frozenset[str]) -> set[str]:
    """The other names ``names`` are re-exported under (see
    :func:`flag_cleanup.cross_file_keys.with_aliases`), once per run."""
    memo = source_index.run_memo("ts_aliases")
    key = (repo_dir, names)
    if memo is not None and key in memo:
        return memo[key]
    found = xk.with_aliases(repo_dir, "ts", set(names)) - names
    if memo is not None:
        memo[key] = found
    return found


def _stamp(path: str) -> bytes | None:
    """A digest of ``path``'s bytes; None when it cannot be read."""
    import hashlib

    try:
        return hashlib.sha1(Path(path).read_bytes()).digest()
    except OSError:
        return None


def _barrel_provider(module: str, name: str, stop: Path, outside) -> tuple[str, str] | None:
    """:func:`flag_cleanup.ts_barrels.provider_of` through the resolver
    :func:`references` uses, kept while no file it read changed: a package's
    barrel is asked once per importer otherwise, and walking every
    ``export *`` of a large one is the cost of the whole resolution.

    The answer also depends on which files EXIST (a specifier's candidates),
    so it is kept in a :func:`flag_cleanup.source_index.transform_memo`,
    dropped whenever the transform deletes a file; the run creates none.
    The contents of every module the walk read are checked by digest."""
    memo = source_index.transform_memo("ts_barrel_providers")
    key = (module, name, stop)
    if memo is not None and key in memo:
        end, stamps = memo[key]
        if all(_stamp(p) == stamp for p, stamp in stamps):
            return end
    seen = {module}

    def resolver(from_file: str, specifier: str) -> str | None:
        seen.add(from_file)
        target = _resolve(from_file, specifier, stop, workspace=True)
        if target is not None:
            seen.add(target)
        return target

    found = ts_barrels.provider_of(module, name, resolver, outside)
    end = found if isinstance(found, tuple) else None
    if memo is not None:
        memo[key] = (end, [(p, _stamp(p)) for p in sorted(seen)])
    return end


def references(
    path: str,
    source: str,
    declarations: tuple[xk.KeyDeclaration, ...],
    accessors: frozenset[str],
    repo_dir: str,
    *,
    beside: bool = False,
) -> tuple[list[xk.KeyReference], list[xk.Refusal]]:
    """``beside``: hand on the reads although the file also uses an enum entry
    in a way that is no read (:func:`_only_uses`); those uses are left out of the refusals."""
    root = ts_syntax._parse(source, _language(path))
    lines = source.splitlines()
    reads: list[xk.KeyReference] = []
    refused: list[xk.Refusal] = []

    #: The nodes a read was proven or a refusal given at.
    judged: set[int] = set()

    def refuse(node: Node, reason: str, entry: str = "") -> None:
        judged.add(node.id)
        line = node.start_point[0]
        text = lines[line].strip() if line < len(lines) else ""
        refused.append(xk.Refusal(path, line + 1, reason, text, entry, span=(node.start_byte, node.end_byte)))

    # Enum entries are judged apart from the constants: every name, module
    # and binding below the split is a constant's.
    entries = tuple(d for d in declarations if d.kind == xk.ENUM_ENTRY)
    default_exports = tuple(d for d in declarations if d.kind == xk.DEFAULT_EXPORT)
    declarations = tuple(d for d in declarations if d.kind not in (xk.ENUM_ENTRY, xk.DEFAULT_EXPORT))
    enums: dict[tuple[str, str], dict[str, xk.KeyDeclaration]] = {}
    for decl in entries:
        enums.setdefault((decl.module, decl.owner), {})[decl.name] = decl
    entry_members = {d.name for d in entries}

    names = {d.name for d in declarations}
    # The names a barrel hands them on under are spelled, and judged, like theirs.
    names |= _aliases_of(repo_dir, frozenset(names))
    if root.has_error:
        # A mention may sit in the part the parser could not read. Each
        # refusal is labelled by what it may be a mention of: the constants
        # once, and each entry the file spells on its own.
        mention = xk.mention_pattern(names)
        first = next((n for n, line in enumerate(lines) if mention.search(line)), None)
        if first is not None or not entries:
            first = first or 0
            refused.append(
                xk.Refusal(path, first + 1, xk.UNSUPPORTED_FORM, lines[first].strip() if lines else "")
            )
        for decl in entries:
            spelled = xk.mention_pattern([decl.name])
            hit = next((n for n, line in enumerate(lines) if spelled.search(line)), None)
            if hit is not None:
                refused.append(xk.Refusal(path, hit + 1, xk.UNSUPPORTED_FORM, lines[hit].strip(), decl.entry))
        return [], refused

    declared = {(d.module, d.name): d for d in declarations}
    # A module's default export is declared under the name `default`, which an
    # importer reaches by `import F from`, `import { default as F }` or a
    # barrel's `export { default as F } from`, and binds under its own name.
    declared.update({(d.module, d.name): d for d in default_exports})
    # A namespace import of the enum's file is a namespace binding too, so
    # that `ns.Flags.EnableX` is judged instead of skipped.
    constant_modules = frozenset(d.module for d in (*declarations, *default_exports))
    modules = constant_modules | frozenset(m for m, _owner in enums)
    stop = _stop_for(repo_dir)
    resolved: dict[str, str | None] = {}

    def resolve(specifier: str) -> str | None:
        if specifier not in resolved:
            resolved[specifier] = _resolve(path, specifier, stop, workspace=True)
        return resolved[specifier]

    def outside(from_file: str, specifier: str) -> bool:
        return package_outside(from_file, specifier, repo_dir)

    # A barrel can hand on only one of these names: ours, an enum's, or one a
    # barrel renames them to. Any other import is never followed.
    owners = frozenset(owner for _module, owner in enums)
    wanted = names | owners | _aliases_of(repo_dir, owners)
    if default_exports:
        wanted |= {DEFAULT_NAME} | _aliases_of(repo_dir, frozenset({DEFAULT_NAME}))

    def provider(module: str | None, name: str) -> tuple[str, str] | None:
        """``(module, name)`` of the declaration ``module`` re-exports as ``name``."""
        if module is None or module in modules or name not in wanted:
            return None
        return _barrel_provider(module, name, stop, outside)

    def through(module: str | None, name: str) -> xk.KeyDeclaration | None:
        """The declaration ``name`` is when ``module`` is a barrel re-exporting it
        (under the same name or a renamed one)."""
        end = provider(module, name)
        return declared.get(end) if end is not None else None

    def through_enum(module: str | None, name: str) -> tuple[str, str] | None:
        """The enum ``name`` is when ``module`` is a barrel re-exporting it. Its
        entries stay: the barrel's own re-export is an escape
        (:func:`enum_escapes`), so only the reads through it fold."""
        end = provider(module, name)
        return end if end is not None and end in enums else None

    def generated(module: str | None, name: str) -> tuple[str, str] | None:
        """The ``(barrel, specifier)`` of a generated, absent hop on the way to ``name``."""
        if module is None or module in modules:
            return None
        return ts_barrels.generated_hop(
            module, name, lambda f, s: _resolve(f, s, stop, workspace=True), lambda f, s: generated_target(f, s, repo_dir)
        )

    def generated_barrel(binding: _Binding, imported_name: str) -> bool:
        """Whether the import of ``imported_name`` goes through a barrel whose
        file, or a file it re-exports from, is gitignored and absent."""
        if binding.module is not None:
            return generated(binding.module, imported_name) is not None
        statement = _within(binding.node, ("import_statement",))
        spec = _string_value(statement.child_by_field_name("source")) if statement is not None else None
        return spec is not None and generated_target(path, spec, repo_dir)

    inside_repo = xk.within(Path(path).resolve(), Path(repo_dir).resolve())

    def removable_reexport(node: Node, export: Node) -> bool:
        """Whether ``node`` is the name of a plain ``export { NAME } from`` that
        the run removes with the constant it re-exports (see
        :mod:`flag_cleanup.ts_barrels`, which finds it again to remove it)."""
        allowed = ts_barrels.editable.get()
        if not inside_repo or node.parent is None or allowed is None:
            return False
        if str(Path(path).resolve()) not in allowed:
            return False
        specifier = node.parent
        if node not in (specifier.child_by_field_name("name"), specifier.child_by_field_name("alias")):
            return False
        resolver = lambda f, s: _resolve(f, s, stop, workspace=True)  # noqa: E731
        hop = ts_barrels.removable(specifier, path, resolver, set(declared), outside)
        if hop is None:
            return False
        recorded = ts_barrels.judged.get()
        if recorded is not None:
            recorded.add((str(Path(path).resolve()), hop.name, hop.source, hop.module))
        return True

    # Every binding OCCURRENCE in the file, by node. `binding_nodes` reads the
    # grammar's binding fields; an import names its locals without one, and an
    # import or export specifier's `name` is the other module's name, not a
    # binding here, so imports are collected separately.
    binding_ids: set[int] = set()
    count: dict[str, int] = {}

    binders: dict[str, list[Node]] = {}

    def bind(node: Node, local: str) -> None:
        if node.id not in binding_ids:
            binding_ids.add(node.id)
            count[local] = count.get(local, 0) + 1
            binders.setdefault(local, []).append(node)

    for node in ts_syntax.binding_nodes(root):
        if _within(node, ("import_statement", "export_clause", "import_alias")) is not None:
            continue
        bind(node, _text(node))
    undecodable_members: list[Node] = []
    # An enum member is a binding too: inside the enum's initialisers it
    # shadows any outer name (`B = f(K)` reads `E.K` once `K` is a member).
    # The grammar names members with `property_identifier`, which no binding
    # field reaches.
    for node in _walk(root):
        if node.type != "enum_body":
            continue
        for member in node.named_children:
            if member.type == "comment":
                continue
            name = member.child_by_field_name("name") if member.type == "enum_assignment" else member
            literal = name
            if literal is not None and literal.type == "computed_property_name":
                # `["K"] = 0` is member `K` as well; anything else computed
                # names a member this reading cannot know.
                inner = literal.named_children
                literal = inner[0] if len(inner) == 1 else None
            if literal is not None and literal.type == "property_identifier":
                bind(literal, _text(literal))
                continue
            # `"K" = 0` is member `K` too, and shadows `K` the same way.
            value = _string_value(literal) if literal is not None else None
            if value is not None:
                bind(literal, value)
            else:
                # An escape in the name, or a name that is not a literal: the
                # member could be any name, so skipping it would fail open.
                undecodable_members.append(member)

    bindings: list[_Binding] = []
    for node in _walk(root):
        if node.type == "import_statement":
            bindings.extend(_import_bindings(node, resolve, declared, modules, enums, through, through_enum))
        elif node.type == "import_alias":
            name = next((c for c in node.named_children if c.type == "identifier"), None)
            if name is not None:
                bindings.append(_Binding(name, _text(name), None, None, False))
    for binding in bindings:
        bind(binding.node, binding.local)
    # Only now, with every import counted: `import require from "./loader"`
    # makes `require` a local like any other.
    require_is_global = count.get("require", 0) == 0
    requires: list[_Binding] = []
    for node in _walk(root):
        if node.type == "variable_declarator":
            requires.extend(
                _require_bindings(node, resolve, declared, modules, require_is_global, enums, through, through_enum)
            )
    for binding in requires:
        bind(binding.node, binding.local)
    bindings.extend(requires)

    ours: dict[str, list[_Binding]] = {}
    for binding in bindings:
        if binding.declaration is not None or binding.namespace_of is not None or binding.enum_of is not None:
            ours.setdefault(binding.local, []).append(binding)

    def proof(local: str) -> _Binding | None:
        candidates = ours.get(local, [])
        if count.get(local, 0) == 1 and len(candidates) == 1 and candidates[0].provable:
            return candidates[0]
        return None

    generated_locals = {
        b.local
        for b in bindings
        if b.declaration is None
        and b.namespace_of is None
        and b.enum_of is None
        and _imported_name(b.node) in names
        and _within(b.node, ("import_statement",)) is not None
        and generated_barrel(b, _imported_name(b.node))
    }

    def unproven_reason(local: str) -> str:
        candidates = ours.get(local, [])
        if candidates and (count.get(local, 0) > 1 or any(c.require_rebound for c in candidates)):
            return xk.REBOUND
        if candidates and all(c.type_only for c in candidates):
            return xk.NOT_A_READ
        return xk.GENERATED_BARREL if local in generated_locals else xk.IMPORT_UNRESOLVED

    by_binding_node = {b.node.id: b for b in bindings}
    own_exports: dict[tuple[str, str], bool] = {}

    def declares_itself(module: str | None, name: str | None) -> bool:
        """Whether another module declares ``name`` itself (so it re-exports no other)."""
        if module is None or name is None or module in constant_modules:
            return False
        if (module, name) not in own_exports:
            try:
                text = Path(module).read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                own_exports[(module, name)] = False
            else:
                tree = ts_syntax._parse(text, _language(module))
                own_exports[(module, name)] = not tree.has_error and (
                    (module, None, name) in declared_names(module, text)
                )
        return own_exports[(module, name)]

    def foreign_own(binding: _Binding) -> bool:
        """A named import of another module's OWN constant of that name."""
        return (
            binding.declaration is None
            and binding.namespace_of is None
            and declares_itself(binding.module, _imported_name(binding.node))
        )

    def local_only(name: str) -> bool:
        """Whether every binding of ``name`` here is one that cannot be ours.

        A module-level constant reaches another file only through an import
        or a require of it, so a name this file binds itself -- a local, a
        parameter, its own ``export const`` -- is another constant that
        shares the name. Not a destructuring (``{ NAME } = require(...)``
        of a module that may re-export ours), and not an import unless the
        imported module declares the name itself.

        The question is asked of the whole FILE, not of the mention's scope:
        a mention that is free where it stands (outside the function that
        binds the name, say) is skipped too, as long as the file binds the
        name somewhere. That is safe because a free name resolves to a
        global, and our declaration is a module's export, which is never a
        global: only an import or a require reaches it. A name bound nowhere
        in the file is still refused, as the conservative choice.
        """
        nodes = binders.get(name, [])
        if not nodes:
            return False
        for node in nodes:
            binding = by_binding_node.get(node.id)
            if binding is not None:
                if not foreign_own(binding):
                    return False
            elif _within(node, ("object_pattern",)) is not None:
                return False
        return True

    def judge_entry(node: Node, parent: Node) -> bool:
        """Judge ``X.member`` against the enum entries; True when it was about one."""
        obj = parent.child_by_field_name("object")
        target = _unwrap(obj)
        plain = obj is not None and target is not None and target.id == obj.id
        if target is not None and target.type == "member_expression":
            if judge_qualified(node, _text(node), target, plain):
                return True
        elif target is None or target.type != "identifier":
            return False
        elif judge_owned(node, _text(node), target, plain, plain and _is_plain_member(parent)):
            return True
        if typed_entry(node, parent):
            return True
        if spread_roots().reaches(obj):
            # Read off an object that may spread the enum (`ax.features.X`,
            # `useAnalytics().features.X`): no fold follows it, so it is named
            # rather than skipped. The rest of the walk still judges it as a
            # constant's mention.
            for decl in sorted((m[_text(node)] for m in enums.values() if _text(node) in m), key=lambda d: d.entry):
                refuse(node, xk.IMPORT_UNRESOLVED, decl.entry)
        return False

    typed_cache: list[ts_enum_types.EnumTypes] = []

    def typed_entry(node: Node, parent: Node) -> bool:
        """Judge ``ax.features.X`` whose receiver's declared type is one of
        the enums (:mod:`flag_cleanup.ts_enum_types`); True when it was."""
        obj, member = parent.child_by_field_name("object"), _text(node)
        if (
            obj is None or obj.type != "member_expression" or not any(member in m for m in enums.values())
            or not _is_plain_member(parent)
        ):
            return False
        if not typed_cache:
            typed_cache.append(ts_enum_types.EnumTypes(path, repo_dir))
        types = typed_cache[0]
        if types.file is None or source_bytes.of(types.file.root) != source_bytes.of(root):
            return False
        enum = types.enum_of(obj, member)
        decl = enums.get(enum, {}).get(member) if enum is not None else None
        if decl is None or decl.holder:
            return False
        if _within(node, _NAMESPACE_BLOCKS) is not None:
            refuse(node, xk.UNSUPPORTED_FORM, decl.entry)
        elif _is_read(parent, accessors, positioned=False):
            reads.append(xk.KeyReference(path, _text(obj), member, "", decl))
            judged.add(node.id)
        else:
            refuse(node, xk.NOT_A_READ, decl.entry)
        return True

    roots_cache: list[ts_enum_spread.SpreadRoots] = []

    def spread_roots() -> ts_enum_spread.SpreadRoots:
        if not roots_cache:
            owners = frozenset(owner for _module, owner in enums)
            roots_cache.append(ts_enum_spread.SpreadRoots(root, path, owners, repo_dir))
        return roots_cache[0]

    def judge_qualified(node: Node, member: str, qualifier: Node, plain: bool = False) -> bool:
        """Judge ``member`` of ``ns.Flags`` (``qualifier``); True when it was about an entry.

        ``plain``: spelled ``ns.Flags.member`` itself, with no wrapper. A read
        through it with nothing optional about either access is then proven
        like ``Flags.member`` through a named import, and folded with
        ``ns.Flags`` as its owner's text.
        """
        inner = qualifier.child_by_field_name("object")
        owner_prop = qualifier.child_by_field_name("property")
        if owner_prop is None or owner_prop.type != "property_identifier":
            return False
        owned = [
            members[member]
            for (module, owner), members in enums.items()
            if owner == _text(owner_prop) and member in members
        ]
        if not owned:
            return False
        # `ns.Flags.EnableX`: proven or not, the namespace may be ours.
        bound = proof(_text(inner)) if inner is not None and inner.type == "identifier" else None
        if bound is not None and bound.namespace_of is not None:
            enum = enums.get((bound.namespace_of, _text(owner_prop)))
            if enum is None:
                # A module of our constants: it may re-export the enum.
                for decl in owned:
                    refuse(node, xk.IMPORT_UNRESOLVED, decl.entry)
            elif member in enum:
                decl = enum[member]
                if not plain or decl.holder or _within(node, _NAMESPACE_BLOCKS) is not None:
                    refuse(node, xk.UNSUPPORTED_FORM, decl.entry)
                elif (
                    _is_plain_member(node.parent)
                    and _is_plain_member(qualifier)
                    and _is_read(node.parent, accessors, positioned=False)
                ):
                    owner = f"{_text(inner)}.{_text(owner_prop)}"
                    reads.append(xk.KeyReference(path, owner, member, "", decl))
                    judged.add(node.id)
                else:
                    refuse(node, xk.NOT_A_READ, decl.entry)
        elif inner is not None and inner.type == "identifier" and _text(inner) in namespace_locals:
            for decl in owned:
                refuse(node, unproven_reason(_text(inner)), decl.entry)
        else:
            for decl in owned:
                refuse(node, xk.IMPORT_UNRESOLVED, decl.entry)
        return True

    def judge_owned(node: Node, member: str, target: Node, plain: bool, foldable: bool) -> bool:
        """Judge ``member`` of the identifier ``target``; True when it was about an entry.

        ``plain``: spelled ``target.member`` itself, so a mention that is not
        a read is just that. Any other spelling -- through a wrapper, a
        string subscript, a destructuring -- is a form no reader rule
        rewrites, and is refused as one even where it reads the key.
        ``foldable``: a plain member with nothing optional about it.
        """
        local = _text(target)
        bound = proof(local)
        if bound is not None and bound.enum_of is not None:
            decl = enums[bound.enum_of].get(member)
            if decl is None:
                return True  # another member of our enum: another flag
            if _within(node, _NAMESPACE_BLOCKS) is not None:
                refuse(node, xk.UNSUPPORTED_FORM, decl.entry)
            elif not plain:
                refuse(node, xk.UNSUPPORTED_FORM, decl.entry)
            elif decl.holder:
                # A constructed holder: only `Owner.X.<key field>` in the key
                # position is the key. The holder itself, and every other
                # member of it, is an object a read can change.
                outer = node.parent.parent if node.parent is not None else None
                field = outer.child_by_field_name("property") if outer is not None else None
                if (
                    foldable
                    and outer is not None
                    and outer.type == "member_expression"
                    and outer.child_by_field_name("object") == node.parent
                    and field is not None
                    and field.type == "property_identifier"
                    and _text(field) in decl.accessors
                    and _is_plain_member(outer)
                    and _is_read(outer, accessors, positioned=False)
                ):
                    reads.append(xk.KeyReference(path, local, member, _text(field), decl))
                    judged.add(node.id)
                else:
                    refuse(node, xk.NOT_A_READ, decl.entry)
            elif foldable and _is_read(node.parent, accessors, positioned=False):
                reads.append(xk.KeyReference(path, local, member, "", decl))
                judged.add(node.id)
            else:
                refuse(node, xk.NOT_A_READ, decl.entry)
            return True
        candidates = [b for b in ours.get(local, []) if b.enum_of is not None]
        if candidates:
            decl = enums[candidates[0].enum_of].get(member)
            if decl is not None:
                refuse(node, unproven_reason(local), decl.entry)
            return True
        # Named after our enum but imported from somewhere that may re-export
        # it, destructured from a require, or bound nowhere at all.
        for (module, owner), members in enums.items():
            if member not in members or not may_be_enum(local, module, owner):
                continue
            refuse(node, xk.IMPORT_UNRESOLVED, members[member].entry)
            return True
        return False

    def judge_spelled(node: Node, member: str, source_node: Node | None) -> bool:
        """Judge ``member`` taken off ``source_node`` by a subscript or a destructuring."""
        target = _unwrap(source_node)
        if target is None:
            return False
        if target.type == "member_expression":
            return judge_qualified(node, member, target)
        if target.type != "identifier":
            return False
        return judge_owned(node, member, target, False, False)

    def judge_pattern_key(node: Node, member: str, pattern: Node) -> bool:
        """Judge a destructuring key naming ``member`` in ``pattern``."""
        holder = pattern.parent
        if holder is None:
            return False
        if holder.type == "variable_declarator" and holder.child_by_field_name("name") == pattern:
            return judge_spelled(node, member, holder.child_by_field_name("value"))
        if holder.type == "assignment_expression" and holder.child_by_field_name("left") == pattern:
            return judge_spelled(node, member, holder.child_by_field_name("right"))
        if holder.type == "pair_pattern" and holder.child_by_field_name("value") == pattern:
            # `{ Flags: { EnableX } } = ...`: a nested pattern under the
            # enum's name, out of whatever the outer source is.
            key = holder.child_by_field_name("key")
            owned = [
                members[member]
                for (module, owner), members in enums.items()
                if key is not None and owner == _text(key) and member in members
            ]
            for decl in owned:
                refuse(node, xk.UNSUPPORTED_FORM, decl.entry)
            return bool(owned)
        return False

    def may_be_enum(local: str, module: str, owner: str) -> bool:
        """Whether ``local``, not proven to be the enum, could still be it."""
        nodes = binders.get(local, [])
        if not nodes:
            return local == owner  # bound nowhere: the conservative choice
        for binder in nodes:
            binding = by_binding_node.get(binder.id)
            if binding is not None and _within(binding.node, ("import_statement",)) is not None:
                # Resolving elsewhere, nowhere, or to a file that may
                # re-export it. A default import goes by its local name.
                imported = _imported_name(binding.node) or binding.local
                if imported == owner and not declares_itself(binding.module, owner):
                    return True
                continue
            if _takes_member(binder, owner):
                # `const F = require("./flags").Flags`, `= ns["Flags"]`: the
                # enum off whatever the value is, which may be its module.
                return True
            if _within(binder, ("object_pattern",)) is None:
                continue
            # `{ Flags }` or `{ Flags: F }` out of something that may be the
            # enum's module or a module re-exporting it.
            pair = binder.parent if binder.parent is not None and binder.parent.type == "pair_pattern" else None
            key = pair.child_by_field_name("key") if pair is not None else binder
            if key is not None and _text(key) == owner:
                return True
        return False

    named_locals = {b.local for bs in ours.values() for b in bs if b.declaration is not None}
    namespace_locals = {b.local for bs in ours.values() for b in bs if b.namespace_of is not None}
    token = xk.mention_pattern(names)
    read_locals: set[str] = set()
    owner_names = {owner for _module, owner in enums}
    all_entries = sorted((d for members in enums.values() for d in members.values()), key=lambda d: d.entry)

    def unresolved_require(call: Node) -> bool:
        """``require("<specifier>")`` naming no file: it may be an enum's module."""
        function = call.child_by_field_name("function")
        args = call.child_by_field_name("arguments")
        if function is None or function.type != "identifier" or _text(function) != "require":
            return False
        spec = _literal(args.named_children[0]) if args is not None and args.named_children else None
        return spec is not None and _may_be_module(spec) and resolve(spec) is None

    # Names a module object no specifier resolves for is bound to: a namespace
    # or default import, `import m = require(...)`, or `m = require(...)`.
    # An enum's own module resolves, and every use of it is the escape scan's.
    module_locals: set[str] = set()
    for node in _walk(root) if owner_names else ():
        if node.type == "import_statement":
            clause = next((c for c in node.named_children if c.type == "import_require_clause"), None)
            source_node = node.child_by_field_name("source") or (
                clause.child_by_field_name("source") if clause is not None else None
            )
            spec = _literal(source_node)
            if spec is None or not _may_be_module(spec) or resolve(spec) is not None:
                continue
            for part in _walk(node):
                if part.type in ("namespace_import", "import_require_clause"):
                    module_locals.update(_text(c) for c in part.named_children if c.type == "identifier")
                elif part.type == "import_clause":
                    module_locals.update(_text(c) for c in part.named_children if c.type == "identifier")
        elif node.type == "variable_declarator":
            name = node.child_by_field_name("name")
            value = _unwrap(node.child_by_field_name("value"))
            if name is not None and name.type == "identifier" and value is not None and value.type == "call_expression":
                if unresolved_require(value):
                    module_locals.add(_text(name))

    def allowed_take(take: Node) -> bool:
        """``const F = require("./flags").Flags``: the one take a name may hold.

        A ``const`` with that one declarator, not exported, through the global
        ``require`` of the file declaring that enum. The escape scan follows
        ``F``; the reads through it are judged here, at ``F.<member>``.
        """
        holder = take.parent
        call = take.child_by_field_name("object")
        prop = take.child_by_field_name("property")
        if (
            take.type != "member_expression"
            or holder is None
            or holder.type != "variable_declarator"
            or holder.child_by_field_name("value") != take
            or not _single_const(holder)
            or (holder.child_by_field_name("name") or holder).type != "identifier"
            or call is None
            or call.type != "call_expression"
            or prop is None
            or not require_is_global
        ):
            return False
        function = call.child_by_field_name("function")
        args = call.child_by_field_name("arguments")
        if function is None or function.type != "identifier" or _text(function) != "require":
            return False
        if args is None or len(args.named_children) != 1:
            return False
        spec = _string_value(args.named_children[0])
        module = resolve(spec) if spec is not None else None
        return module is not None and (module, _text(prop)) in enums

    def taken_owner(node: Node) -> str | None:
        """The enum ``node`` takes off something, if any.

        ``<expr>.Flags``, ``<expr>["Flags"]`` or the ``m.Flags`` of
        ``import F = m.Flags``, in no type position and not followed by a
        member of it (``ns.Flags.X`` is judged as a qualified mention of
        ``X``). Except for :func:`allowed_take`, a take is refused where it is
        taken, whatever then holds it: a name bound to the enum can hand it on
        in more ways than any reading of the file follows.
        """
        if node.type == "nested_identifier":
            if node.parent is None or node.parent.type != "import_alias":
                return None
            prop = node.child_by_field_name("property")
            owner = _text(prop) if prop is not None else None
        elif node.type == "member_expression":
            prop = node.child_by_field_name("property")
            owner = _text(prop) if prop is not None else None
        elif node.type == "subscript_expression":
            owner = _literal(node.child_by_field_name("index"))
        else:
            return None
        if owner not in owner_names or _in_type(node) or _within(node, ("import_statement",)) is not None:
            return None
        outer = node
        while outer.parent is not None and outer.parent.type in _TRANSPARENT:
            outer = outer.parent
        holder = outer.parent
        if holder is not None and holder.child_by_field_name("object") == outer:
            if holder.type == "member_expression":
                return None
            if holder.type == "subscript_expression" and _string_value(holder.child_by_field_name("index")) is not None:
                return None  # `ns.Flags["X"]`: judged as a spelling of the member
        if allowed_take(node):
            return None
        return owner

    def judge_take(node: Node, owner: str) -> None:
        """Refuse every entry of an enum taken off something.

        The enum object taken (``fn(require("./flags").Flags)``,
        ``o.F = m.Flags``, ``const F = pkg.Flags``) can reach every entry
        through a name no reading here follows, so each is refused with the
        reason a constant gets for the same spelling: ``unsupported-form`` off
        anything but a name, ``not-a-read`` off a proven namespace of the
        enum's file, and ``import-unresolved`` (or ``rebound``) off any other
        name.
        """
        everyone = [d for (_m, o), members in enums.items() if o == owner for d in members.values()]
        obj = node.child_by_field_name("object")
        if obj is None or obj.type != "identifier":
            reason, owned = xk.UNSUPPORTED_FORM, everyone
        else:
            local = _text(obj)
            bound = proof(local)
            if bound is None or bound.namespace_of is None:
                reason = unproven_reason(local) if local in namespace_locals else xk.IMPORT_UNRESOLVED
                owned = everyone
            elif (bound.namespace_of, owner) in enums:
                reason, owned = xk.NOT_A_READ, list(enums[(bound.namespace_of, owner)].values())
            else:
                reason, owned = xk.IMPORT_UNRESOLVED, everyone  # a module that may re-export it
        at = node.child_by_field_name("property") or node.child_by_field_name("index") or node
        for decl in sorted(owned, key=lambda d: d.entry):
            refuse(at, reason, decl.entry)

    def judge_lookup(node: Node) -> None:
        """``m[k]``, ``k`` not a string, off a module no specifier resolves.

        The enum, taken by a name computed at run time. A constant's twin is
        refused for spelling its name in a string; the name an enum is looked
        up by need not be spelled anywhere near.
        """
        if _literal(node.child_by_field_name("index")) is not None or _in_type(node):
            return
        target = _unwrap(node.child_by_field_name("object"))
        if target is None:
            return
        if target.type == "identifier" and _text(target) in module_locals:
            reason = xk.IMPORT_UNRESOLVED
        elif target.type == "call_expression" and unresolved_require(target):
            reason = xk.UNSUPPORTED_FORM
        else:
            return
        for decl in all_entries:
            refuse(node, reason, decl.entry)

    maybe: dict[str, tuple[xk.KeyDeclaration, ...]] = {}

    def judge_value(node: Node) -> None:
        """A bare name that may be the enum, used as anything but ``F.<member>``.

        A name proven to be the enum is the escape scan's to follow. One that
        is not, but may be (imported from a file that does not resolve, or may
        re-export it), is refused like a constant's: ``use(Flags)`` can hand
        the enum to code no reading here sees.
        """
        local = _text(node)
        if _in_type(node) or _within(node, ("import_statement",)) is not None:
            return
        parent = node.parent
        if parent is not None and parent.child_by_field_name("object") == node:
            if parent.type == "member_expression":
                return  # `F.member`: each member is judged on its own
            if parent.type == "subscript_expression" and _string_value(parent.child_by_field_name("index")) is not None:
                return  # `F["member"]`: judged as a spelling of the member
        bound = proof(local)
        if bound is not None and bound.enum_of is not None:
            return
        candidates = [b for b in ours.get(local, []) if b.enum_of is not None]
        if candidates:
            for decl in sorted(enums[candidates[0].enum_of].values(), key=lambda d: d.entry):
                refuse(node, unproven_reason(local), decl.entry)
            return
        if local not in maybe:
            maybe[local] = next(
                (
                    tuple(sorted(members.values(), key=lambda d: d.entry))
                    for (module, owner), members in enums.items()
                    if may_be_enum(local, module, owner)
                ),
                (),
            )
        for decl in maybe[local]:
            refuse(node, xk.IMPORT_UNRESOLVED, decl.entry)

    for node in _walk(root):
        kind = node.type
        if owner_names:
            taken = taken_owner(node)
            if taken is not None:
                judge_take(node, taken)
            elif kind == "subscript_expression":
                judge_lookup(node)
            elif kind in ("identifier", "shorthand_property_identifier") and node.id not in binding_ids:
                judge_value(node)
        if kind == "property_identifier" and _text(node) in entry_members:
            parent = node.parent
            prop = (
                parent.child_by_field_name("property")
                if parent is not None and parent.type == "member_expression"
                else None
            )
            if prop is not None and prop.id == node.id and judge_entry(node, parent):
                continue
            if (
                parent is not None
                and parent.type == "pair_pattern"
                and parent.child_by_field_name("key") == node
                and parent.parent is not None
                and judge_pattern_key(node, _text(node), parent.parent)
            ):
                continue
        if (
            kind == "shorthand_property_identifier_pattern"
            and _text(node) in entry_members
            and node.parent is not None
            and judge_pattern_key(node, _text(node), node.parent)
        ):
            continue
        if kind == "string" and _string_value(node) in entry_members:
            # `Flags["EnableX"]`. Its fragment is judged below for constants.
            parent = node.parent
            if (
                parent is not None
                and parent.type == "subscript_expression"
                and parent.child_by_field_name("index") == node
            ):
                judge_spelled(node, _string_value(node), parent.child_by_field_name("object"))
        if kind == "with_statement":
            refuse(node, xk.UNSUPPORTED_FORM)
            continue
        if kind == "string_fragment":
            if token.search(_text(node)) and _within(node, ("import_specifier",)) is None:
                refuse(node, xk.UNSUPPORTED_FORM)
            continue
        if kind == "property_identifier":
            parent = node.parent
            if (
                parent is None
                or not _is_qualified(parent)
                or _text(node) not in names
            ):
                continue
            prop = parent.child_by_field_name("property")
            if prop is None or prop.id != node.id:
                continue
            if _within(node, _NAMESPACE_BLOCKS) is not None:
                refuse(node, xk.UNSUPPORTED_FORM)
                continue
            obj = parent.child_by_field_name("object")
            if obj is None or obj.type != "identifier":
                refuse(node, xk.UNSUPPORTED_FORM)
                continue
            owner = _text(obj)
            bound = proof(owner)
            if bound is None or bound.namespace_of is None:
                if owner in namespace_locals:
                    refuse(node, unproven_reason(owner))
                else:
                    refuse(node, xk.IMPORT_UNRESOLVED)
            elif (bound.namespace_of, _text(node)) not in declared:
                refuse(node, xk.IMPORT_UNRESOLVED)  # another module's member
            elif _is_plain_member(parent) and _is_read(
                parent, accessors, holder=declared[(bound.namespace_of, _text(node))].holder
            ):
                reads.append(xk.KeyReference(path, owner, _text(node)))
                judged.add(node.id)
            else:
                refuse(node, xk.NOT_A_READ)
            continue
        if kind not in _NAME_LEAVES or node.id in binding_ids:
            continue
        text = _text(node)
        if text not in names and text not in named_locals and text not in namespace_locals:
            continue
        if _within(node, ("import_statement",)) is not None:
            continue  # the import itself; judged from its binding below
        if text in namespace_locals and not any(
            b.namespace_of in constant_modules for b in ours.get(text, [])
        ):
            continue  # the enum's module only: its object is no constant's business
        if _within(node, _NAMESPACE_BLOCKS) is not None:
            refuse(node, xk.UNSUPPORTED_FORM)
            continue
        if text in namespace_locals:
            parent = node.parent
            if (
                parent is not None
                and _is_qualified(parent)
                and parent.child_by_field_name("object") is not None
                and parent.child_by_field_name("object").id == node.id
                and parent.child_by_field_name("property") is not None
                and parent.child_by_field_name("property").type == "property_identifier"
            ):
                continue  # `ns.member`: the member is judged on its own
            bound = proof(text)
            refuse(node, xk.NOT_A_READ if bound is not None else unproven_reason(text))
            continue
        export = _within(node, ("export_statement",))
        if export is not None and export.child_by_field_name("source") is not None:
            if removable_reexport(node, export):
                continue  # a barrel's line for the constant: removed with it
            refuse(node, xk.IMPORT_UNRESOLVED)  # a re-export through a barrel
            continue
        bound = proof(text)
        if bound is None and text in names and not ours.get(text) and local_only(text):
            continue  # this file's own constant of the same name
        if bound is None or bound.declaration is None:
            refuse(node, unproven_reason(text))
        elif kind == "identifier" and _is_read(node, accessors, holder=bound.declaration.holder):
            reads.append(xk.KeyReference(path, None, text))
            read_locals.add(text)
        else:
            refuse(node, xk.NOT_A_READ)

    for member in undecodable_members:
        refuse(member, xk.UNSUPPORTED_FORM)

    # The imports and requires, each judged once.
    for binding in bindings:
        if binding.enum_of is not None:
            continue  # judged at each `Flags.<member>`; the import is the fold's to strand
        if binding.namespace_of is not None:
            if binding.namespace_of in constant_modules and (
                count.get(binding.local, 0) > 1 or binding.require_rebound
            ):
                refuse(binding.node, xk.REBOUND)
            continue
        imported_name = _imported_name(binding.node)
        if binding.declaration is None:
            # A declared name imported from anywhere else: that module may
            # re-export ours.
            if (
                imported_name in names
                and _within(binding.node, ("import_statement",))
                and not foreign_own(binding)
            ):
                refuse(binding.node, xk.GENERATED_BARREL if binding.local in generated_locals else xk.IMPORT_UNRESOLVED)
            continue
        if binding.unsupported:
            refuse(binding.node, xk.UNSUPPORTED_FORM)
        elif binding.type_only:
            refuse(binding.node, xk.NOT_A_READ)
        elif count.get(binding.local, 0) > 1 or binding.require_rebound:
            refuse(binding.node, xk.REBOUND)
        elif not binding.provable:
            refuse(binding.node, xk.IMPORT_UNRESOLVED)
        elif binding.local not in read_locals:
            # Nothing removes an import with no read to remove, and it would
            # name an export the same run deletes.
            refuse(binding.node, xk.NOT_A_READ)

    if refused and not (beside and _only_uses(refused, entries, root, accessors)):
        return [], refused
    if _refuse_spelled_key(root, declarations + entries, judged, refuse, namespace_locals, unproven_reason):
        # The file may still read the key off a flag map: folding its proven
        # reads would leave that one live in a file that looks rewritten.
        return [], refused
    return reads, [] if beside else refused


def _only_uses(
    refused: list[xk.Refusal], entries: tuple[xk.KeyDeclaration, ...], root: Node, accessors: frozenset[str]
) -> bool:
    """Whether every refusal is a use of an entry of a plain ``enum`` that is
    no flag read (``other(Flags.X)``, ``case Flags.X:``). A call of an accessor
    in a form no rule rewrites (``getFlag({ ...rest, key: Flags.X })``) is one,
    and stays live."""
    held = {d.entry for d in entries if _plain_enum(d, once=True)}
    readers = _READ_CALLEES | accessors | set(rule_synthesis.positions_of(accessors))
    return all(
        r.reason == xk.NOT_A_READ and r.entry in held and r.span[0] >= 0
        and not _handed_to(root.descendant_for_byte_range(*r.span), readers)
        for r in refused
    )


def _handed_to(node: Node | None, names: frozenset[str] | set[str]) -> bool:
    """Whether ``node`` is part of an argument of a call of one of ``names``."""
    while node is not None and node.type not in ("statement_block", "program"):
        call = node.parent
        if node.type == "arguments" and call is not None and call.type == "call_expression":
            function = _unwrap(call.child_by_field_name("function"))
            if function is not None and function.type == "member_expression":
                function = function.child_by_field_name("property")
            if function is not None and _text(function) in names:
                return True
        node = call
    return False


def _key_spellings(root: Node, keys: frozenset[str]):
    """Every property, destructured key or shorthand pattern spelling one of
    ``keys``, with the node it is taken off (``None`` when unknown)."""
    for node in _walk(root):
        if node.type not in ("property_identifier", "shorthand_property_identifier_pattern"):
            continue
        if _text(node) not in keys:
            continue
        parent = node.parent
        if parent is None:
            continue
        if node.type == "shorthand_property_identifier_pattern":
            yield node, _pattern_source(parent)
        elif parent.type == "member_expression" and parent.child_by_field_name("property") == node:
            yield node, parent.child_by_field_name("object")
        elif parent.type == "pair_pattern" and parent.child_by_field_name("key") == node:
            yield node, _pattern_source(parent.parent)


def _pattern_source(pattern: Node | None) -> Node | None:
    """The value an object pattern destructures, when it is a declarator's."""
    if pattern is None or pattern.type != "object_pattern":
        return None
    holder = pattern.parent
    if holder is not None and holder.type == "variable_declarator" and holder.child_by_field_name("name") == pattern:
        return holder.child_by_field_name("value")
    return None


def _refuse_spelled_key(root, declarations, judged, refuse, namespace_locals, unproven_reason) -> bool:
    """Refuse every spelling of the key itself as a property, a destructured
    key or a shorthand pattern that was not proven to be a read of a
    declaration (``Keys.IS_X``, ``ns.IS_X``) nor refused already.

    ``flags.IS_X`` with ``IS_X`` the key: whatever the declarations are
    called, that may read the key off a flag map (an imported JSON file, a
    hook's result), which no rule rewrites. Labelled for the constants and
    for every entry, so each declaration of the key stays. True when it
    refused one.
    """
    # A `key-aliases` spelling only, like the holder test in
    # `piranha_runner._names_key`: for any other key a property of that name
    # (`cart.checkout()`, `props.search`) stays what it always was, residue.
    keys = frozenset(d.key for d in declarations if d.key and ts_key_names.aliased(d.key))
    if not keys:
        return False
    refused = False
    labels = sorted({d.entry for d in declarations if d.kind == xk.ENUM_ENTRY})
    if any(d.kind != xk.ENUM_ENTRY for d in declarations):
        labels.insert(0, "")
    for node, source in _key_spellings(root, keys):
        if node.id in judged:
            continue
        taken = _unwrap(source)
        if taken is None or taken.type != "identifier":
            reason = xk.UNSUPPORTED_FORM
        elif _text(taken) in namespace_locals:
            reason = unproven_reason(_text(taken))
        else:
            reason = xk.IMPORT_UNRESOLVED
        for label in labels:
            refuse(node, reason, label)
        refused = True
    return refused


def _imported_name(local: Node) -> str | None:
    """The exported name an import specifier asks for, given its local node."""
    specifier = local.parent
    if specifier is None or specifier.type != "import_specifier":
        return None
    name = specifier.child_by_field_name("name")
    if name is None:
        return None
    if name.type == "string":
        return _string_value(name)
    return _text(name)


def declared_names(path: str, source: str) -> set[xk.QualifiedName]:
    """Every name ``path`` exports through ``export const``/``let``/``var``/``enum``.

    Keyed by the file's own path, which is a declaration's module here, so no
    other file can ever declare the same qualified name: a specifier resolves
    to one file, never to whichever of two a build picks.
    """
    root = ts_syntax._parse(source, _language(path))
    found: set[xk.QualifiedName] = set()
    for node in root.named_children:
        if node.type != "export_statement":
            continue
        for declaration in node.named_children:
            if declaration.type == "enum_declaration":
                name = declaration.child_by_field_name("name")
                if name is not None:
                    found.add((path, None, name.text.decode("utf-8", "replace")))
                continue
            if declaration.type not in ("lexical_declaration", "variable_declaration"):
                continue
            for declarator in declaration.named_children:
                name = declarator.child_by_field_name("name")
                if declarator.type == "variable_declarator" and name is not None:
                    found.add((path, None, name.text.decode("utf-8", "replace")))
    return found


# --- where the enum object goes ---------------------------------------------------
#
# A TypeScript enum is an object, and code holding it can reach every entry
# without spelling one. Its entries are folded or reported `kept` only when
# every use of the file declaring it, and of the enum, anywhere in the
# repository is one of the shapes below. Anything else is an escape, and
# refuses every entry of the enum at the line that lets it out.

#: What a use of a name may be spelled as.
_USE_LEAVES = ("identifier", "shorthand_property_identifier", "shorthand_property_identifier_pattern")
#: A quoted string anywhere in a file that could not be parsed.
_QUOTED = re.compile(r"""(["'`])([^"'`\\\n]*)\1""")
#: A specifier whose last segment is `.` or `..` (`"."`, `"../.."`,
#: `"./sub/.."`): it names a directory without spelling its name.
_DOTS = r"""(?P<q>["'`])(?:[^"'`\n]*/)?\.\.?/?(?P=q)"""


#: A call that loads every file a pattern or a directory matches. Spelled out
#: for the prefilter: the pattern need not name the file it loads. Astro's
#: ``Astro.glob`` is ``import.meta.glob`` in a component's frontmatter.
_GLOB_LOADERS = (
    r"import\s*\.\s*meta\s*\.\s*(?:glob|webpackContext)|require\s*\.\s*context|\bAstro\s*\.\s*glob\b"
)
#: Where a glob pattern stops being a literal directory.
_GLOB_MAGIC = re.compile(r"[*?\[{(]")
#: What makes an import or require specifier a glob (``import * as all from
#: "./*.ts"``) rather than a path.
_GLOB_SPECIFIER = re.compile(r"[*?{\[]")
#: A string with glob magic in it where a specifier is judged as a glob:
#: after ``from``, ``import`` or ``require``, past any spaces, comments and
#: ``(``. For the prefilter: such a specifier need not name the file it loads.
_GLOB_STRINGS = (
    r"""\b(?:from|import|require)(?:\s|\(|/\*[\s\S]*?\*/|//[^\n]*)*"""
    r"""(?:["'][^"'\n]*[*?{\[]|`[^`$]*[*?{\[])"""
)
#: Members that load the module their argument names, as ``require`` does: a
#: test runner's way past its mocks (``jest.requireActual(...)``,
#: ``vi.importActual(...)``). Keyed by the member's name alone, because a
#: runner's global can be imported under another name. ``module.require``
#: is the other such member, and only off ``module``.
_MEMBER_LOADERS = frozenset({"requireActual", "requireMock", "importActual", "importMock"})
#: An ``import(...)``, ``require(...)`` or member loader call whose specifier
#: is not one plain string (``import(`./pages/${p}`)``, ``require(path)``,
#: ``module.require(p)``), ``require`` or a member loader taken as anything
#: but a call (``const r = require``, ``(0, require)(...)``,
#: ``const c = require.context``, ``const r = module.require``), or
#: ``createRequire``, which makes a loader under any name. For the
#: prefilter: none of them need name the file it loads.
_COMPUTED_LOADS = (
    r"""\b(?:import|require|requireActual|requireMock|importActual|importMock)\s*\((?!\s*(?:/\*[\s\S]*?\*/\s*)*"""
    r"""(?:"[^"\\\n]*"|'[^'\\\n]*'|`[^`\\$\n]*`)\s*[,)])"""
    r"""|\b(?:require|requireActual|requireMock|importActual|importMock)\b"""
    r"""(?!\s*(?:\(|\.\s*(?:resolve|main|cache)\b))"""
    r"""|\bcreateRequire\b"""
)
#: Every character a glob gives a meaning to, for reading the literal text
#: a pattern ends in.
_GLOB_SPECIAL = re.compile(r"[*?\[\]{}()!+@|\\]")
#: The extensions of a file that can be a script, and so can import a module.
_SCRIPT_EXTENSIONS = tuple(sorted((_MODULE_EXTENSIONS - {""}) | source_index.COMPONENT_SUFFIXES))
#: A brace with no brace inside it, expanded first.
_BRACE = re.compile(r"\{([^{}]*)\}")


#: A call in a component's markup that loads a module: Svelte's
#: ``{#await import("./flags") then m}``, or a loader.
_MARKUP_LOADS = re.compile(r"\b(?:import|require)\s*\(|" + _GLOB_LOADERS)
_MARKUP_LOADER = re.compile(_GLOB_LOADERS)
#: A static specifier in a component's markup: ``from "./flags"`` or
#: ``import "./flags"``, past any spaces and comments. Markup holds one when
#: its code was cut short, as an Astro frontmatter is by a ``---`` line
#: inside a template literal. Quoted with ``'`` or ``"`` only: a static
#: specifier is never a template literal, and prose quoting code after the
#: word ("from `bg-{color}-600`", in an ``.mdx`` document) is not one.
#: Not after a quote or a ``.``: ``"from": {`` is a JSON key and
#: ``Array.from("…")`` a call, neither a specifier.
_MARKUP_SPECIFIER = re.compile(r"""(?<!["'`.])\b(?:from|import)(?:\s|/\*[\s\S]*?\*/|//[^\n]*)*(["'])[^"'`\n]*\1""")
_SCRIPT_OPEN = re.compile(r"<script\b", re.IGNORECASE)
#: A whole ``<script ...>`` opening tag, past quoted attribute values.
_SCRIPT_TAG = re.compile(r"""<script\b(?:[^>"']|"[^"]*"|'[^']*')*>""", re.IGNORECASE)
_SCRIPT_CLOSE = re.compile(r"</script", re.IGNORECASE)
#: An Astro frontmatter fence: a line of ``---``.
_FENCE = re.compile(r"^---[ \t]*\r?$", re.MULTILINE)
#: A ``<template ...>`` opening tag, and a ``src`` attribute in one: Vue
#: loads that block's markup from another file.
_TEMPLATE_TAG = re.compile(r"""<template\b(?:[^>"']|"[^"]*"|'[^']*')*>""", re.IGNORECASE)
_SRC = re.compile(r"\ssrc\s*=", re.IGNORECASE)
#: A script tag's ``lang`` attribute.
_LANG = re.compile(r"""\blang\s*=\s*["']?([\w-]+)""", re.IGNORECASE)


#: A Markdown code fence's opening line: three or more backticks or tildes,
#: indented by at most three spaces, and its info string.
_MD_FENCE = re.compile(r" {0,3}(`{3,}|~{3,})(.*)")
#: An MDX ESM line: ``import``/``export`` at the start of a line.
_MDX_ESM = re.compile(r"(?:import|export)\b")
#: An ESM line between first-line ``---`` fences, which a plain MDX reads as
#: a thematic break and so runs: ``import: x`` is a YAML key, not one.
_YAML_ESM = re.compile(
    r"""import\s+(?:[{*"'$A-Za-z_])|export\s+(?:[{*]|default\b|const\b|let\b|var\b|function\b|class\b|async\b|type\b|interface\b|enum\b)"""
)
#: An inline code span: a run of backticks closed by a run of the same
#: length, inside one paragraph.
_MD_CODE_SPAN = re.compile(r"(?<!`)(`+)(?!`)(?:(?!\n[ \t]*\n)[\s\S])*?(?<!`)\1(?!`)")
_OPENERS = {"(": ")", "[": "]", "{": "}"}
#: The words after which a ``/`` opens a regular expression rather than divides.
_REGEX_KEYWORDS = frozenset(
    "return typeof instanceof in of new delete void throw case do else yield await default extends".split()
)


def _divides(source: str, index: int) -> bool:
    """Whether the ``/`` at ``index`` is provably a division, by a rule that
    needs no comment or string parsing. Both must hold: nothing before it on
    its line is a ``/``, quote or backtick (so no comment, string, template or
    earlier regular expression can sit there), and, past spaces and tabs
    alone, it follows an identifier or number that is no keyword, or a ``]``.
    Everything else may open a regular expression, whose brackets and quotes
    the ESM lexer cannot read: the caller then calls the rest of the document
    code. The first such ``/`` ends the scan, so this is linear."""
    start = source.rfind("\n", 0, index) + 1
    before = source[start:index]
    if any(char in before for char in "/'\"`"):
        return False
    before = before.rstrip(" \t")
    if not before:
        return False
    if before[-1] == "]":
        return True
    end = len(before)
    begin = end
    while begin > 0 and (before[begin - 1].isalnum() or before[begin - 1] in "_$."):
        begin -= 1
    word = before[begin:end]
    if not word or word.endswith("."):
        return False
    if word[0].isdigit():
        return True
    return word.rsplit(".", 1)[-1] not in _REGEX_KEYWORDS


def _lines(source: str) -> list[tuple[int, int, str]]:
    """``(start, end, text)`` of each line, ``end`` past its newline, ``text``
    without its line ending."""
    found = []
    position = 0
    for line in source.splitlines(keepends=True):
        found.append((position, position + len(line), line.rstrip("\r\n")))
        position += len(line)
    return found


def _esm_end(source: str, start: int, doubtful: set[int] | None = None) -> int:
    """Where an MDX ESM block starting at ``start`` ends: at the first blank
    line reached with every bracket, string, template literal (``${}`` holes
    included) and block comment of the JavaScript so far closed; else at the
    end of the document. A blank line inside an exported template literal is
    still ESM, so a ``~~~`` or a fence line below it is no fence. A ``/``
    that is no comment and no provable division may open a regular expression
    (``/}/``), which this lexer does not read: the rest of the document is
    then code, never a fence. Either way (a ``/`` in doubt, or the end
    reached with something still open, such as an apostrophe in JSX text
    read as a string), ``start`` goes into ``doubtful`` (when given): that
    code may run on into prose."""
    stack: list[str] = []
    index = start
    length = len(source)
    while index < length:
        char = source[index]
        top = stack[-1] if stack else None
        if top == "`":
            if char == "\\":
                index += 2
                continue
            if char == "`":
                stack.pop()
            elif source.startswith("${", index):
                stack.append("${")
                index += 2
                continue
            index += 1
            continue
        if top == "/*":
            if source.startswith("*/", index):
                stack.pop()
                index += 2
                continue
            index += 1
            continue
        if char in "'\"":
            close = index + 1
            while close < length and source[close] not in (char, "\n"):
                close += 2 if source[close] == "\\" else 1
            index = close + 1
            continue
        if source.startswith("//", index):
            newline = source.find("\n", index)
            index = length if newline < 0 else newline
            continue
        if source.startswith("/*", index):
            stack.append("/*")
            index += 2
            continue
        if char == "/" and not _divides(source, index):
            if doubtful is not None:
                doubtful.add(start)
            return length  # maybe a regex literal: in doubt, the rest is code
        if char == "`":
            stack.append("`")
        elif char in _OPENERS:
            stack.append(char)
        elif char in ")]}" and stack:
            if stack[-1] == "${" and char == "}":
                stack.pop()  # back in the template literal
            elif _OPENERS.get(stack[-1]) == char:
                stack.pop()
        elif char == "\n" and not stack:
            line_end = source.find("\n", index + 1)
            following = source[index + 1 : length if line_end < 0 else line_end]
            if not following.strip():
                return index + 1
        index += 1
    if doubtful is not None:
        doubtful.add(start)  # never closed: a string or bracket may have run into prose
    return length


def _mdx_layout(source: str, doubtful: set[int] | None = None) -> list[tuple[int, int, str]]:
    """An MDX document cut into ``(start, end, kind)`` regions, in one pass
    over its lines: ``"text"`` for the leading YAML frontmatter and each
    closed fenced code block (MDX prints them and never runs them),
    ``"code"`` for each ESM block (:func:`_esm_end`), ``"prose"`` for the
    rest, markup and JSX.

    ESM and fences are found in the same scan, so a fence never starts inside
    ESM, nor ESM inside a fence. A fence is CommonMark's: a backtick fence
    whose info string holds a backtick is no fence. Anything in doubt stays
    code or prose, never text: an unclosed fence or frontmatter is not text
    (CommonMark would run it to the end, and a mistake there would hide real
    imports). ``doubtful`` (when given) collects the start of each ESM block
    whose end :func:`_esm_end` could not find: it may hold prose."""
    lines = _lines(source)
    regions: list[tuple[int, int, str]] = []
    index = 0
    #: Per fence character, the shortest marker that found no closer: no
    #: later opener of that length or more can find one either, so an
    #: unclosed opener costs one scan, not one per opener.
    unclosed: dict[str, int] = {}
    if lines and lines[0][2].rstrip() == "---":
        closing = next((n for n in range(1, len(lines)) if lines[n][2].rstrip() == "---"), None)
        if closing is not None:
            holds_esm = any(_YAML_ESM.match(lines[n][2]) for n in range(1, closing))
            regions.append((0, lines[closing][1], "code" if holds_esm else "text"))
            index = closing + 1
    while index < len(lines):
        start, end, text = lines[index]
        fence = _MD_FENCE.fullmatch(text)
        if fence is not None and not (fence.group(1)[0] == "`" and "`" in fence.group(2)):
            marker = fence.group(1)
            closing = None
            if len(marker) < unclosed.get(marker[0], len(marker) + 1):
                closer = re.compile(rf" {{0,3}}{re.escape(marker[0])}{{{len(marker)},}}[ \t]*")
                closing = next((n for n in range(index + 1, len(lines)) if closer.fullmatch(lines[n][2])), None)
                if closing is None:
                    unclosed[marker[0]] = len(marker)
            if closing is not None:
                regions.append((start, lines[closing][1], "text"))
                index = closing + 1
                continue
        if _MDX_ESM.match(text):
            block_end = _esm_end(source, start, doubtful)
            regions.append((start, block_end, "code"))
            while index < len(lines) and lines[index][0] < block_end:
                index += 1
            continue
        if regions and regions[-1][2] == "prose":
            regions[-1] = (regions[-1][0], end, "prose")
        else:
            regions.append((start, end, "prose"))
        index += 1
    return regions


def _component_view(path: str, source: str) -> str:
    """The source a component scan reads: as it is, except that an MDX
    document's fenced code blocks, its frontmatter and the inline code spans
    of its prose are blanked (every character but a newline turned to a
    space). They are text MDX prints and never runs, so ``"from": {`` in a
    JSON sample or ``import("./flags")`` in a code span is no use of a module.
    Its ESM stays (:func:`_mdx_layout`): an MDX document is never rewritten,
    so a static import there that names the module is a use of it
    (:func:`component_match`). A code span counts only with both ends in one
    stretch of prose."""
    if not path.endswith(".mdx"):
        return source
    blank: list[tuple[int, int]] = []
    for start, end, kind in _mdx_layout(source):
        if kind == "text":
            blank.append((start, end))
        elif kind == "prose":
            blank.extend(span.span() for span in _MD_CODE_SPAN.finditer(source, start, end))
    out = list(source)
    for start, end in blank:
        for index in range(start, end):
            if out[index] not in "\r\n":
                out[index] = " "
    return "".join(out)


def _script_regions(path: str, source: str) -> list[tuple[int, int, int]] | None:
    """The ``(tag, start, end)`` offsets of a component file's code: each
    ``<script ...>...</script>`` block, from its opening tag at ``tag`` (a
    ``src`` attribute loads a file) and its code from ``start`` to ``end``,
    and in an Astro file its frontmatter between the leading ``---`` fences,
    which has no tag (``tag`` is ``start``). None when they cannot be told
    apart from the markup: a ``<script`` whose tag or block is never closed,
    or a ``---`` fence that does not close or has markup before it."""
    regions: list[tuple[int, int, int]] = []
    start = 0
    if path.endswith(".astro"):
        opener = _FENCE.search(source)
        if opener is not None:
            closer = _FENCE.search(source, opener.end())
            if source[: opener.start()].strip() or closer is None:
                return None
            regions.append((opener.end(), opener.end(), closer.start()))
            start = closer.end()
    while (opened := _SCRIPT_OPEN.search(source, start)) is not None:
        tag = _SCRIPT_TAG.match(source, opened.start())
        if tag is not None and path.endswith(".astro") and tag.group(0)[:-1].rstrip().endswith("/"):
            # `<script type="application/ld+json" set:html={...} />`: Astro
            # closes a self-closing tag (HTML would not), so it holds no code.
            regions.append((tag.start(), tag.end(), tag.end()))
            start = tag.end()
            continue
        close = _SCRIPT_CLOSE.search(source, tag.end()) if tag is not None else None
        if tag is None or close is None:
            return None
        regions.append((tag.start(), tag.end(), close.start()))
        start = close.end()
    return regions


def component_match(path: str, source: str, patterns: tuple[re.Pattern[str], ...]) -> int | None:
    """Where the markup of a Vue, Svelte or Astro file can first use an enum:
    a match of ``patterns`` in a script's opening tag, a loader call or an
    ``import(...)``/``require(...)`` whose argument they match, as in
    Svelte's ``{#await import("./flags")}``, or a static ``from``/``import``
    specifier they match. The last is code the region finder lost: an Astro
    frontmatter ends at the first ``---`` line, even one inside a template
    literal, and the imports after it land in the markup. Markup text
    (``<h1>Feature flags</h1>``) is no use. Its code is judged by
    :func:`component_escapes`. When that code cannot be found (see
    :func:`_script_regions`), a match anywhere is one. An MDX document's
    code samples are not markup (:func:`_component_view`)."""
    source = _component_view(path, source)
    regions = _script_regions(path, source)
    if regions is None:
        return min((m.start() for p in patterns if (m := p.search(source))), default=None)
    hits = [m.start() for tag, start, _end in regions for p in patterns if (m := p.search(source, tag, start))]
    edges = [0] + [offset for tag, _start, end in regions for offset in (tag, end)] + [len(source)]
    for begin, end in zip(edges[::2], edges[1::2]):
        for load in _MARKUP_LOADS.finditer(source, begin, end):
            if _MARKUP_LOADER.match(load.group()):
                hits.append(load.start())
                break
            close = source.find(")", load.end(), end)
            stop = end if close < 0 else close + 1
            if any(p.search(source, load.start(), stop) for p in patterns):
                hits.append(load.start())
                break
        for spec in _MARKUP_SPECIFIER.finditer(source, begin, end):
            if any(p.search(source, spec.start(), spec.end()) for p in patterns):
                hits.append(spec.start())
                break
    return min(hits, default=None)


def _relative_root(reader: str, spec: str | None) -> Path | None:
    """The directory ``spec`` names from ``reader``'s, followed through links;
    None when it is not a plain relative path (computed, an alias, root-relative)."""
    if spec is None or not (spec in (".", "..") or spec.startswith(("./", "../"))) or not probable_path(spec):
        return None
    return Path(os.path.normpath(Path(reader).parent / spec)).resolve()


def _glob_root(reader: str, pattern: str | None, base: Path | None = None) -> Path | None:
    """The literal directory a glob pattern starts in: ``./widgets`` for
    ``./widgets/**/*.ts``. None when that cannot be told: a computed pattern,
    an alias, or one that can climb out of that directory again (a ``{`` or a
    ``..`` after it, as in ``./{x,../flags}/*.ts``), or one with no literal
    directory at all (``**/*.ts``). A pattern starting with
    ``/`` starts in ``base``, when given, unless its directory climbs with a
    ``..``: then it is None too."""
    if pattern is None:
        return None
    magic = _GLOB_MAGIC.search(pattern)
    literal = pattern[: magic.start()] if magic else pattern
    cut = literal.rfind("/")
    if cut < 0:
        # Not a path: Vite runs a leading ``**`` from ``/``.
        return None
    directory, rest = pattern[:cut], pattern[cut:]
    if "{" in rest or ".." in rest:
        return None
    if base is not None and pattern.startswith("/"):
        if ".." in directory.split("/"):
            return None
        return Path(os.path.normpath(base / directory.lstrip("/"))).resolve()
    return _relative_root(reader, directory)


def _expanded(pattern: str, limit: int = 64) -> list[str] | None:
    """``pattern`` with its braces expanded (``*.{json,ts}`` is ``*.json`` and
    ``*.ts``); None past ``limit`` alternatives."""
    done: list[str] = []
    todo = [pattern]
    while todo:
        current = todo.pop()
        brace = _BRACE.search(current)
        if brace is None:
            done.append(current)
        else:
            todo.extend(current[: brace.start()] + alt + current[brace.end() :] for alt in brace.group(1).split(","))
        if len(done) + len(todo) > limit:
            return None
    return done


def _may_load_script(pattern: str) -> bool:
    """Whether a glob ``pattern`` can match a script at all.

    It cannot when every name it matches ends in a literal extension that is
    not a script's: ``*.json``, ``**/*.md``, ``*.{json,yaml}``,
    ``logo.svg?url``. The literal text a file name pattern ends in must end
    in a script's extension, or, after a wildcard, be the end of one
    (``*.[jt]s``).
    """
    expansions = _expanded(pattern)
    if expansions is None:
        return True
    for expansion in expansions:
        name = expansion.rpartition("/")[2]
        parts = _GLOB_SPECIAL.split(name)
        tail = parts[-1].lower()
        if any(tail.endswith(ext) or (len(parts) > 1 and ext.endswith(tail)) for ext in _SCRIPT_EXTENSIONS):
            return True
    return False


def _computed_pattern(node: Node | None) -> str | None:
    """The glob a computed specifier can match, read as a bundler reads one:
    its literal text kept, and each part computed at run time a ``*``
    (``./pages/*`` for ``import(`./pages/${p}`)`` or
    ``require("./pages/" + p)``). None when it does not start with literal
    text, or a string in it has an escape."""
    parts: list[str] = []

    def add(part: Node | None) -> bool:
        part = _unwrap(part)
        if part is None:
            return False
        operator = part.child_by_field_name("operator") if part.type == "binary_expression" else None
        if operator is not None and _text(operator) == "+":
            return add(part.child_by_field_name("left")) and add(part.child_by_field_name("right"))
        if part.type == "string":
            value = _string_value(part)
            if value is None:
                return False
            parts.append(value)
        elif part.type == "template_string":
            for child in part.named_children:
                if child.type == "string_fragment":
                    parts.append(_text(child))
                elif child.type == "template_substitution":
                    parts.append("*")
                else:
                    return False
        else:
            parts.append("*")
        return True

    if not add(node):
        return None
    pattern = "".join(parts)
    return None if not pattern or pattern.startswith("*") else pattern


#: An argument that holds nothing a call could hand back.
_INERT_LITERALS = frozenset({"string", "number", "true", "false", "null", "regex"})


def _inert_value(node: Node) -> bool:
    """Whether an argument can be handed nothing: a literal, an object of
    them (``{ virtual: true }``), or an arrow function that takes no
    parameter (Jest's ``() => ({})`` factory). A function that takes one can
    be given a module, as Vitest's factory is given the original
    (``importOriginal``); so can a name, which may be such a function, and a
    ``function`` can read its ``arguments`` without naming a parameter."""
    if node.type in _INERT_LITERALS:
        return True
    if node.type == "object":
        return all(
            prop.type == "pair"
            and (key := prop.child_by_field_name("key")) is not None
            and key.type in ("property_identifier", "string", "number")
            and (value := prop.child_by_field_name("value")) is not None
            and _inert_value(value)
            for prop in node.named_children
            if prop.type != "comment"
        )
    if node.type == "arrow_function":
        parameters = node.child_by_field_name("parameters")
        return parameters is not None and not any(c.type != "comment" for c in parameters.named_children)
    return False


#: The calls that replace a module for a test with a factory's value.
_MOCKERS = frozenset({("jest", "mock"), ("jest", "doMock"), ("vi", "mock"), ("vi", "doMock")})
#: The calls that load a mocked module's original inside its mock.
_ACTUAL_LOADERS = frozenset({("jest", "requireActual"), ("vi", "importActual")})
#: A node a ``this``, ``arguments`` or parameters belong to.
_FUNCTION_NODES = frozenset(
    {
        "arrow_function", "function_expression", "function", "function_declaration", "generator_function",
        "generator_function_declaration", "method_definition", "class_static_block",
    }
)


def _statement_argument(node: Node) -> bool:
    """Whether ``node`` is an argument of a call made for its side effect
    alone (``jest.mock("./flags");``, ``vi.mock(import("./flags"));``),
    and nothing beside it could be handed what the call loads."""
    parent = node.parent
    call = parent.parent if parent is not None and parent.type == "arguments" else None
    if call is None or call.parent is None or call.parent.type != "expression_statement":
        return False
    return all(_inert_value(c) for c in parent.named_children if c.type != "comment" and c.id != node.id)


#: Where ``createRequire`` can be spelled: called, imported, destructured or
#: taken off its module.
_CREATE_REQUIRE_LEAVES = (
    "identifier",
    "property_identifier",
    "shorthand_property_identifier",
    "shorthand_property_identifier_pattern",
)


def _member_loader(node: Node | None) -> bool:
    """Whether ``node`` is ``module.require`` or a member of
    :data:`_MEMBER_LOADERS`, off any object."""
    if node is None or node.type != "member_expression":
        return False
    obj = node.child_by_field_name("object")
    prop = node.child_by_field_name("property")
    name = _text(prop) if prop is not None else ""
    if name == "require":
        return obj is not None and obj.type == "identifier" and _text(obj) == "module"
    return name in _MEMBER_LOADERS


def _split_load(loader: Node) -> list[Node] | None:
    """The arguments of a typed loader call the grammar read as comparisons.

    TypeScript's ``jest.requireActual<typeof import("react")>("react")`` parses,
    with no error, as ``(jest.requireActual < typeof import("react")) >
    ("react")`` unless something is taken off the call, and as an object
    property's value even then.
    Only that shape counts: ``loader`` (or the ``await`` of it) on the left of
    a ``<`` whose right side is exactly ``typeof import(...)``, on the left of
    a ``>`` whose right side starts with a parenthesized group, whatever is
    taken off the call after it. A comparison with ``typeof import(...)`` is
    no expression anyone writes, a promise's type being always ``"object"``.
    None for anything else."""
    left = loader
    if left.parent is not None and left.parent.type == "await_expression":
        left = left.parent
    less = left.parent
    more = less.parent if less is not None else None
    for node, operand, sign in ((less, left, "<"), (more, less, ">")):
        operator = node.child_by_field_name("operator") if node is not None and node.type == "binary_expression" else None
        if operator is None or _text(operator) != sign or node.child_by_field_name("left") != operand:
            return None
    kind = less.child_by_field_name("right")
    operator = kind.child_by_field_name("operator") if kind is not None and kind.type == "unary_expression" else None
    named = kind.child_by_field_name("argument") if operator is not None and _text(operator) == "typeof" else None
    function = named.child_by_field_name("function") if named is not None and named.type == "call_expression" else None
    if function is None or function.type != "import":
        return None
    group = more.child_by_field_name("right")
    while group is not None and group.type in ("member_expression", "subscript_expression", "call_expression"):
        group = group.child_by_field_name("function" if group.type == "call_expression" else "object")
    if group is None or group.type != "parenthesized_expression":
        return None
    inner = [c for c in group.named_children if c.type != "comment"]
    if len(inner) == 1 and inner[0].type == "sequence_expression":
        return [c for c in inner[0].named_children if c.type != "comment"]
    return inner


def _roots_above(module: str) -> list[Path]:
    """Every directory a root-relative glob (``import.meta.glob("/src/*.ts")``)
    can start in and still reach ``module`` by a path that follows no link:
    the bundler's root, which its config can set to any directory, above the
    checkout too (``root: ".."``), so each one from ``module``'s own up to
    ``/``."""
    return [Path(module).parent, *Path(module).parent.parents]


@dataclass(frozen=True)
class _Links:
    """What the checkout's symlinks let a glob reach (:func:`_links_to`)."""

    #: ``(directory, recursive)`` for each linked directory holding a module.
    roots: tuple[tuple[Path, bool], ...]
    #: Each module's file links, by the path a glob finds them at.
    aliases: dict[str, tuple[Path, ...]]
    #: Whether a link gives a module a name no script has (``flags.txt``).
    disguised: bool


def _links_to(modules: Iterable[str], repo_dir: str) -> _Links:
    """The links in ``repo_dir``'s checkout that lead to a module.

    A linked directory holding one (``public/shared -> ../src``) lets a
    root-relative glob reach anything under it once the root is
    ``public``; a glob of a directory that IS the link resolves through it
    already. A link to a module's file (``x/f.ts -> ../flags.ts``) is the
    module, found where the link is. A bundler loads it by its real path, so
    a link with a name no script has (``flags.txt``) means no pattern is ruled
    out by its extension. Every link counts, whatever its name, since the root
    can be any directory."""
    paths = {m: Path(m) for m in modules}
    roots: list[tuple[Path, bool]] = []
    aliases: dict[str, list[Path]] = {}
    disguised = False
    for link in source_index.symlinks(repo_dir):
        try:
            target = link.resolve()
            found_at = link.parent.resolve() / link.name
        except (OSError, RuntimeError):
            continue
        for module, path in paths.items():
            if target == path:
                aliases.setdefault(module, []).append(found_at)
                disguised = disguised or not link.name.lower().endswith(_SCRIPT_EXTENSIONS)
            elif target in path.parents:
                roots.append((target, True))
    return _Links(tuple(dict.fromkeys(roots)), {m: tuple(a) for m, a in aliases.items()}, disguised)


def _base_option(options: Node | None) -> str | None:
    """The ``base`` of an ``import.meta.glob`` options object, which moves the
    directory a ``./`` or ``../`` pattern starts in: ``""`` when there is
    none, None when it cannot be told (a computed value, a spread, a computed
    key, or options that are not an object literal)."""
    if options is None:
        return ""
    if options.type != "object":
        return None
    base = ""
    for prop in options.named_children:
        if prop.type == "comment":
            continue
        if prop.type == "shorthand_property_identifier":
            if _text(prop) == "base":
                return None
            continue
        if prop.type != "pair":
            return None
        key = prop.child_by_field_name("key")
        if key is None or key.type not in ("property_identifier", "string"):
            return None
        if (_text(key) if key.type == "property_identifier" else _literal(key)) == "base":
            value = _literal(prop.child_by_field_name("value"))
            if value is None:
                return None
            base = value
    return base


def _recursive_option(options: Node | None) -> bool:
    """The ``recursive`` of a ``{ recursive, regExp }`` options object: true
    unless it is plainly the literal ``false``. A spread, a computed key or an
    options value that is not an object literal can say anything."""
    if options is None:
        return True
    if options.type != "object":
        return True
    recursive = True
    for prop in options.named_children:
        if prop.type == "comment":
            continue
        if prop.type == "shorthand_property_identifier" and _text(prop) != "recursive":
            continue
        if prop.type != "pair":
            return True
        key = prop.child_by_field_name("key")
        if key is None or key.type not in ("property_identifier", "string"):
            return True
        if (_text(key) if key.type == "property_identifier" else _literal(key)) == "recursive":
            value = _unwrap(prop.child_by_field_name("value"))
            recursive = value is None or value.type != "false"
    return recursive


def _stem(path: str) -> str:
    """``path``'s file name without the extension a specifier may leave off."""
    name = Path(path).name
    ext = max((e for e in _PLAIN_EXTENSIONS if name.endswith(e)), key=len, default="")
    return name[: len(name) - len(ext)] if ext else Path(name).stem


def _alias_keys(config: Path, stop: Path) -> list[str]:
    """The ``paths`` patterns in force for ``config``, its own or inherited
    through ``extends``; none when it cannot resolve anything.

    Read by :func:`_options`, not ``strict``: every alias the resolver
    follows is here, and so is every alias :func:`_enum_escapes` may see
    in a config the resolver refuses.
    """
    try:
        return list(_options(config, stop, strict=False).paths)
    except _Unknown:
        return []


def enum_module_pattern(entries: tuple[xk.KeyDeclaration, ...], repo_dir: str) -> re.Pattern[str]:
    """What a file's text holds when one of its specifiers can name an enum's file.

    A file reaches another only through a specifier, and a specifier the
    resolver takes to a file ends in that file's stem (``./flags``,
    ``./flags.js``), or, for an index file, in its directory's name,
    ``index``, the name of a symlink to its directory, or a ``.`` or ``..``
    segment (``"."``, ``"./sub/.."``). A glob loader (``import.meta.glob``,
    ``import.meta.webpackContext``, ``require.context``) or a glob specifier
    (``"./*.ts"``) need not name the file at all, so every file that calls one
    or imports or requires a string with glob magic in it is a candidate too,
    and so is every file that imports or requires anything but a plain string
    or takes ``require`` as a value, or names ``createRequire`` (see
    :data:`_COMPUTED_LOADS`). A
    component file's directory counts as a family file's for finding the
    configs above it. Through a ``paths`` alias
    it starts with the alias's text before its ``*``; an alias of nothing
    but ``*`` can name any file, and makes every file a candidate. A symlink
    to the file is spelled by its own name. A workspace package's name
    reaches its entry (:func:`flag_cleanup.ts_workspace.resolve`), so the
    name of every package whose directory holds the file is a candidate too
    (:func:`flag_cleanup.ts_workspace.holding`): a deep import reaches any of
    its files. Over-matching only parses a file that names none of them.
    """
    modules = {d.module for d in entries}
    tokens = {_stem(m) for m in modules}
    literals: set[str] = set()
    indexes = False
    suffixes = _PLAIN_SUFFIXES & set(source_index.all_suffixes())
    suffixes |= source_index.COMPONENT_SUFFIXES
    stop = _stop_for(repo_dir)
    directories: set[Path] = set()
    for source in source_index.files(repo_dir, suffixes, with_ignored=True):
        if source.resolved in modules:
            tokens.add(_stem(str(source.path)))
        parent = Path(source.resolved).parent
        while parent not in directories:
            directories.add(parent)
            if parent == stop or parent.parent == parent:
                break
            parent = parent.parent
    from flag_cleanup import ts_workspace

    for module in modules:
        # A bare specifier naming a package that holds the module starts with
        # the package's name (`import ... from "@acme/flags"`, or a deep
        # `"@acme/flags/src/keys"`).
        literals |= ts_workspace.holding(module, repo_dir)
        if _stem(module) == "index":
            indexes = True
            tokens.add(Path(module).parent.name)
            for link in source_index.symlinks(repo_dir):
                try:
                    if str(link.resolve()) == str(Path(module).parent):
                        tokens.add(link.name)
                except (OSError, RuntimeError):
                    continue
    for directory in directories:
        for name in _CONFIG_NAMES:
            config = directory / name
            if not config.is_file():
                continue
            for key in _alias_keys(config, stop):
                prefix = key.split("*", 1)[0]
                if not prefix:
                    return re.compile("")
                literals.add(prefix)
    parts = [xk.mention_pattern(tokens).pattern, _GLOB_LOADERS, _GLOB_STRINGS, _COMPUTED_LOADS]
    parts += [re.escape(text) for text in sorted(literals)]
    if indexes:
        parts.append(_DOTS)
    return re.compile("|".join(parts))


def _leading_text(node: Node) -> str:
    """A string's text, or a template's up to its first substitution, as
    written (escapes kept: the result is only matched against package names)."""
    parts = []
    for child in node.named_children:
        if child.type in ("string_fragment", "escape_sequence"):
            parts.append(_text(child))
        elif child.type == "template_substitution":
            break
    return "".join(parts)


def enum_escapes(
    path: str,
    source: str,
    entries: tuple[xk.KeyDeclaration, ...],
    repo_dir: str,
    relays: list[tuple[str, str, tuple[xk.KeyDeclaration, ...], str, int]] | None = None,
) -> list[xk.Refusal]:
    """Every use of an enum's file, or of the enum, in ``path`` that hands the enum on.

    In the file declaring the enum (or the ``as const`` object, which is
    judged as one throughout), the enum's name may only be the object of
    a member access ``Flags.<member>`` or a type; ``export default Flags``,
    ``export { Flags as X }`` and any other use escapes. Anywhere else, each
    import or ``require`` of that file is one of:

    * ``import { Flags }`` or ``import { Flags as F }``, and ``F`` is only ever
      the object of ``F.<member>`` or a type;
    * ``import * as ns``, and ``ns`` is only ever ``ns.<export>``; when that
      export is the enum, ``ns.Flags.<member>``;
    * a ``const`` with one declarator, not exported, of
      ``{ Flags } = require(...)``, ``{ Flags: F } = require(...)``,
      ``F = require(...).Flags`` (``F`` as above) or ``m = require(...)``
      (``m`` as ``ns`` above), through the file's global ``require``;
    * type-only, a side effect alone (``import "./flags"``,
      ``require("./flags");``), or of other names than the enum's.

    ``F.<member>`` is a member access that is not written (assigned, updated,
    deleted) and not called: ``F.valueOf()`` hands the object back. Every
    other use escapes: a re-export in any form, a dynamic ``import()`` (but
    Vitest's typed ``vi.mock(import("./flags"));``, which is a path),
    ``import m = require(...)``, a ``let`` or ``var``, any computed member, the
    enum or its module passed, stored, spread or assigned. So does a
    specifier given as a template literal. The check is file-wide, not
    scope-aware: a name bound again somewhere in the file is still judged as
    the import, which can only find an escape that is not one.

    A specifier that does not resolve is not one of these, whatever file it
    names: a mention of the enum through it is judged as a constant's would be
    (see :func:`references`). One that is a glob (``"./*.ts"``) is judged as
    a glob loader's pattern, and so is one computed at run time
    (``import(`./pages/${p}`)``, ``require("./pages/" + p)``), read as the
    glob a bundler makes of it (``./pages/*``). Like a bundler, it takes a
    computed part not to climb out of the directory the literal text in
    front of it names. One with no literal text in front (``require(path)``)
    or with an escape in a string can load any file, and so can ``require``
    taken as anything but a call (``const r = require``,
    ``(0, require)(...)``, ``const c = require.context``). A member loader
    (``module.require``, ``jest.requireActual``, ``vi.importActual``; see
    :data:`_MEMBER_LOADERS`) is judged as ``require`` is, and any mention of
    ``createRequire`` can load any file: what it returns is a loader under
    whatever name it is given.

    A declaration file (``.d.ts``) never runs, so nothing in it hands the
    enum to code: it is not scanned.
    """
    return _enum_escapes(path, source, entries, repo_dir, _language(path), relays=relays)


def _takes_module_as_this(member: Node, name: str, module: str, repo_dir: str) -> bool:
    """Whether ``member`` (``ns.name``, ``ns["name"]``) may hand the module
    object to a function as ``this``, as a call and a decorator do, and the
    function uses it or, called or decorating here, cannot be read.

    One seen to use ``this`` counts wherever ``member`` stands: the grammar
    reads some calls as something else (``"a" + ns.f!("x")``, a call with
    type arguments as two comparisons)."""
    uses = _export_uses_this(module, name, _stop_for(repo_dir), frozenset())
    if uses is not None:
        return uses
    outer = _outer(member)
    holder = outer.parent
    if holder is None:
        return True
    if holder.type == "binary_expression":
        return _text(holder.child_by_field_name("operator")) == "<"
    return holder.type == "decorator" or (
        holder.type == "call_expression" and holder.child_by_field_name("function") == outer
    )


def _any_uses(answers: Iterable[bool | None]) -> bool | None:
    """True when one is, else None (unknown) when one is."""
    every = list(answers)
    return True if True in every else None if None in every else False


def _export_uses_this(module: str, name: str, stop: Path, seen: frozenset[tuple[str, str]]) -> bool | None:
    """Whether the function ``module`` exports as ``name`` uses ``this``
    (:func:`_function_uses_this`); None when it cannot be found by following
    export clauses, imports and ``export *``. False when no module
    on the way exports the name: the call throws."""
    if (module, name) in seen:
        return False
    if len(seen) >= ts_barrels.MAX_HOPS:
        return None
    seen |= {(module, name)}
    parsed = ts_barrels.read(module)
    if parsed is None:
        return None  # CommonJS, unreadable or unparsable
    root = parsed[0]

    def follow(source: Node | None, original: str) -> bool | None:
        spec = _literal(source)
        target = _resolve(module, spec, stop, workspace=True) if spec is not None else None
        if target is not None:
            return _export_uses_this(str(Path(target).resolve()), original, stop, seen)
        from flag_cleanup import ts_unresolved_modules

        # A package's function is not asked: README's limit.
        reach = True if spec is None else ts_unresolved_modules.place(module, spec, str(stop))
        return None if reach is True or reach and not ts_unresolved_modules._BARE.fullmatch(spec) else False

    stars: list[Node] = []
    for statement in root.named_children:
        if statement.type != "export_statement":
            continue
        source = statement.child_by_field_name("source")
        clause = next((c for c in statement.named_children if c.type == "export_clause"), None)
        declaration = statement.child_by_field_name("declaration")
        if any(c.type == "=" for c in statement.children):
            return None  # `export = x`
        if clause is not None:
            for specifier in clause.named_children:
                if specifier.type != "export_specifier":
                    continue
                original = specifier.child_by_field_name("name")
                exported = specifier.child_by_field_name("alias") or original
                if original is None or _text(exported).strip("'\"") != name:
                    continue
                if source is not None:
                    return follow(source, _text(original))
                return _local_uses_this(root, _text(original), follow)
        elif source is not None:
            space = next((c for c in statement.named_children if c.type == "namespace_export"), None)
            if space is None:
                stars.append(source)
            elif _text(space.named_children[0]).strip("'\"") == name:
                return False  # a module object: calling it throws
        elif any(c.type == "default" for c in statement.children):
            if name == "default":
                value = declaration or statement.child_by_field_name("value")
                if value is not None and value.type == "identifier":
                    return _local_uses_this(root, _text(value), follow)
                return _function_uses_this(value)
        elif name in _text(statement):
            try:
                bound = ts_barrels._bound_names(declaration) if declaration is not None else None
            except ts_barrels._Unknown:
                bound = None
            if bound is None:
                return False  # a pattern: a value something else made
            if name in bound:
                return _local_uses_this(root, name, follow)
    if name == "default":
        return False  # `export *` hands no default on
    return _any_uses(follow(source, name) for source in stars)


def _local_uses_this(
    root: Node, name: str, follow: Callable[[Node | None, str], bool | None], seen: frozenset[str] = frozenset()
) -> bool | None:
    """:func:`_export_uses_this` for the module's own top-level ``name``: a
    function declaration, a variable holding a function or another name of
    the file, also by a later plain write, or an import (``follow``ed).
    False for what something else made (``memoize(...)``, a pattern)."""
    if name in seen:
        return False

    def held(value: Node | None) -> bool | None:
        while value is not None and value.type in ("parenthesized_expression", "as_expression", "satisfies_expression", "non_null_expression"):
            value = value.named_children[0] if value.named_children else None
        if value is not None and value.type == "identifier":
            return _local_uses_this(root, _text(value), follow, seen | {name})
        return _function_uses_this(value)

    found: list[bool | None] = []
    for statement in root.named_children:
        if statement.type == "import_statement":
            for local, original in _imported_names(statement):
                if local == name:
                    found.append(False if original is None else follow(statement.child_by_field_name("source"), original))
            continue
        declaration = statement.child_by_field_name("declaration") if statement.type == "export_statement" else statement
        if declaration is None:
            continue
        if declaration.type in ("lexical_declaration", "variable_declaration"):
            for declarator in declaration.named_children:
                bound = declarator.child_by_field_name("name") if declarator.type == "variable_declarator" else None
                if bound is not None and _text(bound) == name:
                    found.append(held(declarator.child_by_field_name("value")))
        elif declaration.type in ("function_declaration", "generator_function_declaration"):
            if _text(declaration.child_by_field_name("name")) == name:
                found.append(_function_uses_this(declaration))
    for node in _walk(root):
        if node.type == "assignment_expression":
            left = _unwrap(node.child_by_field_name("left"))
            if left is not None and left.type == "identifier" and _text(left) == name:
                found.append(held(node.child_by_field_name("right")))
    return _any_uses(found)


def _imported_names(statement: Node) -> list[tuple[str, str | None]]:
    """``(local name, the export it holds)`` of an import statement, None for
    a namespace."""
    clause = next((c for c in statement.named_children if c.type == "import_clause"), None)
    names: list[tuple[str, str | None]] = []
    for part in clause.named_children if clause is not None else ():
        if part.type == "identifier":
            names.append((_text(part), "default"))
        elif part.type == "namespace_import":
            names += [(_text(c), None) for c in part.named_children]
        elif part.type == "named_imports":
            for specifier in part.named_children:
                if specifier.type == "import_specifier":
                    original = specifier.child_by_field_name("name")
                    names.append((_text(specifier.child_by_field_name("alias") or original), _text(original).strip("'\"")))
    return names


#: Functions with a ``this`` of their own.
_OWN_THIS = frozenset({
    "function_declaration", "function_expression", "function", "generator_function",
    "generator_function_declaration", "method_definition",
})


def _function_uses_this(function: Node | None) -> bool:
    """Whether ``function`` may read the ``this`` it is called with: its
    parameters or body say ``this`` or run code from a string, nested
    functions and class bodies aside. An arrow function has none (a module's
    is ``undefined``), and what is not written as a function is not asked."""
    while function is not None and function.type in ("parenthesized_expression", "as_expression", "satisfies_expression"):
        function = function.named_children[0] if function.named_children else None
    if function is None:
        return False
    if function.type == "arrow_function" or function.type in ("class", "class_declaration"):
        return False  # calling a class throws
    if function.type not in _OWN_THIS or function.child_by_field_name("body") is None:
        return False
    stack = [c for c in (function.child_by_field_name("parameters"), function.child_by_field_name("body")) if c is not None]
    while stack:
        node = stack.pop()
        if node.type == "this" or (node.type == "identifier" and _text(node) == "eval"):
            return True
        if node.type in _OWN_THIS:
            continue
        if node.type == "class_body":
            stack += [c for member in node.named_children for c in member.named_children if c.type == "computed_property_name"]
            continue
        stack += node.children
    return False


def _enum_escapes(
    path: str,
    source: str,
    entries: tuple[xk.KeyDeclaration, ...],
    repo_dir: str,
    language: str,
    bound: dict[str, list[xk.KeyDeclaration]] | None = None,
    judged: list[tuple[int, int]] | None = None,
    holders: bool = False,
    relays: list[tuple[str, str, tuple[xk.KeyDeclaration, ...], str, int]] | None = None,
) -> list[xk.Refusal]:
    """:func:`enum_escapes`, parsing ``source`` as ``language``. Given
    ``bound``, the code is a component's, which is never rewritten: a read of
    an entry there escapes too, and each name bound to the enum or its file
    is put in ``bound`` with the entries it can reach. Given ``judged``, the
    byte span of each import or ``require`` of the enum's file and of each
    use followed from one is put in it. With ``holders``, which only a whole
    module's judgment asks for (:func:`constant_module_escapes`), a
    ``require`` stored in a slot written once and read only as
    ``<slot>.<name>`` is followed too (``held`` below)."""
    if path.endswith((".d.ts", ".d.mts", ".d.cts")):
        return []
    by_module: dict[str, dict[str, list[xk.KeyDeclaration]]] = {}
    for decl in entries:
        if decl.owner is not None:
            by_module.setdefault(decl.module, {}).setdefault(decl.owner, []).append(decl)
    if not by_module:
        return []
    stop = _stop_for(repo_dir)
    resolved: dict[str, str | None] = {}
    aliases: list[_Options | None] = []

    def module_named(spec: str | None) -> str | None:
        if not spec or "\n" in spec:
            return None
        if spec not in resolved:
            if spec in (".", "..") or spec.startswith(("./", "../")):
                resolved[spec] = _resolve(path, spec, stop)
            else:
                # Every string is asked, so the nearest config is read once:
                # without a `paths` pattern that fits, nothing else resolves.
                # Read leniently: a use is only ever over-attributed here, and
                # an alias the fold refuses to follow still reaches the file.
                if not aliases:
                    try:
                        aliases.append(_config(Path(path).parent, stop, strict=False))
                    except _Unknown:
                        aliases.append(None)
                fits = aliases[0] is not None and aliases[0].targets(spec) is not None
                # Under an explicit `baseUrl` too, whatever runtime may read
                # a package first: the import is judged as the module's.
                resolved[spec] = (
                    _resolve(path, spec, stop, strict=False, base_url=lambda _r, _s: True)
                    if fits or (aliases[0] is not None and aliases[0].base_url is not None)
                    else None
                )
                if resolved[spec] is None and not fits:
                    # A workspace package's proven entry, whoever imports it.
                    # One whose entry is not proven is swept below
                    # (`workspace_reached`): it may load any of its files.
                    package = workspace.get(spec) if spec in workspace else _workspace_reach(spec)
                    workspace[spec] = package
                    resolved[spec] = package.entry if package is not None else None
        module = resolved[spec]
        return module if module in by_module else None

    workspace: dict[str, object] = {}
    from flag_cleanup.ts_workspace import compile_only as ts_workspace_compile_only

    def _workspace_reach(text: str):
        from flag_cleanup import ts_workspace

        return ts_workspace.reach(text, repo_dir)

    def workspace_reached(text: str | None) -> list[str]:
        """The modules a string naming a package of the checkout may load when
        its entry is not proven: every one under the package's directory."""
        if not text:
            return []
        if text not in workspace:
            workspace[text] = _workspace_reach(text)
        package = workspace[text]
        if package is None or package.entry is not None:
            return []
        return [m for m in sorted(by_module) if package.reaches(m)]

    def glob_named(spec: str | None) -> bool:
        """Whether ``spec`` is a glob rather than a path to a file."""
        return (
            spec is not None
            and _GLOB_SPECIFIER.search(spec) is not None
            and module_named(spec) is None
            and resolved.get(spec) is None
        )

    def every(module: str) -> list[xk.KeyDeclaration]:
        return [d for decls in by_module[module].values() for d in decls]

    escapes: dict[tuple[int, str], xk.Refusal] = {}

    constants: dict[str, bool] = {}

    def assumed(decl: xk.KeyDeclaration) -> bool:
        """Whether ``decl`` is taken to keep its value (:mod:`ts_enum_constant`)."""
        if decl.entry not in constants:
            from flag_cleanup import ts_enum_constant

            constants[decl.entry] = decl.owner != _NO_ENUM and ts_enum_constant.constant(decl)
        return constants[decl.entry]

    def listed(node: Node) -> bool:
        from flag_cleanup import ts_enum_constant

        return ts_enum_constant.listed(node, root)

    def escape(node: Node, decls: list[xk.KeyDeclaration], harmless: bool = False, unread: bool = False) -> None:
        """Report ``node`` for each of ``decls``: as a use that only reads the
        owner (``harmless``), as one that says nothing of a write
        (``unread``, of an enum only), else as one that may write it."""
        for decl in decls:
            found = xk.refusal(path, node, xk.UNSUPPORTED_FORM, source, decl.entry)
            found = replace(found, harmless=harmless, unread=not harmless and unread and assumed(decl))
            key = (node.start_point[0], decl.entry)
            if key not in escapes or found.weight > escapes[key].weight:
                # One line may both read the owner and write it.
                escapes[key] = found

    root = ts_syntax._parse(source, language)
    if root.has_error:
        # The part the parser could not read may use the file any way at all:
        # every string that names it is an escape, and so is every load that
        # need not name it.
        lines = source.splitlines()

        def unread(offset: int, modules) -> None:
            line = source.count("\n", 0, offset)
            for module in modules:
                for decl in every(module):
                    escapes.setdefault(
                        (line, decl.entry),
                        xk.Refusal(path, line + 1, xk.UNSUPPORTED_FORM, lines[line].strip(), decl.entry),
                    )

        for match in _QUOTED.finditer(source):
            module = module_named(match.group(2))
            if module is not None:
                unread(match.start(), [module])
            unread(match.start(), workspace_reached(match.group(2)))
        load = re.search("|".join((_GLOB_LOADERS, _GLOB_STRINGS, _COMPUTED_LOADS)), source)
        if load is not None:
            unread(load.start(), sorted(by_module))
        return [escapes[k] for k in sorted(escapes)]

    def foreign(node: Node) -> bool:
        """A name that is not a use of this file's binding of it."""
        if _within(node, ("import_statement",)) is not None:
            return True  # an import binds names; it never uses one
        export = _within(node, ("export_statement",))
        if export is not None and export.child_by_field_name("source") is not None:
            return True  # `export { X } from "..."` names the other module's X
        parent = node.parent
        return parent is not None and parent.type == "export_specifier" and parent.child_by_field_name("alias") == node

    def uses(local: str, binder: Node | None):
        for node in _walk(root):
            if node.type in _USE_LEAVES and _text(node) == local and (binder is None or node.id != binder.id):
                if not foreign(node):
                    yield node

    here = str(Path(path).resolve())

    def relay(node: Node, decls: list[xk.KeyDeclaration]) -> bool:
        """Whether ``node``, a use of the enum, exports it again
        (``export { Flags }``, ``export { Flags as F }``, ``export default
        Flags``), and the caller follows what this file exports: then the
        importers of this file are judged the same way under the exported
        name, and the export itself is reported but rewrites nothing."""
        if relays is None or bound is not None:
            return False
        parent = node.parent
        if parent is not None and parent.type == "export_specifier" and parent.child_by_field_name("name") == node:
            if _type_only(parent):
                return False
            alias = parent.child_by_field_name("alias")
            exported = _text(alias) if alias is not None and alias.type == "identifier" else (
                _string_value(alias) if alias is not None else _text(node)
            )
        elif parent is not None and parent.type == "export_statement" and parent.child_by_field_name("value") == node:
            exported = "default"
        else:
            return False
        if not exported:
            return False
        relays.append((here, exported, tuple(decls), path, node.start_point[0] + 1))
        accounted([node], decls)
        escape(node, decls, True)
        return True

    def relay_from(statement: Node, module: str) -> bool:
        """``export { Flags [as F] } from "./flags"`` or ``export * from
        "./flags"``, followed as :func:`relay` follows a local export. A
        namespace re-export (``export * as ns from``) hands the module on
        whole, and is not followed."""
        if relays is None or bound is not None:
            return False
        if any(c.type == "namespace_export" for c in statement.named_children):
            return False
        clause = next((c for c in statement.named_children if c.type == "export_clause"), None)
        owners = by_module[module]
        relayed: list[xk.KeyDeclaration] = []
        if clause is None:
            for owner, decls in owners.items():
                if owner != "default":  # `export *` never re-exports a default
                    relays.append((here, owner, tuple(decls), path, statement.start_point[0] + 1))
                    relayed += decls
            accounted([statement, *statement.named_children], relayed)
        else:
            for specifier in clause.named_children:
                if specifier.type != "export_specifier" or _type_only(specifier):
                    continue
                name = specifier.child_by_field_name("name")
                alias = specifier.child_by_field_name("alias")
                imported = _string_value(name) if name is not None and name.type == "string" else (
                    _text(name) if name is not None else None
                )
                if imported not in owners:
                    continue
                exported = (_string_value(alias) if alias.type == "string" else _text(alias)) if alias is not None else imported
                if not exported:
                    return False
                relays.append((here, exported, tuple(owners[imported]), path, statement.start_point[0] + 1))
                relayed += owners[imported]
                accounted([n for n in (specifier, name, alias) if n is not None], owners[imported])
        if relayed:
            escape(statement, relayed, True)
        return True

    def read(member: Node, decls: list[xk.KeyDeclaration]) -> bool:
        """Whether ``member`` reads one of ``decls`` in a component."""
        prop = member.child_by_field_name("property")
        return bound is not None and prop is not None and _text(prop) in {d.name for d in decls}

    def judge(node: Node | None) -> None:
        if judged is not None and node is not None:
            judged.append((node.start_byte, node.end_byte))

    def follow_enum(local: str, binder: Node | None, decls: list[xk.KeyDeclaration]) -> None:
        """``local`` is the enum: only ``local.<member>`` and types may use it."""
        if bound is not None:
            bound.setdefault(local, []).extend(decls)
        if judged is not None:
            for node in _walk(root):
                if node.type == "type_identifier" and _text(node) == local:
                    judge(node)  # `let k: Flags`: a type, never the value
        seen: list[Node] = [binder] if binder is not None else []
        for node in uses(local, binder):
            seen.append(node)
            judge_enum_use(node, decls)
        accounted(seen, decls)

    def judge_enum_use(node: Node, decls: list[xk.KeyDeclaration]) -> None:
        """One use of a name bound to the enum, :func:`follow_enum`'s."""
        judge(node)
        member = _taken_member(node)
        if _in_type(node) or (member is not None and _hands_on_member(member) and not read(member, decls)):
            return
        if member is None and relay(node, decls):
            return
        # A component's read of an entry keeps it (that file is never
        # rewritten), and only reads it.
        escape(
            node,
            decls,
            (member is not None and _hands_on_member(member)) or (member is None and owner_read(node, decls)),
            member is None and listed(node),
        )

    def owner_read(node: Node, decls: list[xk.KeyDeclaration]) -> bool:
        """Whether the whole use at ``node`` of the owner of ``decls`` only
        reads it: :func:`_read_only_use`, or the value of a declaration's
        object pattern that takes only names of it (:func:`_destructured`):
        each gets an entry's value, a string, and nothing the owner. A spread
        into an object literal (:func:`_copied`) does the same, of an enum."""
        return _read_only_use(node) or (
            _destructured(node) and not any(_owner_runs_code(d.path) for d in decls)
        ) or (_copied(node) and all(_plain_enum(d) for d in decls))

    def follow_module(local: str, binder: Node | None, module: str) -> None:
        """``local`` is the module object: only ``local.<export>`` may use it."""
        owners = by_module[module]
        if bound is not None:
            bound.setdefault(local, []).extend(every(module))
        for node in uses(local, binder):
            if _in_type(node):
                continue
            member = _member_of(node)
            outer = _outer(node)
            above = outer.parent
            if (
                member is None
                and above is not None
                and above.type == "subscript_expression"
                and above.child_by_field_name("object") == outer
            ):
                # `m["Flags"]` takes that owner, `m[k]` any: judged as the
                # owner it may be, never as a read of the module.
                key = _literal(above.child_by_field_name("index"))
                if key is not None and key not in owners:
                    if key in _OBJECT_MEMBERS or _takes_module_as_this(above, key, module, repo_dir):
                        escape(above, every(module))
                    continue  # another export
                taken_decls = owners[key] if key is not None else every(module)
                judge(above)
                taken = _taken_member(above)
                escape(
                    above,
                    taken_decls,
                    (taken is not None and _hands_on_member(taken))
                    or (taken is None and owner_read(above, taken_decls)),
                    key is not None and taken is None and listed(above),
                )
                continue
            if member is None:
                # `m[k]` is judged above, as the owner it may be.
                escape(
                    node,
                    every(module),
                    not (above is not None and above.type == "subscript_expression") and _read_only_use(node),
                )
                continue
            owner = _text(member.child_by_field_name("property"))
            if owner not in owners and owner in _OBJECT_MEMBERS:
                escape(member, every(module))  # `m.valueOf()` hands the module itself on
                continue
            if owner not in owners:
                # Another export: never the enum, which only escapes in its
                # file, unless a call hands its function the module as `this`.
                if _takes_module_as_this(member, owner, module, repo_dir):
                    escape(member, every(module))
                continue
            judge(member)
            taken = _taken_member(member)
            if taken is None or not _hands_on_member(taken) or read(taken, owners[owner]):
                escape(
                    member,
                    owners[owner],
                    (taken is not None and _hands_on_member(taken))
                    or (taken is None and owner_read(member, owners[owner])),
                    taken is None and listed(member),
                )

    def vitest_vi(name: Node) -> bool:
        """``import { vi } from "vitest"``, and no other import of the name."""
        specifier = name.parent
        statement = _within(name, ("import_statement",))
        return (
            specifier is not None
            and specifier.type == "import_specifier"
            and specifier.child_by_field_name("name") == name
            and specifier.child_by_field_name("alias") is None
            and statement is not None
            and _literal(statement.child_by_field_name("source")) == "vitest"
        )

    # `vi` is Vitest's only when the file binds it to nothing else: the global
    # its config provides, or `import { vi } from "vitest"`. Assumed: nothing
    # outside Vitest sets a global `vi`.
    vi_foreign = any(
        _text(n) == "vi" and _within(n, ("import_statement",)) is None for n in ts_syntax.binding_nodes(root)
    ) or any(
        _text(n) == "vi" and not vitest_vi(n)
        for n in _walk(root)
        if n.type == "identifier" and _within(n, ("import_statement",)) is not None
    )

    def jest_global(name: Node) -> bool:
        """``import { jest } from "@jest/globals"``, and no other import of the name."""
        specifier = name.parent
        statement = _within(name, ("import_statement",))
        return (
            specifier is not None
            and specifier.type == "import_specifier"
            and specifier.child_by_field_name("name") == name
            and specifier.child_by_field_name("alias") is None
            and statement is not None
            and _literal(statement.child_by_field_name("source")) == "@jest/globals"
        )

    # `jest` is Jest's when the file binds it to nothing else, as `vi` is Vitest's.
    jest_foreign = any(
        _text(n) == "jest" and _within(n, ("import_statement",)) is None for n in ts_syntax.binding_nodes(root)
    ) or any(
        _text(n) == "jest" and not jest_global(n)
        for n in _walk(root)
        if n.type == "identifier" and _within(n, ("import_statement",)) is not None
    )

    def runner_call(call: Node | None, names: frozenset[tuple[str, str]]) -> bool:
        """Whether ``call`` is ``jest.<m>(...)`` or ``vi.<m>(...)`` for one of
        ``names``, the runner's own object, not a binding of the file."""
        if call is None or call.type != "call_expression":
            return False
        function = call.child_by_field_name("function")
        if function is not None and function.type == "await_expression":
            # `await vi.importActual<T>(...)` parses as a call of `await vi.importActual`.
            function = next((c for c in function.named_children if c.type != "comment"), None)
        if function is None or function.type != "member_expression":
            return False
        obj = function.child_by_field_name("object")
        prop = function.child_by_field_name("property")
        if obj is None or obj.type != "identifier" or prop is None:
            return False
        who = _text(obj)
        if (who == "vi" and vi_foreign) or (who == "jest" and jest_foreign):
            return False
        return (who, _text(prop)) in names

    def accounted(nodes: list[Node], decls) -> None:
        """Record each of ``nodes``, uses this scan judged, as taken here:
        what the constant's reading refuses at exactly one of them (a take it
        cannot tie to the file, ``actual.Features`` off a mock's original) is
        not a use left unjudged. Each node counts with its casts and
        parentheses and the member it is the object of, and that member's
        name: the reading refuses at the name, the member or the access."""
        if relays is None or bound is not None or not decls:
            return
        spans: set[tuple[int, int]] = set()
        for node in nodes:
            around = [node, _outer(node)]
            member = _taken_member(node)
            if member is not None:
                around += [member, _outer(member)]
                prop = member.child_by_field_name("property")
                if prop is not None:
                    around.append(prop)
            for n in around:
                spans.add((n.start_byte, n.end_byte))
        for span in sorted(spans):
            relays.append((here, "", tuple(decls), path, span))

    def account(takes: list[tuple[int, Node]], module: str) -> None:
        """:func:`accounted` for the owners ``takes`` off a mock's original."""
        for _line, node in takes:
            accounted([node, node.parent] if node.parent is not None else [node], by_module[module].get(_text(node), []))

    def mocked_by(factory: Node) -> str | None:
        """The module a mock replaces with ``factory``: an arrow function, the
        second and last argument of ``jest.mock``/``jest.doMock``/``vi.mock``/
        ``vi.doMock`` made as a statement of its own."""
        if factory.type != "arrow_function":
            return None
        args = factory.parent
        call = args.parent if args is not None and args.type == "arguments" else None
        if call is None or call.parent is None or call.parent.type != "expression_statement":
            return None
        items = [c for c in args.named_children if c.type != "comment"]
        if len(items) != 2 or items[1].id != factory.id or not runner_call(call, _MOCKERS):
            return None
        spec = _literal(items[0])
        return module_named(spec) if spec is not None else None

    def nearest_function(node: Node) -> Node | None:
        cur = node.parent
        while cur is not None and cur.type not in _FUNCTION_NODES:
            cur = cur.parent
        return cur

    def spread_only(value: Node, factory: Node, module: str, takes: list[tuple[int, Node]]) -> bool:
        """Whether ``value``, the original module inside a mock's
        ``factory``, is only copied from: a spread source in an object
        literal (``...actual``), a member of it read and spread
        (``...actual.Flags``), or one ``const`` holding it whose every use is
        one of those. Nothing then can write the original or its members,
        nor hand them to code. Each owner taken off it (``actual.Flags``) is
        added to ``takes`` as ``(line, owner)``."""

        def spread(node: Node) -> bool:
            parent = _outer(node).parent
            return (
                parent is not None
                and parent.type == "spread_element"
                and parent.parent is not None
                and parent.parent.type == "object"
            )

        def copied(node: Node) -> bool:
            cur = node
            while not spread(cur):
                member = _taken_member(cur)
                if member is None or not _hands_on_member(member):
                    return False
                if cur.id == node.id:
                    prop = member.child_by_field_name("property")
                    if prop is not None and _text(prop) in by_module[module]:
                        takes.append((prop.start_point[0] + 1, prop))
                cur = member
            return True

        outer = _outer(value)
        if spread(outer):
            return True
        holder = outer.parent
        if holder is None or holder.type != "variable_declarator" or holder.child_by_field_name("value") != outer:
            return False
        name = holder.child_by_field_name("name")
        declaration = holder.parent
        body = factory.child_by_field_name("body")
        if (
            name is None
            or name.type != "identifier"
            or declaration is None
            or declaration.type != "lexical_declaration"
            or not _text(declaration).startswith("const")
            or sum(c.type == "variable_declarator" for c in declaration.named_children) != 1
            or body is None
            or declaration.parent is None
            or declaration.parent.id != body.id
        ):
            return False
        local = _text(name)
        refs = [n for n in _walk(factory) if n.type in _USE_LEAVES and _text(n) == local and n.id != name.id]
        return all(ref.type == "identifier" and (_in_type(ref) or copied(ref)) for ref in refs)

    def module_value(call: Node) -> Node:
        """The value a loader ``call`` gives, through an ``await``."""
        outer = _outer(call)
        parent = outer.parent
        return parent if parent is not None and parent.type == "await_expression" else call

    def actual_copied(node: Node, module: str, takes: list[tuple[int, Node]]) -> bool:
        """Whether ``node``, a string naming ``module``, is the argument of
        ``jest.requireActual``/``vi.importActual`` made directly in the
        factory of a mock of that same module, and the original it gives is
        only copied from (:func:`spread_only`). The factory's effects belong
        to the mock, which is listed."""
        args = node.parent
        call = args.parent if args is not None and args.type == "arguments" else None
        if call is None or not runner_call(call, _ACTUAL_LOADERS):
            return False
        items = [c for c in args.named_children if c.type != "comment"]
        if items != [node]:
            return False
        factory = nearest_function(call)
        return (
            factory is not None
            and mocked_by(factory) == module
            and spread_only(module_value(call), factory, module, takes)
        )

    def original_copied(node: Node, module: str, takes: list[tuple[int, Node]]) -> bool:
        """Whether ``node`` is the string of a mock statement of ``module``
        whose factory takes one parameter, Vitest's ``importOriginal``, only
        called with no argument, each result only copied from
        (:func:`spread_only`)."""
        args = node.parent
        if args is None or args.type != "arguments":
            return False
        items = [c for c in args.named_children if c.type != "comment"]
        if len(items) != 2 or items[0].id != node.id:
            return False
        factory = items[1]
        if mocked_by(factory) != module:
            return False
        single = factory.child_by_field_name("parameter")
        if single is None:
            parameters = factory.child_by_field_name("parameters")
            listed = [c for c in parameters.named_children if c.type != "comment"] if parameters is not None else []
            if len(listed) != 1 or listed[0].type != "required_parameter":
                return False
            pattern = [c for c in listed[0].named_children if c.type != "type_annotation"]
            if len(pattern) != 1 or pattern[0].type != "identifier":
                return False
            single = pattern[0]
        if single.type != "identifier":
            return False
        local = _text(single)
        body = factory.child_by_field_name("body")
        refs = [n for n in _walk(body) if n.type in _USE_LEAVES and _text(n) == local] if body is not None else []
        for ref in refs:
            callee: Node = ref
            if ref.parent is not None and ref.parent.type == "await_expression":
                # `await importOriginal<T>()` parses as a call of `await importOriginal`.
                callee = ref.parent
            call = callee.parent
            if ref.type != "identifier" or call is None or call.type != "call_expression":
                return False
            if call.child_by_field_name("function") != callee:
                return False
            arguments = call.child_by_field_name("arguments")
            if arguments is None or any(c.type != "comment" for c in arguments.named_children):
                return False
            if nearest_function(call) != factory or not spread_only(module_value(call), factory, module, takes):
                return False
        return True

    def vitest_mock(load: Node) -> bool:
        """Whether ``load``, an ``import(...)``, is what Vitest's typed mock
        takes (``vi.mock(import("./flags"));``). Vitest rewrites it to the
        path before anything runs; handed to any other call, it is the module."""
        call = load.parent.parent if load.parent is not None else None
        function = call.child_by_field_name("function") if call is not None and call.type == "call_expression" else None
        if function is None or function.type != "member_expression" or vi_foreign:
            return False
        obj = function.child_by_field_name("object")
        prop = function.child_by_field_name("property")
        return (
            obj is not None
            and obj.type == "identifier"
            and _text(obj) == "vi"
            and prop is not None
            and _text(prop) in ("mock", "doMock")
            and _statement_argument(load)
        )

    require_bound = any(_text(n) == "require" for n in ts_syntax.binding_nodes(root)) or any(
        _text(n) == "require"
        for n in _walk(root)
        if n.type == "identifier" and _within(n, ("import_statement",)) is not None
    )

    def binders_of(name: str) -> list[Node]:
        """Every node binding ``name`` in the file, imports included."""
        found = {n.id: n for n in ts_syntax.binding_nodes(root) if _text(n) == name}
        for n in _walk(root):
            if n.type == "identifier" and _text(n) == name and _within(n, ("import_statement",)) is not None:
                found.setdefault(n.id, n)
        return list(found.values())

    def called(member: Node) -> bool:
        """Whether ``member`` is called, which hands its object on as ``this``."""
        outer = member
        while outer.parent is not None and outer.parent.type in _TRANSPARENT:
            outer = outer.parent
        holder = outer.parent
        return holder is not None and holder.type == "call_expression" and holder.child_by_field_name("function") == outer

    def top_level(declarator: Node) -> bool:
        """Whether ``declarator``'s declaration is a statement of the module
        itself. Bound there and nowhere else in the file, a name means that
        binding wherever it is spelled (no inner binding can shadow it), so
        the write and every use are resolved to it by scope, not by name."""
        lexical = declarator.parent
        return lexical is not None and lexical.parent is not None and lexical.parent.type == "program"

    def local_slot(target: Node) -> list[Node] | None:
        """The other uses of ``target``, a local that a top-level ``let``
        with no initialiser binds, alone in the file; None when it is not
        one. A ``let`` anywhere else leaves ``target`` free where it is
        written: a sloppy assignment to a global."""
        local = _text(target)
        # An assignment's target counts as a binding there; any other one
        # is a second write.
        binders = [n for n in binders_of(local) if n.id != target.id]
        declarator = binders[0].parent if len(binders) == 1 else None
        if (
            declarator is None
            or declarator.type != "variable_declarator"
            or declarator.child_by_field_name("name") != binders[0]
            or declarator.child_by_field_name("value") is not None
            or not top_level(declarator)
        ):
            return None
        lexical = declarator.parent
        if (
            lexical is None
            or lexical.type != "lexical_declaration"
            or not any(c.type == "let" for c in lexical.children)
            or (lexical.parent is not None and lexical.parent.type == "export_statement")
        ):
            return None
        return [n for n in uses(local, binders[0]) if n.id != target.id and not _in_type(n)]

    def property_slot(left: Node) -> list[Node] | None:
        """The other uses of ``h.p`` (``left``), where ``h`` is a top-level
        ``const`` alone in the file, not exported, bound to an object literal of plain
        properties none of which is ``p``, and only ever used as ``h.<name>``,
        never called (a call hands ``h`` on as ``this``); None otherwise.
        ``__proto__`` is refused wherever it is spelled: a prototype with a
        setter for ``p`` would be handed the module by the write itself."""
        obj = left.child_by_field_name("object")
        prop = left.child_by_field_name("property")
        if obj is None or obj.type != "identifier" or prop is None or prop.type != "property_identifier":
            return None
        holder, key = _text(obj), _text(prop)
        if key == "__proto__":
            return None
        binders = binders_of(holder)
        declarator = binders[0].parent if len(binders) == 1 else None
        if (
            declarator is None
            or declarator.type != "variable_declarator"
            or declarator.child_by_field_name("name") != binders[0]
            or not _single_const(declarator)
            or not top_level(declarator)
        ):
            return None
        if not plain_object_without(declarator.child_by_field_name("value"), key):
            return None
        found: list[Node] = []
        for use in uses(holder, binders[0]):
            if _in_type(use):
                continue
            member = _member_of(use)
            if member is None or called(member) or _text(member.child_by_field_name("property")) == "__proto__":
                return None
            if member.id == left.id or _text(member.child_by_field_name("property")) != key:
                continue
            found.append(member)
        return found

    def plain_object_without(value: Node | None, key: str) -> bool:
        """Whether ``value`` is an object literal of plain properties, none of
        them ``key`` or ``__proto__``: no spread, method, accessor or
        computed key, any of which could be ``key`` or run code."""
        if value is None or value.type != "object":
            return False
        for member in value.named_children:
            if member.type == "comment":
                continue
            if member.type == "shorthand_property_identifier":
                named = _text(member)
            elif member.type == "pair":
                name = member.child_by_field_name("key")
                named = (
                    _text(name)
                    if name is not None and name.type == "property_identifier"
                    else _string_value(name) if name is not None and name.type == "string" else None
                )
            else:
                return False  # a spread, a method, a getter or setter
            if named is None or named in (key, "__proto__"):
                return False  # a computed key could be `p`
        return True

    def function_slot(left: Node) -> list[Node] | None:
        """The other uses of ``h.p`` (``left``), where ``h`` is a ``const`` of
        the body of a function declaration ``F`` (a test's per-platform
        loader), bound to an object literal of plain properties none of which
        is ``p``, used inside ``F`` only as ``h.<name>`` (never called) and by
        one ``return h``; and ``F`` is a statement of the module, not
        exported, bound once, and spelled only as the callee of ``F(...)``
        whose value is read by fixed names: ``F(...).<name>`` (never called)
        or a ``const`` pattern of fixed keys other than ``p``. The uses of the
        slot are then ``h.p`` inside ``F`` and each ``F(...).p``. None
        otherwise: the module object may go where this does not look."""
        obj = left.child_by_field_name("object")
        prop = left.child_by_field_name("property")
        if obj is None or obj.type != "identifier" or prop is None or prop.type != "property_identifier":
            return None
        holder, key = _text(obj), _text(prop)
        if key == "__proto__":
            return None
        binders = binders_of(holder)
        declarator = binders[0].parent if len(binders) == 1 else None
        if (
            declarator is None
            or declarator.type != "variable_declarator"
            or declarator.child_by_field_name("name") != binders[0]
            or not _single_const(declarator)
        ):
            return None
        lexical = declarator.parent
        body = lexical.parent if lexical is not None else None
        loader = body.parent if body is not None else None
        if (
            body is None
            or body.type != "statement_block"
            or loader is None
            or loader.type != "function_declaration"
            or loader.child_by_field_name("body") != body
            or loader.parent is None
            or loader.parent.type != "program"
        ):
            return None
        if not plain_object_without(declarator.child_by_field_name("value"), key):
            return None
        found: list[Node] = []
        returned = False
        for use in uses(holder, binders[0]):
            if _in_type(use):
                continue
            if not (body.start_byte <= use.start_byte and use.end_byte <= body.end_byte):
                return None  # another `h`: the global this binding does not reach
            parent = use.parent
            if parent is not None and parent.type == "return_statement" and nearest_function(use) == loader:
                if returned or [c for c in parent.named_children if c.type != "comment"] != [use]:
                    return None
                returned = True
                continue
            member = _member_of(use)
            if member is None or called(member) or _text(member.child_by_field_name("property")) == "__proto__":
                return None
            if member.id == left.id or _text(member.child_by_field_name("property")) != key:
                continue
            found.append(member)
        if not returned:
            return None  # only the loader shape: a holder that never leaves `F` is not followed here
        name = loader.child_by_field_name("name")
        if name is None or name.type != "identifier":
            return None
        if [n.id for n in binders_of(_text(name))] != [name.id]:
            return None
        for use in uses(_text(name), name):
            if _in_type(use):
                continue
            call = use.parent
            if call is None or call.type != "call_expression" or call.child_by_field_name("function") != use:
                return None
            taker = call.parent
            if taker is not None and taker.type == "member_expression" and taker.child_by_field_name("object") == call:
                taken = taker.child_by_field_name("property")
                if taken is None or taken.type != "property_identifier" or _text(taken) == "__proto__" or called(taker):
                    return None
                if _text(taken) == key:
                    found.append(taker)
                continue
            if (
                taker is not None
                and taker.type == "variable_declarator"
                and taker.child_by_field_name("value") == call
                and _single_const(taker)
                and fixed_keys_without(taker.child_by_field_name("name"), key)
            ):
                continue
            return None  # the holder handed on, spread, awaited or read by a computed name
        return found

    def fixed_keys_without(pattern: Node | None, key: str) -> bool:
        """Whether ``pattern`` is an object pattern that takes only fixed
        names, none of them ``key`` or ``__proto__``: no rest element and no
        computed key, either of which could take ``key``."""
        if pattern is None or pattern.type != "object_pattern":
            return False
        for part in pattern.named_children:
            if part.type == "comment":
                continue
            if part.type == "shorthand_property_identifier_pattern":
                named = _text(part)
            elif part.type == "pair_pattern":
                label = part.child_by_field_name("key")
                named = (
                    _text(label)
                    if label is not None and label.type == "property_identifier"
                    else _string_value(label) if label is not None and label.type == "string" else None
                )
            else:
                return False  # a rest element, a default
            if named is None or named in (key, "__proto__"):
                return False
        return True

    def held(call: Node, module: str) -> bool:
        """Whether ``call``, a ``require`` of ``module``, is stored by a
        statement ``x = require(...)`` or ``h.p = require(...)`` in a slot
        (:func:`local_slot`, :func:`property_slot`) that nothing else writes
        and every other use reads only as ``<slot>.<name>``. Then the module
        object goes nowhere but to those reads, as ``const m = require(...)``
        followed as ``m.<name>`` does. Only a whole module is judged this way:
        a slot holding an enum's file is not followed to the enum."""
        assignment = call.parent
        if (
            not holders
            or set(by_module[module]) != {_NO_ENUM}
            or any(n.type == "with_statement" for n in _walk(root))
            or assignment is None
            or assignment.type != "assignment_expression"
            or assignment.child_by_field_name("right") != call
            or assignment.parent is None
            or assignment.parent.type != "expression_statement"
        ):
            return False
        left = assignment.child_by_field_name("left")
        if left is not None and left.type == "identifier":
            slot = local_slot(left)
        elif left is not None and left.type == "member_expression":
            slot = property_slot(left)
            if slot is None:
                slot = function_slot(left)
        else:
            slot = None
        return slot is not None and all(
            (taken := _member_of(use)) is not None
            and _text(taken.child_by_field_name("property")) not in _OBJECT_MEMBERS
            for use in slot
        )

    def judge_import(statement: Node) -> None:
        clause = next((c for c in statement.named_children if c.type == "import_require_clause"), None)
        source_node = statement.child_by_field_name("source") or (
            clause.child_by_field_name("source") if clause is not None else None
        )
        spec = _literal(source_node)
        module = module_named(spec)
        if module is not None:
            judge(statement)
        if _type_only(statement):
            return
        if module is None:
            binds = clause is not None or any(c.type == "import_clause" for c in statement.named_children)
            if binds and glob_named(spec):
                judge_glob_specifier(statement, spec)  # `import * as all from "./*.ts"`
            return
        if clause is not None:
            escape(statement, every(module))  # `import m = require("./flags")`
            return
        for part in statement.named_children:
            if part.type != "import_clause":
                continue
            for item in part.named_children:
                if item.type == "namespace_import":
                    name = next((c for c in item.named_children if c.type == "identifier"), None)
                    if name is not None:
                        follow_module(_text(name), name, module)
                elif item.type == "named_imports":
                    for specifier in item.named_children:
                        if specifier.type != "import_specifier" or _type_only(specifier):
                            continue
                        imported = specifier.child_by_field_name("name")
                        local = specifier.child_by_field_name("alias") or imported
                        name = _literal(imported) if imported is not None and imported.type == "string" else (
                            _text(imported) if imported is not None else None
                        )
                        if name in by_module[module] and local is not None:
                            follow_enum(_text(local), local, by_module[module][name])
                elif item.type == "identifier" and "default" in by_module[module]:
                    # A default import of a file that exports the enum as its
                    # default (followed from `export default Flags`).
                    follow_enum(_text(item), item, by_module[module]["default"])

    def follow_declared(value: Node, module: str) -> bool:
        """Follow the module object ``value`` gives when it is the value of
        a ``const`` of its own: ``const m = <value>`` as the module, ``const
        { Flags, X: F } = <value>`` as each owner it names."""
        parent = value.parent
        if not (
            parent is not None
            and parent.type == "variable_declarator"
            and parent.child_by_field_name("value") == value
            and _single_const(parent)
        ):
            return False
        target = parent.child_by_field_name("name")
        if target is not None and target.type == "identifier":
            follow_module(_text(target), target, module)
            return True
        if target is not None and target.type == "object_pattern":
            for prop in target.named_children:
                if prop.type == "comment":
                    continue
                if prop.type == "shorthand_property_identifier_pattern":
                    if _text(prop) in by_module[module]:
                        follow_enum(_text(prop), prop, by_module[module][_text(prop)])
                    continue
                key = prop.child_by_field_name("key") if prop.type == "pair_pattern" else None
                value_node = prop.child_by_field_name("value") if prop.type == "pair_pattern" else None
                if key is not None and key.type == "property_identifier" and value_node is not None and value_node.type == "identifier":
                    if _text(key) in by_module[module]:
                        follow_enum(_text(value_node), value_node, by_module[module][_text(key)])
                    continue
                escape(prop, every(module))  # a rest, a default, a nested or computed key
            return True
        return False

    def follow_loaded(call: Node, module: str) -> bool:
        """``import("./flags")`` whose module object goes only to a name
        followed as the module: ``const m = await import(...)`` (or a
        pattern of it, :func:`follow_declared`), or the one plain parameter
        of a function handed to its ``.then`` (``.then((m) => ...)``)."""
        args = call.child_by_field_name("arguments")
        if args is None or len([c for c in args.named_children if c.type != "comment"]) != 1:
            return False
        parent = call.parent
        if parent is not None and parent.type == "await_expression":
            judge(_within(call, ("variable_declarator",)) or parent)
            return follow_declared(parent, module)
        if (
            parent is None
            or parent.type != "member_expression"
            or parent.child_by_field_name("object") != call
            or _text(parent.child_by_field_name("property")) != "then"
            or parent.parent is None
            or parent.parent.type != "call_expression"
            or parent.parent.child_by_field_name("function") != parent
        ):
            return False
        then_args = [c for c in parent.parent.child_by_field_name("arguments").named_children if c.type != "comment"]
        callback = then_args[0] if then_args else None
        if callback is None or callback.type not in ("arrow_function", "function_expression", "function"):
            return False
        single = callback.child_by_field_name("parameter")
        if single is None:
            params = callback.child_by_field_name("parameters")
            listed = [c for c in params.named_children if c.type != "comment"] if params is not None else []
            if not listed:
                return False
            first = listed[0]
            if first.type in ("required_parameter", "optional_parameter"):
                first = first.child_by_field_name("pattern")
            single = first
        if single is None or single.type != "identifier":
            return False
        judge(parent.parent)
        follow_module(_text(single), single, module)
        return True

    def judge_require(call: Node, module: str) -> None:
        judge(_within(call, ("variable_declarator",)) or call.parent)
        args = call.child_by_field_name("arguments")
        specifier = args.named_children[0] if args is not None and args.named_children else None
        if require_bound or specifier is None or specifier.type != "string" or len(args.named_children) != 1:
            escape(call, every(module))
            return
        parent = call.parent
        if parent is not None and parent.type == "expression_statement":
            return  # `require("./flags");`: run for its side effects
        if follow_declared(call, module):
            return
        if parent is not None and parent.type == "member_expression" and parent.child_by_field_name("object") == call:
            prop = parent.child_by_field_name("property")
            holder = parent.parent
            target = holder.child_by_field_name("name") if holder is not None and holder.type == "variable_declarator" else None
            if (
                prop is not None
                and prop.type == "property_identifier"
                and _text(prop) in by_module[module]
                and holder.child_by_field_name("value") == parent
                and _single_const(holder)
                and target is not None
                and target.type == "identifier"
            ):
                follow_enum(_text(target), target, by_module[module][_text(prop)])
                return
        if held(call, module):
            return
        escape(call, every(module))

    def judge_specifier(node: Node) -> None:
        """A string naming the enum's file anywhere but where it is judged.

        An import or export source, the specifier of ``require(...)`` or
        ``import(...)``, a type, and a call made for its side effect alone
        (``jest.mock("./flags");``) are judged or inert, the last only while
        nothing beside the string can be handed the module back: Vitest
        gives a factory taking a parameter the original module
        (``vi.mock("./flags", async (importOriginal) => ...)``). Anywhere
        else the string hands the file to code that may load it:
        ``module.require(...)``, ``jest.requireActual(...)``,
        ``import.meta.glob(...)``, ``require.cache[require.resolve(...)]``.
        """
        module = module_named(_literal(node))
        if module is None or _in_type(node) or _within(node, ("import_statement", "export_clause")) is not None:
            return
        parent = node.parent
        if parent is not None and parent.type == "export_statement" and parent.child_by_field_name("source") == node:
            return  # `export * from "./flags"`: judged as a re-export
        if parent is not None and parent.type == "arguments":
            call = parent.parent
            function = call.child_by_field_name("function") if call is not None else None
            if (
                parent.named_children[0].id == node.id
                and function is not None
                and (function.type == "import" or (function.type == "identifier" and _text(function) == "require"))
            ):
                return  # judged as a module reference
            if _statement_argument(node):
                return  # a call made for its side effect alone
            takes: list[tuple[int, Node]] = []
            if actual_copied(node, module, takes) or (not takes and original_copied(node, module, takes)):
                # The original module, only copied into the mock's value: the
                # mock is listed, and nothing here can write the original.
                escape(node, every(module), True)
                account(takes, module)
                return
        escape(node, every(module))

    def judge_configured(node: Node, spec: str) -> None:
        """A typed load of a ``#`` name this scan does not resolve: of an
        enum's file only where the checkout's configs may lead there."""
        from flag_cleanup import ts_unresolved_modules

        place = ts_unresolved_modules.place(path, spec, repo_dir)
        for module in sorted(by_module):
            leads = place is True or (place is not False and place.reaches(module))
            globbed.add(module)
            escape(node, [d for d in every(module) if leads or not assumed(d)])

    globbed: set[str] = set()

    def reached(
        node: Node, reach: list[tuple[Path | None, bool]], also: str | None = None, unread: bool = False
    ) -> None:
        """Escape at ``node`` every module a ``(directory, recursive)`` of
        ``reach`` can load (any, for a directory of None), and ``also``.
        ``unread`` when no name there says what is loaded."""
        if not reach and also is None:
            return
        for module in sorted(by_module):
            targets = (Path(module), *links().aliases.get(module, ()))
            if module == also or any(
                root is None or (root in target.parents if recursive else root == target.parent)
                for root, recursive in reach
                for target in targets
            ):
                globbed.add(module)
                escape(node, every(module), unread=unread)

    linked: list[_Links] = []

    def links() -> _Links:
        if not linked:
            linked.append(_links_to(by_module, repo_dir))
        return linked[0]

    def pattern_reach(text: str | None, rooted: bool, base: str | None = "") -> list[tuple[Path | None, bool]]:
        """Where a glob pattern can load from: nothing for an exclusion
        (``!``) or a pattern that matches no script. ``base`` is the
        ``import.meta.glob`` option, as :func:`_base_option` reads it."""
        if text is not None and text.startswith("!"):
            return []
        if text is not None and not _may_load_script(text) and not links().disguised:
            return []
        if rooted and text is not None and text.startswith(("./", "../")):
            if base is None:
                return [(None, True)]
            if base:
                text = base.rstrip("/") + "/" + text.removeprefix("./")
        if rooted and text is not None and text.startswith("/"):
            if "node_modules" in text.split("/"):
                # A workspace link there is not listed (`source_index.symlinks`
                # skips the directory), and it can lead anywhere.
                return [(None, True)]
            # The bundler's config can make any of these directories its root.
            found = [*by_module, *(str(a) for aliases in links().aliases.values() for a in aliases)]
            bases = {base for module in found for base in _roots_above(module)}
            return [(_glob_root(path, text, base), True) for base in sorted(bases)] + list(links().roots)
        return [(_glob_root(path, text), True)]

    def judge_glob(call: Node, loader: str) -> None:
        """``import.meta.glob(...)``, ``import.meta.webpackContext(...)`` or
        ``require.context(...)``: every file its pattern or directory can match
        is loaded and handed back.

        Matching is approximated from the literal directory a pattern starts in
        (an ancestor of the enum's file can reach it, whatever the rest of the
        pattern says), or the context's directory: itself only when
        ``recursive`` is ``false``. The ``regexp`` is not read. A pattern whose
        every match ends in an extension no script has (``*.json``) matches
        nothing. Otherwise a pattern or a directory that is not a plain
        relative literal matches everything, except that a glob pattern
        starting with ``/`` starts in the bundler's root. That can be any
        directory above the enum's, or one holding a link into it
        (:func:`_links_to`). Vite joins such a pattern to the root before
        it reads ``resolve.alias``, so no alias moves it. A ``base`` option
        moves a ``./`` or ``../`` pattern, and one that cannot be read makes
        it match everything.
        """
        args = call.child_by_field_name("arguments")
        items = [c for c in args.named_children if c.type != "comment"] if args is not None else []
        reach: list[tuple[Path | None, bool]] = []
        unread = not items or _literal(items[0]) is None
        if loader == "context":
            recursive = not (len(items) > 1 and items[1].type == "false")
            reach.append((_relative_root(path, _literal(items[0]) if items else None), recursive))
        elif loader == "webpackContext":
            recursive = _recursive_option(items[1] if len(items) > 1 else None)
            reach.append((_relative_root(path, _literal(items[0]) if items else None), recursive))
        else:
            first = items[0] if items else None
            patterns = first.named_children if first is not None and first.type == "array" else [first]
            base = _base_option(items[1] if len(items) > 1 else None)
            unread = all(_literal(pattern) is None for pattern in patterns)
            for pattern in patterns:
                reach += pattern_reach(_literal(pattern), rooted=True, base=base)
        reached(call, reach, unread=unread)

    def judge_glob_specifier(node: Node, spec: str) -> None:
        """An import or require of a glob (``"./*.ts"``), as a bundler that
        expands one loads it. A ``?`` can also start a query (``"./flags?raw"``):
        the file before it is loaded then."""
        base = spec.partition("?")[0]
        queried = module_named(base) if base != spec and _GLOB_SPECIFIER.search(base) is None else None
        reached(node, pattern_reach(spec, rooted=False), queried)

    binders = {n.id for n in ts_syntax.binding_nodes(root)}

    def judge_require_name(node: Node) -> None:
        """``require`` anywhere but as a call, or the object of a call of one
        of its members: a loader handed on (``const r = require``,
        ``(0, require)(...)``, ``const c = require.context``) can load any
        file. ``typeof require`` and ``require.resolve`` load nothing."""
        parent = node.parent
        if parent is None or node.id in binders or foreign(node) or _in_type(node):
            return
        if parent.type == "call_expression" and parent.child_by_field_name("function") == node:
            return  # judged as a call
        if parent.type == "unary_expression":
            operator = parent.child_by_field_name("operator")
            if operator is not None and _text(operator) == "typeof":
                return
        if parent.type == "member_expression" and parent.child_by_field_name("object") == node:
            prop = parent.child_by_field_name("property")
            if prop is None or _text(prop) != "context":
                return  # `require.resolve`, `require.main`, `require.cache[...]`
            holder = parent.parent
            if holder is not None and holder.type == "call_expression" and holder.child_by_field_name("function") == parent:
                return  # judged as a glob loader
        reached(node, [(None, True)], unread=True)

    def judge_create_require(node: Node) -> None:
        """``createRequire`` spelled anywhere: bound under its own name (an
        unaliased import or destructuring, whose uses are each judged here
        too), or called, taken off a module (``m.createRequire(...)``) or
        not, to make a loader (:func:`judge_made_loader`) from this file
        (:func:`based_here`). Anything else
        (renamed, aliased, handed on, re-exported) makes a loader under a
        name this scan does not follow, which can load any file."""
        if _in_type(node):
            return
        parent = node.parent
        if parent is None:
            return
        if (
            parent.type == "import_specifier"
            and parent.child_by_field_name("name") == node
            and (parent.child_by_field_name("alias") is None or _type_only(parent))
        ):
            return
        if node.type == "shorthand_property_identifier_pattern":
            return  # `const { createRequire } = require("module")`
        reference = node
        if node.type == "property_identifier" and parent.type == "member_expression":
            reference = parent  # `require("module").createRequire`
        elif node.type != "identifier":
            reached(node, [(None, True)], unread=True)
            return
        call = reference.parent
        if call is not None and call.type == "call_expression" and call.child_by_field_name("function") == reference:
            if based_here(call):
                judge_made_loader(call, set())
            else:
                reached(call, [(None, True)], unread=True)  # resolves from a base this scan does not read
            return
        reached(node, [(None, True)], unread=True)

    def based_here(call: Node) -> bool:
        """Whether ``createRequire(base)`` resolves from this file: ``base`` is
        exactly ``import.meta.url``, or ``__filename`` where the file binds no
        such name. A specifier is judged from this file, so any other base
        (``path.join(process.cwd(), "package.json")``) leaves it unread."""
        args = call.child_by_field_name("arguments")
        items = [c for c in args.named_children if c.type != "comment"] if args is not None else []
        if len(items) != 1:
            return False
        base = items[0]
        if base.type == "identifier":
            return _text(base) == "__filename" and not any(
                _text(n) == "__filename" for n in ts_syntax.all_binding_nodes(root)
            )
        if base.type != "member_expression":
            return False
        obj = base.child_by_field_name("object")
        prop = base.child_by_field_name("property")
        return obj is not None and obj.type == "meta_property" and _text(obj).replace(" ", "") == "import.meta" and (
            prop is not None and _text(prop) == "url"
        )

    def judge_made_loader(made: Node, followed: set[str]) -> None:
        """``made`` evaluates to a loader ``createRequire`` made. Called with
        one plain string, it is ``require`` of that string, whose specifier
        :func:`judge_specifier` and a glob's judge already see; asked to
        ``resolve`` one, it loads nothing. Bound by a declaration to a plain
        name, each use of that name is judged the same way, except
        ``require``, which is judged wherever it is spelled. Anything else
        (a computed or second argument, ``.cache``, handed on, exported,
        written over, destructured) can load any file."""
        parent = made.parent
        if parent is not None and parent.type == "call_expression" and parent.child_by_field_name("function") == made:
            args = parent.child_by_field_name("arguments")
            items = [c for c in args.named_children if c.type != "comment"] if args is not None else []
            spec = _literal(items[0]) if len(items) == 1 else None
            if spec is None:
                reached(parent, [(None, True)], unread=True)
            elif glob_named(spec):
                judge_glob_specifier(parent, spec)
            return
        if parent is not None and parent.type == "member_expression" and parent.child_by_field_name("object") == made:
            prop = parent.child_by_field_name("property")
            if prop is not None and _text(prop) == "resolve":
                return  # `.resolve(...)`, `.resolve.paths(...)`
        exported = parent is not None and parent.parent is not None and parent.parent.parent is not None and (
            parent.parent.parent.type == "export_statement"
        )
        if (
            parent is not None
            and parent.type == "variable_declarator"
            and parent.child_by_field_name("value") == made
            and not exported  # `export const load = createRequire(...)`: handed to every importer
        ):
            target = parent.child_by_field_name("name")
            if target is not None and target.type == "identifier":
                local = _text(target)
                if local == "require" or local in followed:
                    return  # `require` is judged wherever it is spelled
                followed.add(local)
                for use in uses(local, target):
                    if not _in_type(use):
                        judge_made_loader(use, followed)
                return
        reached(made, [(None, True)], unread=True)

    # Direct `eval` reads the bindings around it, and `with` makes any name
    # an object's member: either can reach the enum, or a name bound to it,
    # without a use this scan sees. Judged once every module the file names
    # is known.
    unseen: list[Node] = []

    # The declaring file: its enum's name, or its `as const` object's, is a
    # use like any other.
    for node in root.named_children:
        declared = _declared(node) if node.type == "export_statement" else None
        if declared is None:
            continue
        if declared.type == "enum_declaration" or declared.type in _CLASS_DECLARATIONS:
            names = [declared.child_by_field_name("name")]
        elif declared.type == "lexical_declaration":
            names = [d.child_by_field_name("name") for d in declared.named_children if d.type == "variable_declarator"]
        else:
            continue
        for name in names:
            if name is not None and name.type in ("identifier", "type_identifier") and _text(name) in by_module.get(path, {}):
                follow_enum(_text(name), name, by_module[path][_text(name)])
    for node in _walk(root):
        if node.type == "import_statement":
            judge_import(node)
        elif node.type == "export_statement":
            spec = _literal(node.child_by_field_name("source"))
            module = module_named(spec)
            if not _type_only(node):
                if module is not None:
                    if not relay_from(node, module):
                        escape(node, every(module))
                elif glob_named(spec):
                    judge_glob_specifier(node, spec)
        elif node.type == "with_statement":
            unseen.append(node)
        elif node.type in ("identifier", "shorthand_property_identifier") and _text(node) == "require":
            judge_require_name(node)
        elif node.type in _CREATE_REQUIRE_LEAVES and _text(node) == "createRequire":
            judge_create_require(node)
        elif node.type == "member_expression" and _member_loader(node):
            parent = node.parent
            if parent is not None and parent.type == "await_expression" and parent.parent is not None:
                # `await vi.importActual<T>(...)` parses as a call of `await vi.importActual`.
                if parent.parent.type == "call_expression" and parent.parent.child_by_field_name("function") == parent:
                    parent, node = parent.parent, parent
            called = parent is not None and parent.type == "call_expression" and parent.child_by_field_name("function") == node
            if not called and not _in_type(node):
                split = _split_load(node) if language != "js" else None
                if split is None:
                    reached(node, [(None, True)], unread=True)  # `const r = module.require`
                elif (
                    len(split) != 1
                    or (spec := _literal(split[0])) is None
                    or glob_named(spec)
                    # `#flags` is a name of the package's own `imports`, which
                    # this scan does not read, unless an alias resolves it.
                    or (spec.startswith("#") and module_named(spec) is None and resolved.get(spec) is None)
                ):
                    named = _literal(split[0]) if len(split) == 1 else None
                    if named is None or glob_named(named):
                        # A typed load of a file only the run knows.
                        reached(node, [(None, True)], unread=named is None)
                    else:
                        judge_configured(node, named)
        elif node.type in ("string", "template_string"):
            judge_specifier(node)
            # A string naming a package of the checkout whose entry is not
            # proven (a deep import, a pattern export) may load any of its
            # files, wherever it stands: unless it only says how a tool
            # compiles the package (`transpilePackages` in a Next config).
            if not ts_workspace_compile_only(path, node):
                for module in workspace_reached(_leading_text(node)):
                    escape(node, every(module))
        elif node.type == "call_expression":
            function = node.child_by_field_name("function")
            if function is not None and function.type == "await_expression":
                # `await vi.importActual<T>(...)`: the loader, called.
                inner = next((c for c in function.named_children if c.type != "comment"), None)
                if inner is not None and _member_loader(inner):
                    function = inner
            if function is not None and function.type == "identifier" and _text(function) == "eval":
                unseen.append(node)
            if function is not None and function.type == "member_expression":
                obj = function.child_by_field_name("object")
                prop = function.child_by_field_name("property")
                name = _text(prop) if prop is not None else ""
                if obj is not None and obj.type == "meta_property" and name in ("glob", "globEager"):
                    judge_glob(node, "glob")
                elif obj is not None and obj.type == "meta_property" and name == "webpackContext":
                    judge_glob(node, "webpackContext")
                elif obj is not None and obj.type == "identifier" and _text(obj) == "require" and name == "context":
                    judge_glob(node, "context")
                elif obj is not None and obj.type == "identifier" and _text(obj) == "Astro" and name == "glob":
                    judge_glob(node, "glob")
            args = node.child_by_field_name("arguments")
            # Past a comment: `import(/* webpackChunkName: "x" */ ...)`.
            first = next((c for c in args.named_children if c.type != "comment"), None) if args is not None else None
            spec = _literal(first)
            module = module_named(spec)
            if function is None:
                continue
            if module is None:
                # `require("./*.ts")`, `import(`./pages/${p}`)`,
                # `module.require(p)`; a bare `require(...);` only runs the files.
                required = (function.type == "identifier" and _text(function) == "require") or _member_loader(function)
                side_effect = required and node.parent is not None and node.parent.type == "expression_statement"
                if (function.type == "import" or required) and not side_effect and first is not None and not _in_type(node):
                    if glob_named(spec):
                        judge_glob_specifier(node, spec)
                    elif spec is None:
                        reached(node, pattern_reach(_computed_pattern(first), rooted=False), unread=True)
                continue
            if _in_type(node):
                continue  # `typeof import("./flags")` is a type
            if function.type == "import":
                if not vitest_mock(node) and not follow_loaded(node, module):
                    escape(node, every(module))
            elif function.type == "identifier" and _text(function) == "require":
                judge_require(node, module)
    reachable = {m for m in resolved.values() if m in by_module} | globbed | ({path} if path in by_module else set())
    for node in unseen:
        for module in sorted(reachable):
            escape(node, every(module))
    found = [escapes[k] for k in sorted(escapes)]
    if relays is not None and bound is None and here in by_module:
        # The declaring file's judgment also answers for the files that bind
        # a module the run cannot follow and hand it on whole
        # (`import * as U from "~f"; Object.values(U)`): that module may be
        # this one, and what is done with it is never judged.
        from flag_cleanup import ts_unresolved_modules

        for where, line, text, nameless in ts_unresolved_modules.takers(repo_dir, here, "default" in by_module[here]):
            found += [
                xk.Refusal(where, line, xk.UNKNOWN_MODULE, text, d.entry, unread=nameless and assumed(d))
                for d in every(here)
            ]
    return found


def enum_written(path: str, source: str, entries: tuple[xk.KeyDeclaration, ...]) -> set[str]:
    """The entries ``source`` shows a write of (:func:`ts_enum_constant.written`)."""
    from flag_cleanup import ts_enum_constant

    return ts_enum_constant.written(path, source, entries)


def component_escapes(
    path: str, source: str, entries: tuple[xk.KeyDeclaration, ...], repo_dir: str
) -> list[xk.Refusal]:
    """The escapes in the code of a Vue, Svelte or Astro file.

    Its scripts and Astro frontmatter (see :func:`_script_regions`) are read
    as one TypeScript module, the markup blanked out around them, and judged
    as :func:`enum_escapes` judges a file, except that a read of an entry
    escapes too: a component is never rewritten, so that read would stay
    live. Nor is it read by ``references``, so the enum's name spelled
    anywhere in the code but an import or ``require`` of its file, or a use
    followed from one, escapes: through an import that does not resolve
    (``$lib/flags`` under a generated config) or one a framework adds
    unwritten, the name is all there is to go on. The markup is not parsed,
    so a name the code binds to the enum or its file escapes wherever the
    markup spells it, hyphenated too (Vue's ``:feature-flags`` binds
    ``featureFlags``), and so does Svelte's ``$F``, which subscribes to ``F``
    itself; at a Vue ``<template src>``, whose markup is another file's,
    every such name escapes. Loads in the
    markup are :func:`component_match`'s, and so is a file whose code cannot
    be found: then this finds nothing. An MDX document's code samples are
    neither code nor markup (:func:`_component_view`).
    """
    source = _component_view(path, source)
    regions = _script_regions(path, source)
    if regions is None:
        return []
    parts: list[str] = []
    done = 0
    language = "ts"
    for tag, start, end in regions:
        lang = _LANG.search(source, tag, start)
        if lang is not None and lang.group(1).lower() in ("tsx", "jsx"):
            language = "tsx"
        parts += [re.sub(r"[^\n]", " ", source[done:start]), source[start:end]]
        done = end
    parts.append(re.sub(r"[^\n]", " ", source[done:]))
    code = "".join(parts)
    bound: dict[str, list[xk.KeyDeclaration]] = {}
    judged: list[tuple[int, int]] = []
    lines = source.split("\n")
    found: dict[tuple[int, str], xk.Refusal] = {}
    for refusal in _enum_escapes(path, code, entries, repo_dir, language, bound, judged):
        text = lines[refusal.line - 1].strip()
        found.setdefault((refusal.line, refusal.entry), replace(refusal, text=text))

    def refuse(line: int, decls) -> None:
        for decl in decls:
            key = (line + 1, decl.entry)
            plain = xk.Refusal(path, line + 1, xk.UNSUPPORTED_FORM, lines[line].strip(), decl.entry)
            if key not in found or plain.weight > found[key].weight:
                found[key] = plain

    def escape(offset: int, local: str) -> None:
        refuse(source.count("\n", 0, offset), bound.get(local, ()))

    raw = code.encode("utf-8")
    owners = sorted({d.owner for d in entries if d.owner is not None})
    spelled_owner = re.compile(xk.mention_pattern(owners).pattern.encode("utf-8"))
    for mention in spelled_owner.finditer(raw):
        if not any(start <= mention.start() < end for start, end in judged):
            owner = mention.group().decode("utf-8")
            refuse(raw.count(b"\n", 0, mention.start()), [d for d in entries if d.owner == owner])

    if bound:
        for template in _TEMPLATE_TAG.finditer(source):
            if _SRC.search(template.group()):
                for local in sorted(bound):
                    escape(template.start(), local)  # Vue's markup, in another file
        names = "|".join(re.escape(local) for local in sorted(bound))
        for store in re.finditer(rf"(?<![\w$])\$({names})(?![\w$])", code):
            escape(store.start(), store.group(1))
        edges = [0] + [offset for _tag, start, end in regions for offset in (start, end)] + [len(source)]
        for local in sorted(bound):
            hyphenated = "".join(f"(?:{c}|-{c.lower()})" if c.isupper() else re.escape(c) for c in local)
            spelled = re.compile(rf"(?<![A-Za-z0-9_]){hyphenated}(?![A-Za-z0-9_])")
            for begin, end in zip(edges[::2], edges[1::2]):
                for mention in spelled.finditer(source, begin, end):
                    escape(mention.start(), local)
    return [found[k] for k in sorted(found)]


#: An enum name no source can spell. Judged as that enum's file, a module has
#: every ``ns.<export>`` taken for another export's and left alone, so what
#: the enum escape scan still finds is the module object itself handed on.
_NO_ENUM = "\x00"


def _whole_modules(modules: Iterable[str]) -> tuple[xk.KeyDeclaration, ...]:
    return tuple(xk.KeyDeclaration(m, _NO_ENUM, _NO_ENUM, m) for m in sorted(modules))


def module_pattern(modules: Iterable[str], repo_dir: str) -> re.Pattern[str]:
    """What a file's text holds when it can reach one of ``modules`` (see
    :func:`enum_module_pattern`)."""
    return enum_module_pattern(_whole_modules(modules), repo_dir)


def module_escapes(
    path: str,
    source: str,
    modules: Iterable[str],
    repo_dir: str,
    pattern: re.Pattern[str] | None = None,
    holders: bool = False,
) -> list[xk.Refusal]:
    """Every use in ``path`` that hands one of ``modules`` on as an object,
    which can then reach any of its exports by a name computed at run time.

    Judged as :func:`enum_escapes` judges an enum's file: a namespace import
    or ``require`` of it used as anything but ``ns.<export>`` or a type, a
    re-export of it in any form, a dynamic ``import()``, ``import m =
    require(...)``, and every loader that can load it. A Vue, Svelte or
    Astro file is judged by :func:`component_escapes`, and its markup by
    :func:`component_match` against ``pattern`` (built when not given).
    ``holders`` follows a ``require`` stored in a slot written once and read
    only by member (see :func:`_enum_escapes`); a component's code is never
    judged that way."""
    entries = _whole_modules(modules)
    if Path(path).suffix not in source_index.COMPONENT_SUFFIXES:
        if holders:
            return _enum_escapes(path, source, entries, repo_dir, _language(path), holders=True)
        return enum_escapes(path, source, entries, repo_dir)
    found = component_escapes(path, source, entries, repo_dir)
    hit = component_match(path, source, (pattern or module_pattern(modules, repo_dir),))
    if hit is not None:
        line = source.count("\n", 0, hit) + 1
        found.append(xk.Refusal(path, line, xk.UNSUPPORTED_FORM, source.split("\n")[line - 1].strip()))
    return found


def constant_module_escapes(path: str, repo_dir: str) -> list[xk.Refusal]:
    """Each use that hands the module declaring a key constant at ``path`` on
    as an object, ``unsupported-form``: a namespace import or ``require`` of
    it used as anything but ``ns.<export>`` or a type, any re-export of it but
    a barrel's ``export * from`` (followed instead), a dynamic ``import()``,
    ``import m = require(...)``, and every loader that can load it, found
    through any specifier that can name it. Judged as a function wrapper's
    module is (see :func:`flag_cleanup.wrapper_ts.handed_on`), except that a
    ``require`` stored in a slot written once and read only as
    ``<slot>.<name>`` (``modules.constants = require(...)``, then
    ``modules.constants.OTHER``) reaches no export by a computed name, so it
    is followed rather than refused. A function wrapper's module is not
    judged so: a call through the slot is one its proof never looks for."""
    from flag_cleanup import wrapper_ts

    return [
        xk.Refusal(where, line, xk.UNSUPPORTED_FORM, text)
        for where, line, text in wrapper_ts.handed_on(repo_dir, path, named=True, holders=True)
    ] + _default_takers(path, repo_dir) + _published(path) + _unknown_takers(path, repo_dir)


def _published(path: str) -> list[xk.Refusal]:
    """The module's first export, when a published package holds it
    (:func:`flag_cleanup.ts_barrels.public_entry`): its consumers import it
    by path, by name or through an entry this run cannot see, so its
    declarations stay (their reads in the checkout still fold, those of a
    constructed holder too: no file of the checkout changes it here, which is
    what ``harmless`` says)."""
    if not ts_barrels.public_entry(path):
        return []
    try:
        source = Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return [xk.Refusal(path, 1, xk.UNSUPPORTED_FORM, "", harmless=True)]
    root = ts_syntax._parse(source, _language(path))
    first = next((s for s in root.named_children if s.type == "export_statement"), None)
    found = xk.refusal(path, first if first is not None else root, xk.UNSUPPORTED_FORM, source)
    return [replace(found, harmless=True)]


def _unknown_takers(path: str, repo_dir: str) -> list[xk.Refusal]:
    """Each place that may take the module at ``path``, or a barrel of it,
    whole through a specifier the run cannot follow
    (:mod:`flag_cleanup.ts_unresolved_modules`)."""
    from flag_cleanup import ts_unresolved_modules, wrapper_ts

    try:
        source = Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        source = "export default"
    has_default = _MAY_DEFAULT.search(source) is not None
    return [
        xk.Refusal(where, line, xk.UNKNOWN_MODULE, text)
        for module in sorted(wrapper_ts.barrels_of(repo_dir, path))
        for where, line, text, _nameless in ts_unresolved_modules.takers(repo_dir, module, has_default)
    ]


#: A module whose default import hands something of it over.
_MAY_DEFAULT = re.compile(r"\bdefault\b|\bmodule\s*\.\s*exports\b|\bexports\s*\.|\bexport\s*=")


def _default_barrels(modules: set[str], repo_dir: str) -> set[str]:
    """Every file that re-exports from one of ``modules`` or from another such
    file (``export { ... } from``, ``export * from``), however it names what
    it hands on: the files an importer of a default export can name instead of
    its module. Over-approximate by design: a file found wrongly is only read."""
    stop = _stop_for(repo_dir)
    suffixes = _PLAIN_SUFFIXES & set(source_index.all_suffixes())
    candidates = [
        f for f in source_index.files(repo_dir, suffixes, with_ignored=True) if "export" in _file_text(f.resolved)
    ]
    found: set[str] = set()
    changed = True
    while changed:
        changed = False
        for candidate in candidates:
            if candidate.resolved in modules or candidate.resolved in found:
                continue
            text = _file_text(candidate.resolved)
            if "from" not in text:
                continue
            tree = ts_syntax._parse(text, _language(candidate.resolved))
            for statement in tree.named_children:
                if statement.type != "export_statement":
                    continue
                spec = _string_value(statement.child_by_field_name("source"))
                if spec is None:
                    continue
                target = _resolve(candidate.resolved, spec, stop, workspace=True)
                if target is not None and str(Path(target).resolve()) in modules | found:
                    found.add(candidate.resolved)
                    changed = True
                    break
    return found


def _file_text(path: str) -> str:
    try:
        return Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return ""


def default_importers(declarations: tuple[xk.KeyDeclaration, ...], repo_dir: str) -> re.Pattern[str]:
    """What a file's text holds when it can import one of the default exports
    ``declarations``: the module's own specifier and every barrel's."""
    modules = {d.module for d in declarations}
    return module_pattern(modules | _default_barrels(modules, repo_dir), repo_dir)


def _default_takers(path: str, repo_dir: str) -> list[xk.Refusal]:
    """When the module at ``path`` makes its default export hold a key
    constant (``export default K``, ``export { K as default }``,
    ``module.exports = K``), each place that takes that default,
    ``unsupported-form``: ``import F from``, ``import { default as F } from``,
    a re-export ``export { default } from`` or ``export { default as F }
    from``, a ``require()`` not destructured into named members, and a
    dynamic ``import()``. The importer binds the value under a name of its
    own, which no reader rule spells, so its reads are never judged.

    A specifier that resolves to another file is not one; one that resolves
    to nothing in a file whose text can name the module (a package or path
    alias the resolver cannot read) is, since it may be."""
    try:
        source = Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return []
    root = ts_syntax._parse(source, _language(path))
    exports = _default_exports_of_key(root, _string_consts(root), None)
    if not exports:
        return []
    from flag_cleanup import ts_scope

    module = str(Path(path).resolve())
    found: list[xk.Refusal] = []
    stop = _stop_for(repo_dir)
    folded = False
    for importer in xk.mention_files(repo_dir, (), exclude=(path,), also=module_pattern({module}, repo_dir)):
        if not importer.endswith(ts_scope.FAMILY_EXTENSIONS):  # a component is judged by `handed_on`
            continue
        try:
            text = Path(importer).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            found.append(xk.Refusal(importer, 1, xk.UNSUPPORTED_FORM, ""))
            continue
        tree = ts_syntax._parse(text, _language(importer))
        for site, specifier in _takes_default(tree, text):
            spec = _string_value(specifier)
            target = resolve_specifier(importer, spec, repo_dir) if spec is not None else None
            if target is not None and str(Path(target).resolve()) != module:
                continue
            if _judged_by_references(site, spec, importer, module, stop) and not tree.has_error:
                # A default import of the module itself: `references` judges
                # the binding, folds the reads it proves and names every
                # mention it cannot. Only the export it leaves is reported.
                folded = True
                continue
            found.append(xk.refusal(importer, site, xk.UNSUPPORTED_FORM, text))
    if folded:
        found.extend(xk.refusal(path, node, xk.UNSUPPORTED_FORM, source) for node in exports)
    return found


def _judged_by_references(site: Node, spec: str | None, importer: str, module: str, stop: Path) -> bool:
    """Whether ``site`` is a plain default import (``import F from``, ``import
    { default as F } from``, not ``import * as m``) of ``module`` itself, which
    :func:`references` judges at its binding."""
    if site.type != "import_statement" or spec is None:
        return False
    if any(c.type == "namespace_import" for part in site.named_children for c in part.named_children):
        return False
    target = _resolve(importer, spec, stop, workspace=True)
    return target is not None and str(Path(target).resolve()) == module


def _takes_default(root: Node, text: str) -> list[tuple[Node, Node | None]]:
    """``(site, specifier)`` for each place in a file that can take a
    module's default export: a default import or ``{ default as F }``, a
    re-export of ``default``, a namespace import or ``export * as`` in a file
    that spells ``.default`` or ``["default"]``, a ``require()`` that is not a
    destructuring into named members, and a dynamic ``import()``."""
    reads_default = bool(re.search(r"\.\s*default\b|\[\s*[\"'`]default[\"'`]\s*\]", text))
    found: list[tuple[Node, Node | None]] = []
    for node in _walk(root):
        if node.type in ("import_statement", "export_statement"):
            source = node.child_by_field_name("source")
            if source is None:
                continue
            for part in node.named_children:
                if part.type == "import_clause":
                    for clause in part.named_children:
                        if clause.type == "identifier" or (clause.type == "namespace_import" and reads_default):
                            found.append((node, source))
                        elif clause.type == "named_imports" and any(
                            _text(spec.child_by_field_name("name")) == "default"
                            for spec in clause.named_children
                            if spec.type == "import_specifier"
                        ):
                            found.append((node, source))
                elif part.type == "export_clause" and any(
                    _text(spec.child_by_field_name("name")) == "default"
                    for spec in part.named_children
                    if spec.type == "export_specifier"
                ):
                    found.append((node, source))
                elif part.type == "namespace_export" and reads_default:
                    found.append((node, source))
        elif node.type == "call_expression":
            function = node.child_by_field_name("function")
            arguments = node.child_by_field_name("arguments")
            first = next((a for a in arguments.named_children if a.type != "comment"), None) if arguments else None
            if function is None or first is None:
                continue
            if function.type == "import":
                found.append((node, first))
            elif function.type == "identifier" and _text(function) == "require":
                holder = node.parent
                declarator = holder is not None and holder.type == "variable_declarator"
                pattern = holder.child_by_field_name("name") if declarator else None
                if (
                    pattern is not None
                    and pattern.type == "object_pattern"
                    and holder.child_by_field_name("value") == node
                    and not any(c.type == "rest_pattern" for c in pattern.named_children)
                    and "default" not in {
                        _text(c.child_by_field_name("key") or c) for c in pattern.named_children
                    }
                ):
                    continue  # `const { K } = require(...)`: named members only
                found.append((node, first))
    return found


def declared_classifiers(path: str, source: str) -> set[tuple[str, str]]:
    """Empty: a TS/JS key constant has no owner, so no owner can compete."""
    return set()


def reads_beside_mentions(path, source, declarations, accessors, repo_dir):
    """:func:`references` with every ``not-a-read`` mention set aside: what a
    reader whose mentions stay (the declaration is kept) still reads. A TS
    constant cannot be reassigned, so a mention in a branch the fold keeps
    cannot change what the folded read would have said."""
    reads, refused = references(path, source, declarations, accessors, repo_dir)
    return reads, [r for r in refused if r.reason != xk.NOT_A_READ]


def reads_beside_entries(path, source, declarations, accessors, repo_dir):
    """:func:`references` of a file that also uses an enum entry in a way that
    is no read, with those uses set aside. The entry is never deleted and is
    taken not to change, so such a use says nothing of a read beside it. In a
    test it may: it can arrange the flag the read then checks."""
    from flag_cleanup import ts_flag_map_keys, ts_tests

    if ts_flag_map_keys.is_test_support(path, repo_dir) or ts_tests.is_test_file(source, _language(path)):
        return references(path, source, declarations, accessors, repo_dir)
    return references(path, source, declarations, accessors, repo_dir, beside=True)


_PROFILE = xk.Profile(
    language_family=frozenset({"ts", "tsx", "js"}),
    declarations=declarations,
    references=references,
    reads_beside_mentions=reads_beside_mentions,
    reads_beside_entries=reads_beside_entries,
    declared_names=declared_names,
    declared_classifiers=declared_classifiers,
    entry_findings=entry_findings,
    enum_escapes=enum_escapes,
    enum_written=enum_written,
    enum_relays=True,
    enum_module_pattern=enum_module_pattern,
    enum_unparsed_suffixes=source_index.COMPONENT_SUFFIXES,
    enum_unparsed_match=component_match,
    enum_unparsed_escapes=component_escapes,
    module_escapes=constant_module_escapes,
    reexport_aliases=ts_barrels.alias_names,
    default_importers=default_importers,
)
for _language_name in ("ts", "tsx", "js"):
    xk.register(_language_name, _PROFILE)
