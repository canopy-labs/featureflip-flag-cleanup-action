"""What a TypeScript or JavaScript expression refers to where it is written.

:func:`Checkout.terms` answers one question for every caller: which written
values, or which declared type, may ``expr`` stand for here. A name is looked
up by scope (the innermost declaration around the use, a parameter included),
then followed: into its initializer, everything assigned to it, its default,
the property a pattern takes out of it, the member of an object, enum, class or
``this`` it names, and through the imports and exports of the repository.

What cannot be followed is a term too: ``package`` names the package an import
came from, ``parameter`` a parameter (beside its ``type``, if it has one), and :data:`OPEN` anything
else, so a caller always sees that part of the answer is missing.

Texts are the CUSTOMER's: a file the run rewrote is read as it was before.
"""

from __future__ import annotations

import os
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field

from tree_sitter import Node

from flag_cleanup import cross_file_keys, cross_file_ts, ts_scope

FUNCTIONS = frozenset(
    {"arrow_function", "function_expression", "function", "generator_function", "function_declaration",
     "generator_function_declaration", "method_definition"}
)
CLASSES = frozenset({"class_declaration", "abstract_class_declaration", "class"})
_SIGNATURES = frozenset(
    {"function_type", "constructor_type", "method_signature", "function_signature", "construct_signature",
     "call_signature", "abstract_method_signature", "index_signature"}
)
#: Erased or transparent around an expression: what it wraps is the value.
WRAPPED = frozenset(
    {"parenthesized_expression", "as_expression", "satisfies_expression", "non_null_expression", "type_assertion",
     "spread_element", "await_expression"}
)
_BLOCKS = frozenset({"statement_block", "program", "for_statement", "for_in_statement", "switch_body", "class_static_block"})
_WRITES = frozenset({"assignment_expression", "augmented_assignment_expression"})
_NAMES = frozenset({"identifier", "shorthand_property_identifier", "undefined"})
#: How many steps one answer may take before the rest is left open.
_DEPTH = 40
#: How many it may take in all: a chain of names each written several times
#: doubles at every one.
_STEPS = 5000


@dataclass(frozen=True)
class Term:
    """One thing an expression may stand for."""

    #: ``value``, ``type``, ``parameter``, ``package`` or ``open``.
    form: str
    node: Node | None = None
    file: File | None = None
    #: Members still to be taken from it (``props.a.b`` of a parameter: ``("a", "b")``).
    keys: tuple[str, ...] = ()
    #: ``(specifier, exported name)`` of a ``package`` term.
    package: tuple[str, str | None] | None = None


OPEN = Term("open")


@dataclass
class File:
    path: str
    root: Node
    repo_dir: str
    _binders: dict[str, list[tuple[Node, Node]]] | None = None
    _writes: list[Node] | None = None
    _imports: dict[str, ts_scope.Import] | None = None

    def imports(self) -> dict[str, ts_scope.Import]:
        if self._imports is None:
            self._imports = {i.local: i for i in ts_scope._imports_of(self.root, self.path, self.repo_dir)}
        return self._imports

    def writes(self) -> list[Node]:
        """Every assignment in the file."""
        if self._writes is None:
            self._writes = [n for n in cross_file_keys.walk(self.root) if n.type in _WRITES]
        return self._writes

    def binders(self, use: Node, name: str | None = None) -> list[Node]:
        """The declarations of the name ``use`` spells in the innermost scope around it."""
        if self._binders is None:
            self._binders = {}
            for nodes in ts_scope._collected(self.root, None).values():
                for node in nodes:
                    scope = _scope(node)
                    if scope is not None:
                        self._binders.setdefault(ts_scope.text(node), []).append((scope, node))
        holding = [
            (scope.end_byte - scope.start_byte, node)
            for scope, node in self._binders.get(name or ts_scope.text(use), ())
            if scope.start_byte <= use.start_byte and use.end_byte <= scope.end_byte
        ]
        least = min((size for size, _n in holding), default=None)
        return [node for size, node in holding if size == least]


def _block(node: Node | None) -> Node | None:
    while node is not None and node.type not in _BLOCKS:
        node = node.parent
    return node


def _scope(binder: Node) -> Node | None:
    """Where the name ``binder`` declares is visible; ``None`` for a node that declares none."""
    node = binder.parent
    while node is not None:
        named = node.child_by_field_name("name")
        if node.type in FUNCTIONS or node.type in CLASSES:
            if named is not None and named.id == binder.id:
                own = node.type in ("function_expression", "function", "generator_function", "class")
                return node if own else _block(node.parent)
            return node
        if node.type in _SIGNATURES or node.type in ("catch_clause", "for_in_statement"):
            return node
        if node.type in ("enum_declaration", "internal_module", "module", "interface_declaration", "type_alias_declaration"):
            return _block(node.parent)
        if node.type == "variable_declarator":
            if node.parent is not None and node.parent.type == "variable_declaration":  # `var`
                node = node.parent
                while node.parent is not None and node.type not in FUNCTIONS:
                    node = node.parent
                return node
            return _block(node.parent)
        if node.type in _WRITES:
            return None
        if node.type in ("import_statement", "program"):
            while node.parent is not None:
                node = node.parent
            return node
        node = node.parent
    return None


def member_name(node: Node | None) -> str | None:
    """The property a member access, or an ``o["name"]``, names."""
    if node is None:
        return None
    if node.type == "subscript_expression":
        return cross_file_ts._string_value(node.child_by_field_name("index"))
    prop = node.child_by_field_name("property")
    return ts_scope.text(prop) if prop is not None else None


def _key(node: Node) -> str:
    return ts_scope.text(node).strip("'\"")


def _pattern(binder: Node) -> tuple[Node | None, tuple[str, ...], list[Node]]:
    """``(what holds the pattern, members taken from outside in, defaults)``."""
    keys: list[str] = []
    defaults: list[Node] = []
    if binder.type == "shorthand_property_identifier_pattern":
        keys.append(ts_scope.text(binder))
    child, node = binder, binder.parent
    while node is not None:
        if node.type in ("assignment_pattern", "object_assignment_pattern"):
            right = node.child_by_field_name("right")
            # Of a nested pattern's default only the whole one is a default of the name.
            if right is not None and child.id != right.id and child.id == binder.id:
                defaults.append(right)
        elif node.type == "pair_pattern":
            keys.append(_key(node.child_by_field_name("key")))
        elif node.type == "array_pattern":
            keys.append(str(sum(c.type == "," for c in node.children if c.start_byte < child.start_byte)))
        elif node.type == "rest_pattern":
            keys.append("...")
        elif node.type != "object_pattern":
            return node, tuple(reversed(keys)), defaults
        child, node = node, node.parent
    return None, (), defaults


def enclosing(node: Node, kinds: frozenset[str]) -> Node | None:
    held = node.parent
    while held is not None and held.type not in kinds:
        held = held.parent
    return held


def returned(function: Node) -> list[Node]:
    """The expressions ``function`` itself returns."""
    body = function.child_by_field_name("body")
    if body is None:
        return []
    if body.type != "statement_block":
        return [body]
    found, pending = [], [body]
    while pending:
        node = pending.pop()
        if node.type == "return_statement":
            found.extend([c for c in node.named_children if c.type != "comment"][:1])
        elif node.type not in FUNCTIONS and node.type not in CLASSES:
            pending.extend(node.named_children)
    return found


@dataclass
class Checkout:
    """The files of one repository as the run found them."""

    repo_dir: str
    #: The customer's text of each file the run changed, by resolved path.
    originals: Mapping[str, str] = field(default_factory=dict)
    _files: dict[str, File | None] = field(default_factory=dict)
    #: Answers other modules keep for the run.
    memo: dict = field(default_factory=dict)
    #: Set when a limit cut an answer short: part of it was never looked at. The
    #: caller clears it before asking and must not take the answer as whole.
    cut: bool = False
    _left: int = 0

    def text(self, path: str) -> str | None:
        held = self.originals.get(os.path.realpath(path))
        if held is not None:
            return held
        try:
            with open(path, encoding="utf-8", newline="") as handle:
                return handle.read()
        except (OSError, UnicodeDecodeError):
            return None

    def file(self, path: str) -> File | None:
        key = os.path.realpath(path)
        if key not in self._files:
            text = self.text(key)
            self._files[key] = File(key, ts_scope.parse(text, key), self.repo_dir) if text is not None else None
        return self._files[key]

    # --- values ---------------------------------------------------------------

    def terms(self, node: Node | None, file: File, keys: tuple[str, ...] = ()) -> list[Term]:
        """What ``node``, or the member ``keys`` of it, may stand for."""
        self._left = _STEPS
        found = list(self._terms(node, file, keys, frozenset()))
        return found or [OPEN]

    def _terms(self, node: Node | None, file: File, keys: tuple[str, ...], seen: frozenset) -> Iterator[Term]:
        here = (file.path, node.start_byte, node.end_byte, node.type, keys) if node is not None else None
        if node is None or here in seen or self._stop(len(seen)):
            yield OPEN
            return
        seen = seen | {here}
        kind = node.type
        if kind in WRAPPED:
            inner = [c for c in node.named_children if c.type != "comment"]
            if not inner:
                yield OPEN
                return
            value = inner[-1] if kind == "type_assertion" else inner[0]
            yield from self._terms(value, file, keys, seen)
            if kind in ("as_expression", "satisfies_expression", "type_assertion") and len(inner) > 1:
                yield Term("type", inner[0] if kind == "type_assertion" else inner[-1], file, keys)
        elif kind in _NAMES:
            yield from self._name(node, file, keys, seen)
        elif kind == "this":
            yield from self._this(node, file, keys, seen)
        elif kind in ("member_expression", "subscript_expression"):
            name = member_name(node)
            held = node.child_by_field_name("object")
            if name is None or held is None:
                yield OPEN
                return
            found = list(self._terms(held, file, (name, *keys), seen))
            yield from found
            yield from self._member_writes(node, held, name, file, keys, seen)
        elif kind == "ternary_expression":
            for part in ("consequence", "alternative"):
                yield from self._terms(node.child_by_field_name(part), file, keys, seen)
        elif kind == "binary_expression" and ts_scope.text(node.child_by_field_name("operator")) in ("||", "&&", "??"):
            for part in ("left", "right"):
                yield from self._terms(node.child_by_field_name(part), file, keys, seen)
        elif kind == "assignment_expression":
            yield from self._terms(node.child_by_field_name("right"), file, keys, seen)
        elif kind == "sequence_expression":
            yield from self._terms(node.named_children[-1], file, keys, seen)
        elif kind == "object" and keys:
            yield from self._property(node, file, keys, seen)
        elif kind == "call_expression":
            yield from self._call(node, file, keys, seen)
        elif kind == "new_expression" and keys:
            for made in self._terms(node.child_by_field_name("constructor"), file, (), seen):
                if made.form == "value" and made.node.type in CLASSES:
                    yield from self._class_member(made.node, made.file, keys, seen)
                else:
                    yield Term("value", node, file, keys)
        elif kind in CLASSES and keys:
            yield from self._class_member(node, file, keys, seen)
        elif kind == "enum_declaration" and keys:
            body = node.child_by_field_name("body")
            # A member without a value is its own node: a number.
            value = next((
                c.child_by_field_name("value") or c for c in body.named_children
                if _key(c.child_by_field_name("name") or c) == keys[0]
            ), None)
            yield Term("value", value, file, keys[1:]) if value is not None else OPEN
        else:
            yield Term("value", node, file, keys)

    def _stop(self, depth: int) -> bool:
        self._left -= 1
        if depth > _DEPTH or self._left < 0:
            self.cut = True
            return True
        return False

    def _name(self, node: Node, file: File, keys: tuple[str, ...], seen: frozenset) -> Iterator[Term]:
        binders = file.binders(node)
        if not binders:
            yield Term("value", node, file, keys) if ts_scope.text(node) == "undefined" else OPEN
            return
        for binder in binders:
            yield from self._binder(binder, file, keys, seen)
            for write in file.writes():
                left = write.child_by_field_name("left")
                if left is not None and ts_scope._assigned_identifier(left) is not None and (
                    ts_scope.text(ts_scope._assigned_identifier(left)) == ts_scope.text(binder)
                    and any(b.id == binder.id for b in file.binders(left, ts_scope.text(binder)))
                ):
                    yield from self._terms(write.child_by_field_name("right"), file, keys, seen)

    def _binder(self, binder: Node, file: File, keys: tuple[str, ...], seen: frozenset) -> Iterator[Term]:
        holder, taken, defaults = _pattern(binder)
        for default in defaults:
            yield from self._terms(default, file, keys, seen)
        keys = taken + keys
        kind = holder.type if holder is not None else ""
        if kind in FUNCTIONS and _is_named(holder, binder) or kind in CLASSES or kind == "enum_declaration":
            yield from self._terms(holder, file, keys, seen) if keys else [Term("value", holder, file)]
        elif kind == "variable_declarator":
            value, declared = holder.child_by_field_name("value"), holder.child_by_field_name("type")
            if declared is not None:
                yield Term("type", declared, file, keys)
            if value is not None:
                yield from self._terms(value, file, keys, seen)
            elif declared is None and holder.parent is not None and holder.parent.parent is not None and (
                holder.parent.parent.type == "for_in_statement"
            ):
                yield OPEN
        elif kind in ("required_parameter", "optional_parameter", "formal_parameters", *FUNCTIONS):
            declared = holder.child_by_field_name("type") if kind.endswith("_parameter") else None
            default = holder.child_by_field_name("value") if kind.endswith("_parameter") else None
            if default is not None:
                yield from self._terms(default, file, keys, seen)
            if declared is not None:
                yield Term("type", declared, file, keys)
            yield Term("parameter", binder, file, keys)
        elif enclosing(binder, frozenset({"import_statement"})) is not None:
            held = file.imports().get(ts_scope.text(binder))
            yield from self._imported(held, keys, seen) if held is not None else [OPEN]
        else:
            yield OPEN

    def _imported(self, held: ts_scope.Import, keys: tuple[str, ...], seen: frozenset) -> Iterator[Term]:
        if held.module is None:
            yield Term("package", keys=keys, package=(held.specifier or "", held.imported))
            return
        if held.imported in (None, "="):
            if held.imported is None and keys:
                yield from self._exported(held.module, keys[0], keys[1:], seen)
            yield from self._exported(held.module, "=", keys, seen) if held.imported == "=" or not keys else ()
            return
        yield from self._exported(held.module, held.imported, keys, seen)

    def _exported(self, module: str, name: str, keys: tuple[str, ...], seen: frozenset) -> Iterator[Term]:
        file, here = self.file(module), (module, name, keys)
        if file is None or here in seen or self._stop(len(seen)):
            yield OPEN
            return
        seen, any_found = seen | {here}, False
        for value in _exports(file.root, name):
            if isinstance(value, tuple):
                source, inner = value
                target = ts_scope.resolve(file.path, source, self.repo_dir)
                if target is None:
                    any_found = True
                    yield Term("package", keys=keys, package=(source, inner))
                elif inner == "*":  # `export *`: one of several places the name may come from
                    found = [t for t in self._exported(target, name, keys, seen) if t.form != "open"]
                    any_found = any_found or bool(found)
                    yield from found
                elif inner is None:
                    any_found = True
                    yield from self._exported(target, keys[0], keys[1:], seen) if keys else [OPEN]
                else:
                    any_found = True
                    yield from self._exported(target, inner, keys, seen)
            else:
                any_found = True
                yield from self._terms(value, file, keys, seen)
        if not any_found:
            yield OPEN

    def _property(self, held: Node, file: File, keys: tuple[str, ...], seen: frozenset) -> Iterator[Term]:
        for part in reversed(held.named_children):
            if part.type == "spread_element":
                spread = [t for t in self._terms(part, file, keys, seen)]
                yield from spread
                continue
            name = part.child_by_field_name("key") or part.child_by_field_name("name") or part
            if part.type == "comment" or _key(name) != keys[0]:
                continue
            if part.type == "pair":
                yield from self._terms(part.child_by_field_name("value"), file, keys[1:], seen)
            elif part.type == "method_definition":
                yield Term("value", part, file, keys[1:]) if not _accessor(part) else OPEN
            else:
                yield from self._terms(part, file, keys[1:], seen)
            return
        yield OPEN

    def _class_member(self, cls: Node, file: File, keys: tuple[str, ...], seen: frozenset) -> Iterator[Term]:
        body, name, found = cls.child_by_field_name("body"), keys[0], False
        for member in body.named_children if body is not None else ():
            own = member.child_by_field_name("name")
            if own is not None and member.type == "method_definition" and ts_scope.text(own) == "constructor":
                for parameter in member.child_by_field_name("parameters").named_children:
                    pattern = parameter.child_by_field_name("pattern")
                    if pattern is not None and ts_scope.text(pattern) == name and any(
                        c.type in ("accessibility_modifier", "readonly", "override_modifier") for c in parameter.children
                    ):
                        found = True
                        yield from self._binder(pattern, file, keys[1:], seen)
            if own is None or ts_scope.text(own) != name:
                continue
            found = True
            if member.type == "method_definition":
                yield Term("value", member, file, keys[1:]) if not _accessor(member) else OPEN
                continue
            declared, value = member.child_by_field_name("type"), member.child_by_field_name("value")
            if declared is not None:
                yield Term("type", declared, file, keys[1:])
            if value is not None:
                yield from self._terms(value, file, keys[1:], seen)
        for write in file.writes():
            left = write.child_by_field_name("left")
            if (
                left is not None and left.type == "member_expression" and member_name(left) == name
                and ts_scope.text(left.child_by_field_name("object")) == "this" and _inside(write, cls)
            ):
                found = True
                yield from self._terms(write.child_by_field_name("right"), file, keys[1:], seen)
        if not found:
            yield OPEN

    def _this(self, node: Node, file: File, keys: tuple[str, ...], seen: frozenset) -> Iterator[Term]:
        held = node.parent
        while held is not None:
            if held.type in CLASSES or held.type == "object":
                yield from self._terms(held, file, keys, seen) if keys else [Term("value", held, file)]
                return
            if held.type in ("function_declaration", "function_expression", "function", "generator_function"):
                break
            held = held.parent
        yield OPEN

    def _member_writes(self, use: Node, held: Node, name: str, file: File, keys, seen) -> Iterator[Term]:
        """``o.name = value`` of the object ``use`` reads ``name`` from."""
        if held.type != "identifier":
            return
        for written, value in self.written_members(held, file):
            if written == name:
                yield from self._terms(value, file, keys, seen)

    def written_members(self, node: Node, file: File) -> Iterator[tuple[str, Node]]:
        """``(name, value)`` of each ``o.name = value`` of the object the identifier ``node`` names."""
        mine = {b.id for b in file.binders(node)}
        for write in file.writes():
            left = write.child_by_field_name("left")
            if left is None or left.type not in ("member_expression", "subscript_expression"):
                continue
            owner, name = left.child_by_field_name("object"), member_name(left)
            if name is not None and owner is not None and owner.type == "identifier" and (
                ts_scope.text(owner) == ts_scope.text(node) and mine & {b.id for b in file.binders(owner)}
            ):
                yield name, write.child_by_field_name("right")

    def _call(self, node: Node, file: File, keys: tuple[str, ...], seen: frozenset) -> Iterator[Term]:
        callee = node.child_by_field_name("function")
        given = arguments(node)
        name = ts_scope.text(callee) if callee is not None else ""
        if name == "require" and len(given) == 1 and not file.binders(callee):
            source = cross_file_ts._string_value(given[0])
            module = ts_scope.resolve(file.path, source, self.repo_dir) if source is not None else None
            held = ts_scope.Import("", None, module, specifier=source)
            yield from self._imported(held, keys, seen)
            return
        if name == "Object.freeze" and len(given) == 1:
            yield from self._terms(given[0], file, keys, seen)
            return
        made = [t for t in self._terms(callee, file, (), seen) if t.form == "value" and t.node.type in FUNCTIONS and not t.keys]
        for function in made:
            for value in returned(function.node):
                yield from self._terms(value, function.file, keys, seen)
        yield Term("value", node, file, keys)

    # --- types ----------------------------------------------------------------

    def type_named(
        self, name: str, file: File, asked: set[tuple[str, str]] | None = None
    ) -> tuple[Node | tuple[str, str | None], File] | None:
        """The declaration of the type ``name`` here, or its ``(package, name)``.
        ``asked`` holds the modules already searched: re-exports may form a ring."""
        asked = set() if asked is None else asked
        if (file.path, name) in asked:
            return None
        asked.add((file.path, name))
        for node in cross_file_keys.walk(file.root):
            if node.type in ("type_alias_declaration", "interface_declaration", *CLASSES) and (
                (n := node.child_by_field_name("name")) is not None and ts_scope.text(n) == name
            ):
                return node, file
        held = file.imports().get(name)
        if held is not None:
            if held.module is None:
                return (held.specifier or "", held.imported), file
            target = self.file(held.module)
            return self.type_named(held.imported, target, asked) if target is not None and held.imported else None
        for node in file.root.named_children:
            source = cross_file_ts._string_value(node.child_by_field_name("source")) if node.type == "export_statement" else None
            if source is None:
                continue
            target = ts_scope.resolve(file.path, source, self.repo_dir)
            inner = next((i for a, i in _clause(node) if a == name), None)
            star = any(c.type == "*" for c in node.children)
            if target is None:
                if inner is not None:
                    return (source, inner), file
            elif (inner is not None or star) and (there := self.file(target)) is not None:
                found = self.type_named(inner or name, there, asked)
                if found is not None:
                    return found
        return None

    # --- strings --------------------------------------------------------------

    def string(self, node: Node | None, file: File) -> str | None:
        """The one string ``node`` can be, or ``None``."""
        values = set()
        for term in self.terms(node, file):
            if term.form == "type":
                continue  # `as const`, `: string`: says nothing the value does not
            text = cross_file_ts._string_value(term.node) if term.form == "value" and not term.keys else None
            if text is None:
                return None
            values.add(text)
        return values.pop() if len(values) == 1 else None


def arguments(call: Node) -> list[Node]:
    held = call.child_by_field_name("arguments")
    if held is None or held.type != "arguments":
        return []
    return [a for a in held.named_children if a.type != "comment"]


def _accessor(member: Node) -> bool:
    return any(c.type in ("get", "set") for c in member.children)


def _inside(node: Node, holder: Node) -> bool:
    return holder.start_byte <= node.start_byte and node.end_byte <= holder.end_byte


def _is_named(function: Node, binder: Node) -> bool:
    named = function.child_by_field_name("name")
    return named is not None and named.id == binder.id


def _clause(export: Node) -> list[tuple[str, str]]:
    """``(exported name, inner name)`` of each part of an ``export { … }``."""
    clause = next((c for c in export.named_children if c.type == "export_clause"), None)
    return [
        (ts_scope.text(part.child_by_field_name("alias") or inner), ts_scope.text(inner))
        for part in (clause.named_children if clause is not None else ())
        if (inner := part.child_by_field_name("name")) is not None
    ]


def _exports(root: Node, name: str) -> Iterator[Node | tuple[str, str | None]]:
    """What a module exports as ``name`` (``"="`` for the module itself): nodes
    of the file, or ``(specifier, name there)`` with ``"*"`` for ``export *``
    and ``None`` for a namespace."""
    for node in root.named_children:
        if node.type == "export_statement":
            source = cross_file_ts._string_value(node.child_by_field_name("source"))
            default = any(c.type == "default" for c in node.children)
            inner = node.child_by_field_name("declaration") or node.child_by_field_name("value")
            if default and name == "default" and inner is not None:
                yield inner
            elif any(c.type == "=" for c in node.children) and name in ("=", "default"):  # `export = x`
                yield node.named_children[-1]
            elif inner is not None and not default:
                if inner.type in ("lexical_declaration", "variable_declaration"):
                    for declarator in inner.named_children:
                        for n in cross_file_keys.walk(declarator.child_by_field_name("name") or declarator):
                            if n.type in ("identifier", "shorthand_property_identifier_pattern") and ts_scope.text(n) == name:
                                yield n if n.type == "identifier" else declarator
                elif (n := inner.child_by_field_name("name")) is not None and ts_scope.text(n) == name:
                    yield inner
            space = next((c for c in node.named_children if c.type == "namespace_export"), None)
            if space is not None and source is not None:
                if ts_scope.text(space.named_children[0]) == name:
                    yield source, None
            elif source is not None and any(c.type == "*" for c in node.children):
                yield source, "*"
            for outer, held in _clause(node):
                if outer == name:
                    if source is not None:
                        yield source, held
                    else:
                        clause = next(c for c in node.named_children if c.type == "export_clause")
                        yield next(
                            p.child_by_field_name("name") for p in clause.named_children
                            if ts_scope.text(p.child_by_field_name("alias") or p.child_by_field_name("name")) == name
                        )
        elif node.type == "expression_statement" and node.named_children and node.named_children[0].type == "assignment_expression":
            left = ts_scope.text(node.named_children[0].child_by_field_name("left"))
            value = node.named_children[0].child_by_field_name("right")
            if left in (f"module.exports.{name}", f"exports.{name}"):
                yield value
            elif left == "module.exports":
                if name in ("=", "default"):
                    yield value
                elif value is not None and value.type == "object":
                    for part in value.named_children:
                        key = part.child_by_field_name("key") or part.child_by_field_name("name") or part
                        if _key(key) == name:
                            yield part.child_by_field_name("value") if part.type == "pair" else part
