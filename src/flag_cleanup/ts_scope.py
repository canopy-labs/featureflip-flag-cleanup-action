"""File-level facts for the TypeScript and JavaScript keyless-wrapper proof.

TS scopes are not modelled. A proof rests instead on a name being bound
exactly once in its file (:func:`bindings`), the rule the TS key-constant
resolution already uses: a second binding anywhere in the file, whatever its
scope, refuses. That is sound without a scope walk, and costs only calls a
scope walk would have proven.

Types are not inferred either. A receiver's class is read off what is
written: a parameter's or field's annotation naming a class, a ``new C()``
initializer, an import of a module-level ``const x = new C()``, or the class
name itself for a static call. A module-level ``const x = { ... }`` is its
own owner, the way a class is for a static call. Anything else (a union, a
generic, ``any``, an interface, a call's result) has no class here.

Specifiers resolve as :func:`resolve` reads them, which also follows a
JavaScript file's declaration file and an explicit ``baseUrl``.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from tree_sitter import Node

from flag_cleanup import cross_file_keys, cross_file_ts, ts_syntax

TS_EXTENSIONS = (".ts", ".mts", ".cts")
TSX_EXTENSIONS = (".tsx",)
JS_EXTENSIONS = (".js", ".jsx", ".mjs", ".cjs")
FAMILY_EXTENSIONS = TS_EXTENSIONS + TSX_EXTENSIONS + JS_EXTENSIONS


def grammar(path: str) -> str:
    """``ts``, ``tsx`` or ``js``: the grammar the engine and Gate 1 parse
    ``path`` with (``js`` is the TSX grammar)."""
    if path.endswith(TSX_EXTENSIONS):
        return "tsx"
    if path.endswith(JS_EXTENSIONS):
        return "js"
    return "ts"


def parse(source: str, path: str) -> Node:
    return ts_syntax._parse(source, grammar(path))


def text(node: Node) -> str:
    return node.text.decode("utf-8", "replace")


def _resolved(path: str) -> str:
    return str(Path(path).resolve())


# --- Bindings --------------------------------------------------------------------

#: Import forms whose bound identifier ``ts_syntax.binding_nodes`` does not
#: see: a namespace import, a default import and ``import x = require()``.
_IMPORT_HOLDERS = ("namespace_import", "import_clause", "import_require_clause")


_TARGET_WRAPPERS = ("parenthesized_expression", "as_expression", "satisfies_expression", "non_null_expression", "type_assertion")


def _assigned_identifier(left: Node | None) -> Node | None:
    """The identifier ``(x as any) = …`` and its kin assign to, else ``None``."""
    while left is not None and left.type in _TARGET_WRAPPERS:
        named = [c for c in left.named_children if c.type != "comment"]
        left = named[-1] if left.type == "type_assertion" and named else (named[0] if named else None)
    return left if left is not None and left.type == "identifier" else None


def bindings(root: Node, name: str) -> list[Node]:
    """Every node binding ``name`` anywhere in the file.

    Declarations, parameters and assignment targets come from
    :func:`ts_syntax.binding_nodes`; import aliases and the three import forms
    it does not see are added. In ``import { a as b }`` only ``b`` is bound,
    and ``export { x }`` binds nothing."""
    if _INDEXED and _INDEXED[-1][0] == root:
        return list(_index().get(name, ()))
    return bindings_of(root, (name,))[name]


#: The file :func:`indexed` holds and, once asked for, the bindings of every
#: name in it.
_INDEXED: list[tuple[Node, dict[str, list[Node]]]] = []


@contextmanager
def indexed(root: Node) -> Iterator[None]:
    """Answers every :func:`bindings` of the file ``root`` from one pass over
    it while open: for a judgment that asks about most names of a file, which
    in a bundle is thousands of passes otherwise."""
    _INDEXED.append((root, {}))
    try:
        yield
    finally:
        _INDEXED.pop()


def _index() -> dict[str, list[Node]]:
    root, found = _INDEXED[-1]
    if not found:
        found.update(_collected(root, None))
        found.setdefault("", [])  # built, though the file may bind nothing
    return found


def bindings_of(root: Node, names: Iterable[str]) -> dict[str, list[Node]]:
    """:func:`bindings` of each of ``names``, from one pass over the file."""
    wanted = set(names)
    if _INDEXED and _INDEXED[-1][0] == root:
        return {name: list(_index().get(name, ())) for name in wanted}
    found = _collected(root, wanted)
    return {name: found.get(name, []) for name in wanted}


def _collected(root: Node, wanted: set[str] | None) -> dict[str, list[Node]]:
    """The bindings of each name of ``wanted``, or of every name."""
    found: dict[str, list[Node]] = {}
    for node in ts_syntax.binding_nodes(root):
        name = text(node)
        if wanted is not None and name not in wanted:
            continue
        parent = node.parent
        if parent is not None and parent.type == "export_specifier":
            continue
        if (
            parent is not None
            and parent.type == "import_specifier"
            and parent.child_by_field_name("alias") is not None
            and parent.child_by_field_name("name") == node
        ):
            continue
        found.setdefault(name, []).append(node)
    seen = {node.id for nodes in found.values() for node in nodes}
    for node in cross_file_keys.walk(root):
        if node.type == "import_specifier":
            alias = node.child_by_field_name("alias")
            if alias is not None and (wanted is None or text(alias) in wanted):
                found.setdefault(text(alias), []).append(alias)
        elif node.type in _IMPORT_HOLDERS:
            for c in node.named_children:
                if c.type == "identifier" and (wanted is None or text(c) in wanted):
                    found.setdefault(text(c), []).append(c)
        elif node.type in ("assignment_expression", "augmented_assignment_expression"):
            target = _assigned_identifier(node.child_by_field_name("left"))
            if target is None or (wanted is not None and text(target) not in wanted):
                continue
            if target.id not in seen:
                found.setdefault(text(target), []).append(target)
    return found


# --- Imports ---------------------------------------------------------------------


@dataclass(frozen=True)
class Import:
    """One name a file binds from another module."""

    local: str
    #: The exported name; ``None`` for a namespace (``import * as ns``,
    #: ``const ns = require(...)``), ``"default"`` for a default import, and
    #: ``"="`` for ``import x = require(...)``.
    imported: str | None
    #: The file the specifier resolves to, absolute; ``None`` when it does not
    #: resolve (a package, an ambiguous path, a config this cannot read).
    module: str | None
    type_only: bool = False
    #: At the top of the file, where a proof needs it.
    top: bool = True
    #: The specifier as written (``"./flags"``, ``"ts-mockito"``); ``None`` when
    #: it is not a plain string.
    specifier: str | None = None


def resolve(reader_path: str, specifier: str, repo_dir: str) -> str | None:
    """The file an import on the wrapper path reaches, read as
    :func:`cross_file_ts.resolve_specifier` reads it, and also through a
    JavaScript file's own declaration file (``flags.js`` beside
    ``flags.d.ts``) and an explicit ``baseUrl``, unless the specifier may
    name a package a runtime reads first, and to a workspace package's source
    (:func:`flag_cleanup.ts_workspace.resolve`). Every specifier the proof or the
    test-double checks follow is read this way, so they agree."""
    from flag_cleanup import wrapper_ts  # it imports this module

    return cross_file_ts.resolve_specifier(
        reader_path,
        specifier,
        repo_dir,
        beside_declarations=True,
        base_url=lambda reader, spec: not wrapper_ts.may_be_package(reader, spec, repo_dir),
        workspace=True,
    )


def _imports_of(root: Node, path: str, repo_dir: str) -> list[Import]:
    def resolve_node(node: Node | None) -> str | None:
        spec = cross_file_ts._string_value(node)
        if spec is None:
            return None
        found = resolve(path, spec, repo_dir)
        return _resolved(found) if found is not None else None

    found: list[Import] = []
    require_global = not bindings(root, "require")
    for node in cross_file_keys.walk(root):
        if node.type == "import_statement":
            top = node.parent is not None and node.parent.type == "program"
            source = node.child_by_field_name("source")
            module = resolve_node(source)
            specifier = cross_file_ts._string_value(source)
            whole_type = any(c.type == "type" for c in node.children)
            for part in node.named_children:
                if part.type == "import_require_clause":
                    name = next((c for c in part.named_children if c.type == "identifier"), None)
                    if name is not None:
                        source = part.child_by_field_name("source")
                        found.append(
                            Import(text(name), "=", resolve_node(source), whole_type, top, cross_file_ts._string_value(source))
                        )
                    continue
                if part.type != "import_clause":
                    continue
                for clause in part.named_children:
                    if clause.type == "identifier":
                        found.append(Import(text(clause), "default", module, whole_type, top, specifier=specifier))
                    elif clause.type == "namespace_import":
                        name = next((c for c in clause.named_children if c.type == "identifier"), None)
                        if name is not None:
                            found.append(Import(text(name), None, module, whole_type, top, specifier=specifier))
                    elif clause.type == "named_imports":
                        for spec in clause.named_children:
                            if spec.type != "import_specifier":
                                continue
                            imported = spec.child_by_field_name("name")
                            alias = spec.child_by_field_name("alias")
                            local = alias if alias is not None else imported
                            if imported is None or local is None:
                                continue
                            type_only = whole_type or any(c.type == "type" for c in spec.children)
                            found.append(Import(text(local), text(imported), module, type_only, top, specifier=specifier))
        elif node.type == "variable_declarator" and require_global:
            value = node.child_by_field_name("value")
            target = node.child_by_field_name("name")
            if value is None or target is None or value.type != "call_expression":
                continue
            function = value.child_by_field_name("function")
            if function is None or function.type != "identifier" or text(function) != "require":
                continue
            args = value.child_by_field_name("arguments")
            specs = [] if args is None else [c for c in args.named_children if c.type != "comment"]
            if len(specs) != 1:
                continue
            module = resolve_node(specs[0])
            specifier = cross_file_ts._string_value(specs[0])
            lexical = node.parent
            top = (
                lexical is not None
                and lexical.type == "lexical_declaration"
                and any(c.type == "const" for c in lexical.children)
                and lexical.parent is not None
                and lexical.parent.type == "program"
            )
            if target.type == "identifier":
                found.append(Import(text(target), None, module, False, top, specifier=specifier))
            elif target.type == "object_pattern":
                # Only the shorthand `{ f }`: a renaming `{ f: g }` is not
                # needed by the spec's call shapes, and refusing it is safe.
                found += [
                    Import(text(p), text(p), module, False, top, specifier=specifier)
                    for p in target.named_children
                    if p.type == "shorthand_property_identifier_pattern"
                ]
    return found


def _in_import(node: Node) -> bool:
    """Whether a binding node is made by an import or a require."""
    current = node.parent
    while current is not None and current.type not in ("program", "statement_block"):
        if current.type == "import_statement":
            return True
        if current.type == "variable_declarator":
            value = current.child_by_field_name("value")
            function = value.child_by_field_name("function") if value is not None and value.type == "call_expression" else None
            return function is not None and function.type == "identifier" and text(function) == "require"
        current = current.parent
    return False


# --- Static types ----------------------------------------------------------------


@dataclass(frozen=True)
class TypeRef:
    """A class declared at the top of a file."""

    #: Resolved absolute path of the declaring file.
    path: str
    name: str
    #: The class itself (a static call's receiver), not an instance of it.
    static: bool = False


_CLASSES = ("class_declaration",)
#: What `this` cannot be seen through: each gives `this` a value of its own.
_THIS_BARRIERS = frozenset(
    {
        "function_declaration",
        "function_expression",
        "function",
        "generator_function_declaration",
        "generator_function",
        "class",
        "class_declaration",
        "abstract_class_declaration",
        "class_static_block",
        "program",
    }
)
#: The modifiers that make a constructor parameter a field as well.
_PARAMETER_PROPERTY = ("accessibility_modifier", "readonly", "override_modifier")


def _nothing(value: Node | None) -> bool:
    """Whether a value is ``undefined`` or ``null``."""
    return value is not None and (
        value.type == "null" or (value.type in ("undefined", "identifier") and text(value) == "undefined")
    )


def _tested_only(node: Node) -> bool:
    """Whether a reference is only asked whether it is set: ``!x`` or the
    condition ``if (x)`` itself. Nothing is handed on."""
    parent = node.parent
    if parent is None:
        return False
    if parent.type == "unary_expression":
        operator = parent.child_by_field_name("operator")
        return operator is not None and text(operator) == "!"
    if parent.type == "parenthesized_expression" and parent.parent is not None:
        return parent.parent.type in ("if_statement", "while_statement") and parent.parent.child_by_field_name("condition") == parent
    return False


def top_level(node: Node) -> bool:
    parent = node.parent
    if parent is not None and parent.type == "export_statement":
        parent = parent.parent
    return parent is not None and parent.type == "program"


def _top_nodes(root: Node) -> list[Node]:
    return [
        c.child_by_field_name("declaration") if c.type == "export_statement" else c
        for c in root.named_children
    ]


def top_declarations(root: Node, kinds: tuple[str, ...], name: str) -> list[Node]:
    """The declarations of ``name`` of one of ``kinds`` at the top of a file."""
    found = []
    for node in _top_nodes(root):
        if node is None or node.type not in kinds:
            continue
        declared = node.child_by_field_name("name")
        if declared is not None and text(declared) == name:
            found.append(node)
    return found


def holds_object_literal(declarator: Node | None) -> bool:
    """Whether a module-level ``const`` declarator is ``name = { ... }`` with no
    written type: the object is then its own owner, as a class is of its
    static members."""
    return (
        declarator is not None
        and declarator.type == "variable_declarator"
        and declarator.child_by_field_name("type") is None
        and (value := declarator.child_by_field_name("value")) is not None
        and value.type == "object"
        and declarator.parent is not None
        and top_level(declarator.parent)
        and any(c.type == "const" for c in declarator.parent.children)
    )


def factory_owner(name: str) -> str:
    """The owner of the members of the object a factory function returns:
    ``buildFlags()`` for ``function buildFlags(...) { return { ... }; }``.
    No class can be named so, so it never meets a class's ``TypeRef``."""
    return f"{name}()"


def factory_name(owner: str) -> str | None:
    """The factory function an owner names, or ``None`` for any other owner."""
    return owner[:-2] if owner.endswith("()") else None


def _only_statement(body: Node | None) -> Node | None:
    """The one statement of a block, comments aside."""
    if body is None or body.type != "statement_block":
        return None
    statements = [c for c in body.named_children if c.type != "comment"]
    return statements[0] if len(statements) == 1 else None


def _returned(function: Node) -> Node | None:
    """What a plain function returns when its whole body is ``return <expr>;``,
    parentheses taken off: no ``async``, no ``*``, no type parameters."""
    if function.type != "function_declaration" or any(c.type in ("async", "*") for c in function.children):
        return None
    if function.child_by_field_name("type_parameters") is not None:
        return None
    statement = _only_statement(function.child_by_field_name("body"))
    if statement is None or statement.type != "return_statement":
        return None
    returned = [c for c in statement.named_children if c.type != "comment"]
    if len(returned) != 1:
        return None
    value = returned[0]
    while value.type == "parenthesized_expression":
        inner = [c for c in value.named_children if c.type != "comment"]
        if len(inner) != 1:
            return None
        value = inner[0]
    return value


def factory_object(function: Node | None) -> Node | None:
    """The object literal a top-level factory function returns, fresh on every
    call: ``function buildFlags(client) { return { m() { ... } }; }``.

    A spread or a computed key in the literal may put any value under a
    member's name, so such a literal is no factory's."""
    if function is None or function.type != "function_declaration" or not top_level(function):
        return None
    value = _returned(function)
    if value is None or value.type != "object":
        return None
    for member in value.named_children:
        if member.type == "spread_element":
            return None
        key = member.child_by_field_name("key" if member.type == "pair" else "name")
        if key is not None and key.type == "computed_property_name":
            return None
    return value


def _top_function(root: Node, name: str) -> Node | None:
    """The one top-level function declaration of ``name``."""
    found = top_declarations(root, ("function_declaration",), name)
    return found[0] if len(found) == 1 else None


def top_value(root: Node, name: str) -> Node | None:
    """The one module-level ``const`` declarator of ``name``."""
    hits = []
    for node in _top_nodes(root):
        if node is None or node.type != "lexical_declaration" or not any(c.type == "const" for c in node.children):
            continue
        hits += [
            d
            for d in node.named_children
            if d.type == "variable_declarator"
            and (n := d.child_by_field_name("name")) is not None
            and n.type == "identifier"
            and text(n) == name
        ]
    return hits[0] if len(hits) == 1 else None


def _is_this_member(node: Node, name: str) -> bool:
    """``this.<name>`` or ``this["<name>"]``."""
    if node.type == "member_expression":
        obj, prop = node.child_by_field_name("object"), node.child_by_field_name("property")
        return obj is not None and obj.type == "this" and prop is not None and text(prop) == name
    if node.type == "subscript_expression":
        obj, index = node.child_by_field_name("object"), node.child_by_field_name("index")
        if obj is None or obj.type != "this" or index is None:
            return False
        return text(index)[1:-1] == name if index.type == "string" else True
    return False


def _assigns_this(left: Node, name: str) -> bool:
    """Whether an assignment target is, or destructures into, ``this.<name>``."""
    return any(_is_this_member(n, name) for n in cross_file_keys.walk(left))


def _this_assignments(body: Node, name: str) -> list[Node]:
    """Every assignment to ``this.<name>`` anywhere in a class body, plain or
    destructuring, by member or subscript. A computed subscript counts, as it
    may be the name."""
    return [
        n
        for n in cross_file_keys.walk(body)
        if n.type in ("assignment_expression", "augmented_assignment_expression")
        and (left := n.child_by_field_name("left")) is not None
        and _assigns_this(left, name)
    ]


def _exports_directly(root: Node, name: str) -> bool:
    """Whether a module exports its top-level declaration ``name`` under
    that name and no other export could bind it: ``export class X``,
    ``export const x = ...`` or ``export { X }``. An ``export { Y as X }``,
    an ``export *``, a CommonJS export assignment, or a default export of the
    declaration makes it unprovable."""
    direct = 0
    for node in cross_file_keys.walk(root):
        if node.type in ("assignment_expression", "augmented_assignment_expression"):
            left = node.child_by_field_name("left")
            written = text(left) if left is not None else ""
            if written == "module.exports" or written.startswith(("module.exports.", "module.exports[", "exports.", "exports[")):
                return False
        elif node.type == "export_statement":
            if any(c.type == "*" for c in node.children):
                return False
            if node.child_by_field_name("source") is not None:
                alias = next((c for c in node.named_children if c.type == "namespace_export"), None)
                if alias is not None and name in text(alias):
                    return False
            declaration = node.child_by_field_name("declaration")
            if declaration is None:
                continue
            if any(c.type == "default" for c in node.children):
                continue
            if declaration.type == "lexical_declaration":
                declared = [d.child_by_field_name("name") for d in declaration.named_children]
            else:
                declared = [declaration.child_by_field_name("name")]
            direct += sum(1 for d in declared if d is not None and text(d) == name) if top_level(declaration) else 0
        elif node.type == "export_specifier":
            written = node.child_by_field_name("name")
            alias = node.child_by_field_name("alias")
            exported = alias if alias is not None else written
            if exported is None or text(exported) != name:
                continue
            clause_parent = node.parent.parent if node.parent is not None else None
            if alias is not None or (clause_parent is not None and clause_parent.child_by_field_name("source") is not None):
                return False
            direct += 1
    return direct == 1


def _lexical_block(bound: Node) -> Node | None:
    """The block a ``let``/``const`` binding is scoped to, when ``bound`` is
    the name of one declared directly in a statement block."""
    declarator = bound.parent
    if declarator is None or declarator.type != "variable_declarator" or declarator.child_by_field_name("name") != bound:
        return None
    declaration = declarator.parent
    if declaration is None or declaration.type != "lexical_declaration" or text(declaration.children[0]) not in ("let", "const"):
        return None
    block = declaration.parent
    return block if block is not None and block.type == "statement_block" else None


def _via_require(node: Node | None) -> bool:
    """Whether a binding node is made by ``require`` rather than ``import``."""
    current = None if node is None else node.parent
    while current is not None and current.type != "program":
        if current.type == "variable_declarator":
            return True
        current = current.parent
    return False


def _constructor_assignment(constructor: Node, name: str) -> Node | None:
    """The one ``this.<name> = ...`` statement directly in a constructor's body."""
    body = constructor.child_by_field_name("body")
    hits = []
    for statement in [] if body is None else body.named_children:
        if statement.type != "expression_statement":
            continue
        expression = next(iter(statement.named_children), None)
        if expression is not None and expression in _this_assignments(statement, name):
            hits.append(expression)
    return hits[0] if len(hits) == 1 else None


# --- Files -----------------------------------------------------------------------


@dataclass
class File:
    #: Resolved absolute path.
    path: str
    source: str
    root: Node
    imports: list[Import] = field(default_factory=list)
    #: The bindings of every name in the file, once one was asked for.
    _bound: dict[str, list[Node]] = field(default_factory=dict, compare=False, repr=False)

    def bindings(self, name: str) -> list[Node]:
        """:func:`bindings` of ``name``, from one pass over the file however
        many names are asked for: a ``File`` never changes, and a walk that
        judges each read of a file asks about the same few again and again."""
        if not self._bound:
            self._bound.update(_collected(self.root, None))
            self._bound.setdefault("", [])  # built, though the file may bind nothing
        return list(self._bound.get(name, ()))

    def binding(self, name: str) -> Node | None:
        """The file's one binding of ``name``; ``None`` for none or several."""
        found = self.bindings(name)
        return found[0] if len(found) == 1 else None

    def binding_of(self, use: Node) -> Node | None:
        """The binding a use of a name means: the file's one binding of it, or
        a ``let``/``const`` declared directly in the innermost block around
        ``use`` that declares the name, when nothing else inside that block
        binds the name and no ``with`` sits between them. ``None`` when that
        cannot be told."""
        found = self.bindings(text(use))
        if len(found) == 1:
            return found[0]
        around = [
            (block, bound)
            for bound in found
            if (block := _lexical_block(bound)) is not None
            and block.start_byte <= use.start_byte
            and use.end_byte <= block.end_byte
        ]
        if not around:
            return None
        # Blocks that all hold the use nest, so the innermost starts last.
        block, bound = max(around, key=lambda pair: pair[0].start_byte)
        inside = [b for b in found if block.start_byte <= b.start_byte and b.end_byte <= block.end_byte]
        node = use.parent
        while node is not None and node != block:
            if node.type == "with_statement":
                return None
            node = node.parent
        return bound if inside == [bound] else None

    def import_of(self, name: str) -> Import | None:
        """The import binding ``name``, when it is the file's only binding of it."""
        node = self.binding(name)
        if node is None or not _in_import(node):
            return None
        hits = [i for i in self.imports if i.local == name]
        return hits[0] if len(hits) == 1 else None


class Files:
    """Parsed files, shared by every proof of one wrapper.

    Keyed by path AND content: a file another pass has edited since it was
    cached is parsed again, so a span is never computed on stale bytes."""

    def __init__(self, repo_dir: str, trees: dict[tuple[str, str], Node] | None = None) -> None:
        self.repo_dir = repo_dir
        self._cache: dict[str, File] = {}
        #: Parse trees by ``(path, text)``, which an owner may share between
        #: instances: a tree depends on the text alone, where a :class:`File`'s
        #: imports also depend on what the resolver finds on disk.
        self._trees = trees

    def file(self, path: str, source: str | None = None) -> File | None:
        key = _resolved(path)
        cached = self._cache.get(key)
        if source is None:
            if cached is not None:
                return cached
            from flag_cleanup import mock_stubs

            try:
                # Byte-exact, as the wrapper path's other readers are.
                source = mock_stubs._read_exact(key)
            except (OSError, UnicodeDecodeError):
                return None
        if cached is not None and cached.source == source:
            return cached
        root = self._trees.get((key, source)) if self._trees is not None else None
        if root is None:
            root = parse(source, key)
            if self._trees is not None:
                self._trees[(key, source)] = root
        made = File(key, source, root, _imports_of(root, key, self.repo_dir))
        self._cache[key] = made
        return made

    def tree(self, path: str, source: str) -> Node:
        """The parse tree of ``source`` at ``path``, without the imports a
        :class:`File` resolves (each a lookup on disk): for a reader that
        needs the syntax alone."""
        key = _resolved(path)
        cached = self._cache.get(key)
        if cached is not None and cached.source == source:
            return cached.root
        root = self._trees.get((key, source)) if self._trees is not None else None
        if root is None:
            root = parse(source, key)
            if self._trees is not None:
                self._trees[(key, source)] = root
        return root

    def class_named(self, name: str, file: File) -> TypeRef | None:
        """The class ``name`` means in ``file``: one declared at its top, or a
        named import of one declared at the top of the module it resolves to."""
        if file.binding(name) is None:
            return None
        if len(top_declarations(file.root, _CLASSES, name)) == 1:
            return TypeRef(file.path, name)
        imported = file.import_of(name)
        if imported is None or imported.module is None or imported.imported in (None, "default", "="):
            return None
        if _via_require(file.binding(name)):
            return None
        module = self.file(imported.module)
        if (
            module is None
            or len(top_declarations(module.root, _CLASSES, imported.imported)) != 1
            or not _exports_directly(module.root, imported.imported)
        ):
            return None
        return TypeRef(module.path, imported.imported)

    def _namespace(self, node: Node | None, file: File) -> File | None:
        """The module a namespace import or ``const ns = require()`` binds."""
        if node is None or node.type != "identifier":
            return None
        imported = file.import_of(text(node))
        if imported is None or imported.imported is not None or imported.module is None or not imported.top:
            return None
        if _via_require(file.binding(text(node))):
            return None
        return self.file(imported.module)

    def _class_in(self, module: File | None, name: str, static: bool = False) -> TypeRef | None:
        if module is None or len(top_declarations(module.root, _CLASSES, name)) != 1:
            return None
        if not _exports_directly(module.root, name):
            return None
        return TypeRef(module.path, name, static)

    def annotated(self, annotation: Node | None, file: File) -> TypeRef | None:
        """The class a type annotation names exactly: ``C`` or ``ns.C``."""
        if annotation is None or annotation.type != "type_annotation":
            return None
        written = next((c for c in annotation.named_children if c.type != "comment"), None)
        if written is None:
            return None
        if written.type == "type_identifier":
            return self.class_named(text(written), file)
        if written.type == "nested_type_identifier":
            name = written.child_by_field_name("name")
            module = self._namespace(written.child_by_field_name("module"), file)
            return None if name is None else self._class_in(module, text(name))
        return None

    def constructed(self, value: Node | None, file: File) -> TypeRef | None:
        """The class a ``new C(...)`` or ``new ns.C(...)`` makes."""
        if value is None or value.type != "new_expression":
            return None
        if value.child_by_field_name("type_arguments") is not None:
            return None
        made = value.child_by_field_name("constructor")
        if made is None:
            return None
        if made.type == "identifier":
            return self.class_named(text(made), file)
        if made.type == "member_expression":
            name = made.child_by_field_name("property")
            module = self._namespace(made.child_by_field_name("object"), file)
            return None if name is None else self._class_in(module, text(name))
        return None

    def _function_named(self, name: str, file: File) -> tuple[File, Node] | None:
        """The top-level function declaration ``name`` means in ``file``: one
        of its own, or a named import of one that its module declares at the
        top and exports directly."""
        bound = file.binding(name)
        if bound is None:
            return None
        parent = bound.parent
        if parent is not None and parent.type == "function_declaration" and parent.child_by_field_name("name") == bound:
            return (file, parent) if top_level(parent) else None
        imported = file.import_of(name)
        if (
            imported is None
            or imported.module is None
            or imported.type_only
            or not imported.top
            or imported.imported in (None, "default", "=")
            or _via_require(bound)
        ):
            return None
        module = self.file(imported.module)
        if module is None or module.binding(imported.imported) is None or not _exports_directly(module.root, imported.imported):
            return None
        function = _top_function(module.root, imported.imported)
        if function is None or module.binding(imported.imported) != function.child_by_field_name("name"):
            return None
        return module, function

    def made(self, value: Node | None, file: File) -> TypeRef | None:
        """The objects ``F(...)`` makes, when ``F`` is a factory function
        (:func:`factory_object`): each call returns a fresh object literal,
        whose members are the factory's."""
        if value is None or value.type != "call_expression":
            return None
        if value.child_by_field_name("type_arguments") is not None or any(c.type == "?." for c in value.children):
            return None
        function = value.child_by_field_name("function")
        if function is None or function.type != "identifier":
            return None
        found = self._function_named(text(function), file)
        if found is None or factory_object(found[1]) is None:
            return None
        module, declaration = found
        name = declaration.child_by_field_name("name")
        return None if name is None else TypeRef(module.path, factory_owner(text(name)))

    def _held(self, module: File, name: str) -> TypeRef | None:
        """What a top-level ``const name = F(...)`` of ``module`` holds, the
        file's one binding of the name."""
        declarator = top_value(module.root, name)
        if declarator is None or module.binding(name) != declarator.child_by_field_name("name"):
            return None
        return self.made(declarator.child_by_field_name("value"), module)

    def getter_call(self, call: Node, file: File) -> TypeRef | None:
        """What ``g()`` returns when ``g`` is a top-level function of no
        parameters whose whole body is ``return x;``, ``x`` being a top-level
        ``const`` of ``g``'s own module that a factory call initialises.
        Every call then returns that one object, and evaluating it does
        nothing else."""
        if call.type != "call_expression" or call.child_by_field_name("type_arguments") is not None:
            return None
        if any(c.type == "?." for c in call.children):
            return None
        arguments = call.child_by_field_name("arguments")
        if arguments is None or arguments.type != "arguments" or any(c.type != "comment" for c in arguments.named_children):
            return None
        function = call.child_by_field_name("function")
        if function is None or function.type != "identifier":
            return None
        found = self._function_named(text(function), file)
        if found is None:
            return None
        return self._getter_type(*found)

    def getter_type(self, module: File, name: str) -> TypeRef | None:
        """What the exported getter ``name`` of ``module`` returns, as
        :meth:`getter_call` proves it for a call spelled ``name()``."""
        getter = _top_function(module.root, name)
        if (
            getter is None
            or module.binding(name) != getter.child_by_field_name("name")
            or not _exports_directly(module.root, name)
        ):
            return None
        return self._getter_type(module, getter)

    def _getter_type(self, module: File, getter: Node) -> TypeRef | None:
        parameters = getter.child_by_field_name("parameters")
        if parameters is None or any(c.type != "comment" for c in parameters.named_children):
            return None
        returned = _returned(getter)
        if returned is None:
            return None
        if returned.type == "identifier":
            return self._held(module, text(returned))
        return self._fallback(module, returned)

    def _fallback(self, module: File, returned: Node) -> TypeRef | None:
        """``x ?? c`` (or ``x || c``) where ``x`` is the module's reassigned
        ``let`` (:meth:`held_let`) and ``c`` a ``const`` a factory call
        initialises, both made by the same factory: every value the getter
        can return is that factory's object."""
        if returned.type != "binary_expression":
            return None
        operator = returned.child_by_field_name("operator")
        left, right = returned.child_by_field_name("left"), returned.child_by_field_name("right")
        if operator is None or text(operator) not in ("??", "||"):
            return None
        if left is None or right is None or left.type != "identifier" or right.type != "identifier":
            return None
        fallback = self._held(module, text(right))
        held = self.held_let(module, text(left))
        return fallback if fallback is not None and held is not None and held[0] == fallback else None

    def held_let(self, module: File, name: str) -> tuple[TypeRef, list[Node]] | None:
        """What a module-level ``let name`` holds besides ``undefined``, and the
        factory calls assigned to it, when the variable is private to the
        file and every value it can take is a call of one factory.

        Not exported; declared once at the top, with no initialiser or a
        factory call; and every other spelling of the name in the file is
        ``name = F(...)`` (the same factory) or the left operand of a
        ``??``/``||`` in a ``return``. A compound assignment, an update, a
        destructuring write, a read that hands the value on, or a shadowing
        binding is none of these, so the variable is not followed."""
        declarators = []
        for node in _top_nodes(module.root):
            if node is None or node.type != "lexical_declaration" or not any(c.type == "let" for c in node.children):
                continue
            declarators += [
                d
                for d in node.named_children
                if d.type == "variable_declarator"
                and (n := d.child_by_field_name("name")) is not None
                and n.type == "identifier"
                and text(n) == name
            ]
        if len(declarators) != 1:
            return None
        if _exports_directly(module.root, name):
            return None
        declarator = declarators[0]
        calls: list[Node] = []
        targets = {declarator.child_by_field_name("name").start_byte}
        reads: list[Node] = []
        kinds: set[TypeRef | None] = set()
        initial = declarator.child_by_field_name("value")
        if initial is not None and not _nothing(initial):
            kinds.add(self.made(initial, module))
            calls.append(initial)
        stack = [module.root]
        while stack:
            node = stack.pop()
            stack.extend(node.children)
            if text(node) != name or node.type not in (
                "identifier",
                "shorthand_property_identifier",
                "shorthand_property_identifier_pattern",
                "property_identifier",
            ):
                continue
            parent = node.parent
            if node.type == "property_identifier":
                continue  # `o.name`: another object's member
            if parent == declarator and declarator.child_by_field_name("name") == node:
                continue
            if node.type != "identifier" or parent is None:
                return None
            if parent.type == "assignment_expression" and parent.child_by_field_name("left") == node:
                value = parent.child_by_field_name("right")
                if parent.parent is None or parent.parent.type != "expression_statement":
                    return None  # the assignment's value is used
                targets.add(node.start_byte)
                if _nothing(value):
                    continue  # `x = undefined`: the getter's fallback answers
                kinds.add(self.made(value, module))
                calls.append(value)
                continue
            if _tested_only(node):
                continue
            if (
                parent.type == "binary_expression"
                and parent.child_by_field_name("left") == node
                and (op := parent.child_by_field_name("operator")) is not None
                and text(op) in ("??", "||")
                and parent.parent is not None
                and parent.parent.type == "return_statement"
            ):
                reads.append(parent)
                continue
            return None
        if len(kinds) != 1 or None in kinds:
            return None
        # The `??` reads hand the value on, so each must be a getter the
        # escape scan follows: a top-level function of no parameters whose
        # whole body is `return x ?? c`, `c` a const the same factory made.
        for read in reads:
            right = read.child_by_field_name("right")
            function = read.parent.parent.parent if read.parent is not None and read.parent.parent is not None else None
            parameters = None if function is None else function.child_by_field_name("parameters")
            if (
                right is None
                or right.type != "identifier"
                or function is None
                or function.type != "function_declaration"
                or not top_level(function)
                or _returned(function) != read
                or parameters is None
                or any(c.type != "comment" for c in parameters.named_children)
                or self._held(module, text(right)) != next(iter(kinds))
            ):
                return None
        # Every binding of the name in the file is the declaration or one of
        # those assignments: no parameter, local or import shadows it.
        if {b.start_byte for b in bindings(module.root, name)} != targets:
            return None
        return next(iter(kinds)), calls

    def _exported(self, module: File, name: str) -> TypeRef | None:
        """``name`` at the top of ``module``: the class itself, the object a
        ``const name = { ... }`` holds, or the instance a ``const name = new
        C()`` holds."""
        if module.binding(name) is None or not _exports_directly(module.root, name):
            return None
        if len(top_declarations(module.root, _CLASSES, name)) == 1:
            return TypeRef(module.path, name, static=True)
        declarator = top_value(module.root, name)
        if declarator is None:
            return None
        if holds_object_literal(declarator):
            return TypeRef(module.path, name, static=True)
        held = self._held(module, name)
        if held is not None:
            return held
        made = self.constructed(declarator.child_by_field_name("value"), module)
        written = declarator.child_by_field_name("type")
        if written is not None and self.annotated(written, module) != made:
            return None
        return made

    def _identifier_type(self, node: Node, file: File) -> TypeRef | None:
        name = text(node)
        # The binding this use means: the file's one, or the `const` of the
        # block around it when nothing else in that block binds the name (two
        # tests may each declare their own `flags`).
        bound = file.binding_of(node)
        parent = None if bound is None else bound.parent
        if parent is None:
            return None
        if parent.type == "class_declaration" and parent.child_by_field_name("name") == bound and top_level(parent):
            return TypeRef(file.path, name, static=True)
        if parent.type == "required_parameter" and parent.child_by_field_name("pattern") == bound:
            return self.annotated(parent.child_by_field_name("type"), file)
        if parent.type == "variable_declarator" and parent.child_by_field_name("name") == bound:
            if holds_object_literal(parent):
                return TypeRef(file.path, name, static=True)
            declaration = parent.parent
            if declaration is not None and declaration.type == "lexical_declaration" and any(
                c.type == "const" for c in declaration.children
            ):
                held = self.made(parent.child_by_field_name("value"), file)
                if held is not None:
                    return held
            made = self.constructed(parent.child_by_field_name("value"), file)
            written = parent.child_by_field_name("type")
            if written is None:
                return made
            declared = self.annotated(written, file)
            return declared if made is None or made == declared else None
        imported = file.import_of(name)
        if (
            imported is None
            or imported.module is None
            or imported.type_only
            or not imported.top
            or imported.imported in (None, "default", "=")
            or _via_require(bound)
        ):
            return None
        module = self.file(imported.module)
        return None if module is None else self._exported(module, imported.imported)

    def _this_class(self, node: Node, file: File) -> TypeRef | None:
        """The class an instance ``this`` is, seen only through arrows."""
        current = node.parent
        while current is not None:
            if current.type in ("method_definition", "public_field_definition"):
                inside = current.child_by_field_name("body" if current.type == "method_definition" else "value")
                if inside is None or not (inside.start_byte <= node.start_byte and node.end_byte <= inside.end_byte):
                    return None
                body = current.parent
                if body is None or body.type != "class_body" or any(c.type == "static" for c in current.children):
                    return None
                owner = body.parent
                if owner is None or owner.type != "class_declaration" or not top_level(owner):
                    return None
                name = owner.child_by_field_name("name")
                return None if name is None else TypeRef(file.path, text(name))
            if current.type in _THIS_BARRIERS:
                return None
            current = current.parent
        return None

    def static_type(self, node: Node, file: File) -> TypeRef | None:
        """The class a receiver expression holds, read off what is written."""
        if node.type == "this":
            return self._this_class(node, file)
        if node.type == "identifier":
            return self._identifier_type(node, file)
        if node.type == "call_expression":
            return self.getter_call(node, file)
        if node.type != "member_expression" or node.child_by_field_name("optional_chain") is not None:
            return None
        obj = node.child_by_field_name("object")
        prop = node.child_by_field_name("property")
        if obj is None or prop is None or prop.type != "property_identifier":
            return None
        module = self._namespace(obj, file)
        if module is not None:
            return self._exported(module, text(prop))
        owner = self.static_type(obj, file)
        if owner is None or owner.static:
            return None
        return self.field_type(owner, text(prop))

    def field_type(self, owner: TypeRef, name: str) -> TypeRef | None:
        """The class of field ``name`` of ``owner``, from the one place it is
        declared: a field (typed, or initialized with ``new``), a constructor
        parameter property, or, in JavaScript only, the constructor's
        ``this.name = new C()``. Any other assignment to ``this.name``, a
        member of the same name, or two declarations, and it has none."""
        module = self.file(owner.path)
        classes = [] if module is None else top_declarations(module.root, _CLASSES, owner.name)
        if len(classes) != 1:
            return None
        body = classes[0].child_by_field_name("body")
        if body is None:
            return None
        sources: list[TypeRef | None] = []
        constructor: Node | None = None
        for member in body.named_children:
            declared = member.child_by_field_name("name")
            if declared is None:
                continue
            if member.type == "public_field_definition" and text(declared) == name:
                if any(c.type == "static" for c in member.children):
                    continue
                if any(c.type == "?" for c in member.children):
                    sources.append(None)
                    continue
                written = member.child_by_field_name("type")
                sources.append(
                    self.annotated(written, module)
                    if written is not None
                    else self.constructed(member.child_by_field_name("value"), module)
                )
            elif member.type == "method_definition" and text(declared) == name:
                return None
            elif member.type == "method_definition" and text(declared) == "constructor":
                constructor = member
                params = member.child_by_field_name("parameters")
                for p in [] if params is None else params.named_children:
                    if p.type not in ("required_parameter", "optional_parameter"):
                        continue
                    if not any(c.type in _PARAMETER_PROPERTY for c in p.children):
                        continue
                    pattern = p.child_by_field_name("pattern")
                    if pattern is not None and text(pattern) == name:
                        sources.append(
                            self.annotated(p.child_by_field_name("type"), module)
                            if p.type == "required_parameter"
                            else None
                        )
        assignments = _this_assignments(body, name)
        if grammar(module.path) == "js" and constructor is not None:
            assigned = _constructor_assignment(constructor, name)
            if assigned is not None:
                assignments = [a for a in assignments if a != assigned]
                sources.append(self.constructed(assigned.child_by_field_name("right"), module))
        if assignments or len(sources) != 1:
            return None
        return sources[0]
