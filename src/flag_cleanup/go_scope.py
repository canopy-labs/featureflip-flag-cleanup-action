"""Go's lexical scopes and static types, as far as a keyless-wrapper proof
needs them (see :mod:`flag_cleanup.wrapper_go`).

Two questions, both answered from what the source spells, with no type
inference:

* :func:`local_binding` -- does a block, a signature or a statement header
  between a use and the file bind this name? Go resolves a name to the
  innermost such scope, so a name none of them binds is the package's (or,
  for a qualifier, an import's).
* :meth:`Packages.static_type` -- the named type of a receiver expression,
  when the file spells it: a parameter's written type, ``var x T``,
  ``x := &T{}``, ``T{}`` or ``new(T)``, a package-level variable of one of
  those forms, or a struct field's declared type, one ``.field`` at a time.

Anything else answers "unknown", and the caller refuses. A name bound twice
in one scope is unknown too: Go's ``:=`` may redeclare, and which
declaration a use sees is not guessed at.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path

from tree_sitter import Node

from flag_cleanup import cross_file_keys, go_module, syntax

_FUNCTIONS = ("function_declaration", "method_declaration", "func_literal")
#: Statements whose header can declare names visible in their body.
_HEADERS = ("if_statement", "for_statement", "expression_switch_statement", "type_switch_statement")


def _text(node: Node) -> str:
    return node.text.decode("utf-8", "replace")


def _within(node: Node, outer: Node) -> bool:
    return outer.start_byte <= node.start_byte and node.end_byte <= outer.end_byte


@dataclass(frozen=True, eq=False)
class Binding:
    """What a declaration says about a name: its written type, or the value
    it was initialized with. Neither: bound, but not readable here."""

    type: Node | None = None
    value: Node | None = None

    @property
    def opaque(self) -> bool:
        return self.type is None and self.value is None


OPAQUE = Binding()


def _specs(declaration: Node, kind: str) -> list[Node]:
    """The ``kind`` specs of a declaration, parenthesised or not."""
    found: list[Node] = []
    for child in declaration.named_children:
        if child.type == kind:
            found.append(child)
        elif child.type.endswith("_spec_list"):
            found += [c for c in child.named_children if c.type == kind]
    return found


def _identifiers(node: Node | None) -> list[Node]:
    return [] if node is None else [c for c in node.named_children if c.type == "identifier"]


def _paired(names: list[Node], values: Node | None) -> list[tuple[Node, Binding]]:
    """Each name with its own value; every name opaque when the counts differ
    (``x, err := f()``)."""
    items = [] if values is None else [c for c in values.named_children if c.type != "comment"]
    if len(items) != len(names):
        return [(n, OPAQUE) for n in names]
    return [(n, Binding(value=v)) for n, v in zip(names, items)]


def var_spec_sites(spec: Node) -> list[tuple[Node, Binding]]:
    names = [n for n in spec.children_by_field_name("name") if n.type == "identifier"]
    written = spec.child_by_field_name("type")
    if written is not None:
        return [(n, Binding(type=written)) for n in names]
    return _paired(names, spec.child_by_field_name("value"))


def _statement_sites(statement: Node) -> list[tuple[Node, Binding]]:
    """The names a statement declares for the statements after it."""
    kind = statement.type
    if kind == "labeled_statement":
        inner = [c for c in statement.named_children if c.type != "label_name"]
        return _statement_sites(inner[0]) if inner else []
    if kind == "short_var_declaration":
        return _paired(_identifiers(statement.child_by_field_name("left")), statement.child_by_field_name("right"))
    if kind == "var_declaration":
        return [site for spec in _specs(statement, "var_spec") for site in var_spec_sites(spec)]
    if kind == "const_declaration":
        return [(n, OPAQUE) for spec in _specs(statement, "const_spec") for n in spec.children_by_field_name("name")]
    if kind == "type_declaration":
        specs = _specs(statement, "type_spec") + _specs(statement, "type_alias")
        return [(n, OPAQUE) for spec in specs for n in spec.children_by_field_name("name")]
    if kind == "receive_statement" and any(c.type == ":=" for c in statement.children):
        return [(n, OPAQUE) for n in _identifiers(statement.child_by_field_name("left"))]
    return []


#: What Go calls a block: a statement list (a `{ … }` or a clause's statements) and
#: the implicit block of each statement that has a header.
_BLOCKS = (
    "statement_list",
    "if_statement",
    "for_statement",
    "expression_switch_statement",
    "type_switch_statement",
    "select_statement",
)


def block_of(node: Node) -> Node | None:
    """The nearest enclosing Go block of ``node``: a statement list, or the
    implicit block of an ``if``, ``for``, ``switch``, type switch or ``select``
    statement, which holds its header. Everything else on the way up (a label, an
    expression, a statement) is climbed through. ``None`` at file level."""
    scope = node.parent
    while scope is not None and scope.type not in _BLOCKS:
        scope = scope.parent
    return scope


def _defined_by_short_var(name: Node) -> bool:
    """Whether ``name`` is on the left of a ``:=``."""
    holder = name.parent.parent if name.parent is not None and name.parent.type == "expression_list" else None
    return (
        holder is not None
        and holder.type == "short_var_declaration"
        and holder.child_by_field_name("left") == name.parent
    )


def clause_names(block: Node) -> set[str]:
    """The names declared in the block ``block`` BY the header of the clause it is
    the statement list of: a ``select`` clause's ``case v := <-ch:`` and a type
    switch's alias, each declared once per clause, in the clause's own block. A
    ``:=`` directly in that block (a label in front does not matter) that names one
    of them again assigns it; only a ``:=`` in a nested block declares another."""
    clause = block.parent
    if clause is None:
        return set()
    if clause.type == "communication_case":
        communication = clause.child_by_field_name("communication")
        return set() if communication is None else {_text(n) for n, _ in _statement_sites(communication)}
    switch = clause.parent
    if clause.type in ("type_case", "default_case") and switch is not None and switch.type == "type_switch_statement":
        return {_text(n) for n in _identifiers(switch.child_by_field_name("alias"))}
    return set()


def _type_parameter_sites(function: Node) -> list[tuple[Node, Binding]]:
    """A generic function's type parameters, and the ones a method names in
    its receiver's type arguments: each shadows a function of its name."""
    found: list[tuple[Node, Binding]] = []
    declared = function.child_by_field_name("type_parameters")
    if declared is not None:
        for parameter in declared.named_children:
            found += [(n, OPAQUE) for n in parameter.children_by_field_name("name")]
    receiver = function.child_by_field_name("receiver")
    for node in [] if receiver is None else cross_file_keys.walk(receiver):
        arguments = node.child_by_field_name("type_arguments") if node.type == "generic_type" else None
        for element in [] if arguments is None else arguments.named_children:
            found += [(n, OPAQUE) for n in element.named_children if n.type == "type_identifier"]
    return found


def _parameter_sites(function: Node) -> list[tuple[Node, Binding]]:
    """Receiver, parameters, named results and type parameters: visible in
    the body only."""
    found = _type_parameter_sites(function)
    for field_name in ("receiver", "parameters", "result"):
        holder = function.child_by_field_name(field_name)
        if holder is None or holder.type != "parameter_list":
            continue
        for parameter in holder.named_children:
            if parameter.type == "parameter_declaration":
                binding = Binding(type=parameter.child_by_field_name("type"))
            elif parameter.type == "variadic_parameter_declaration":
                binding = OPAQUE
            else:
                continue
            found += [(n, binding) for n in parameter.children_by_field_name("name")]
    return found


def _sites_in(scope: Node, child: Node, use: Node) -> list[tuple[Node, Binding]]:
    """What ``scope`` binds for a use reached through its child ``child``."""
    if scope.type in _FUNCTIONS:
        return _parameter_sites(scope) if child == scope.child_by_field_name("body") else []
    if scope.type == "statement_list":
        # A declaration is visible after it ENDS: in `x := x` the right side
        # is the outer `x`. A `:=` that names the clause's own header variable
        # declares nothing by that name: it assigns it.
        reused = clause_names(scope)
        return [
            site
            for statement in scope.named_children
            if statement.end_byte <= use.start_byte
            for site in _statement_sites(statement)
            if not (_text(site[0]) in reused and _defined_by_short_var(site[0]))
        ]
    if scope.type == "communication_case":
        communication = scope.child_by_field_name("communication")
        return _statement_sites(communication) if communication is not None and child != communication else []
    if scope.type in _HEADERS:
        found: list[tuple[Node, Binding]] = []
        initializer = scope.child_by_field_name("initializer")
        if initializer is not None and child != initializer:
            found += _statement_sites(initializer)
        if scope.type == "type_switch_statement" and child.type in ("type_case", "default_case"):
            found += [(n, OPAQUE) for n in _identifiers(scope.child_by_field_name("alias"))]
        if scope.type == "for_statement":
            for clause in scope.named_children:
                if clause.type == "for_clause":
                    inner = clause.child_by_field_name("initializer")
                    if inner is not None and not _within(use, inner):
                        found += _statement_sites(inner)
                elif clause.type == "range_clause" and child != clause and any(c.type == ":=" for c in clause.children):
                    found += [(n, OPAQUE) for n in _identifiers(clause.child_by_field_name("left"))]
        return found
    return []


def local_binders(use: Node, name: str) -> list[Node]:
    """The name tokens of the innermost local declarations of ``name``
    visible at ``use``: one for a name bound once, none when no scope between
    ``use`` and the file binds it."""
    child, scope = use, use.parent
    while scope is not None and scope.type != "source_file":
        hits = [node for node, _ in _sites_in(scope, child, use) if _text(node) == name]
        if hits:
            return hits
        child, scope = scope, scope.parent
    return []


def local_binding(use: Node, name: str) -> Binding | None:
    """The innermost local binding of ``name`` visible at ``use``.

    ``None`` when no scope between ``use`` and the file binds it, so the name
    is the package's or an import's. Two bindings in the scope that binds it
    are :data:`OPAQUE`.
    """
    child, scope = use, use.parent
    while scope is not None and scope.type != "source_file":
        hits = [binding for node, binding in _sites_in(scope, child, use) if _text(node) == name]
        if hits:
            return hits[0] if len(hits) == 1 else OPAQUE
        child, scope = scope, scope.parent
    return None


# --- Packages, imports and static types -----------------------------------------


@dataclass(frozen=True)
class TypeRef:
    """A named type: the package that declares it, and its name."""

    directory: Path
    clause: str
    name: str


@dataclass(frozen=True)
class Import:
    path: str
    #: The name written before the path; ``None`` when there is none.
    alias: str | None
    directory: Path
    clause: str


@dataclass
class File:
    path: Path
    root: Node
    directory: Path
    clause: str | None
    module: go_module.Module | None
    #: The source ``root`` was parsed from, for byte offsets into it.
    source: str = ""


def import_specs(root: Node) -> list[Node]:
    return [
        spec
        for declaration in root.named_children
        if declaration.type == "import_declaration"
        for spec in _specs(declaration, "import_spec")
    ]


def _embedded_name(written: Node) -> str | None:
    """The field name an embedded type gives: ``Flags`` for ``Flags``,
    ``*Flags`` or ``*ff.Flags``."""
    if written.type == "type_identifier":
        return _text(written)
    if written.type == "qualified_type":
        name = written.child_by_field_name("name")
        return None if name is None else _text(name)
    return None


class Packages:
    """Parsed Go files, by path and by package, for one wrapper's proof.

    ``stop`` is the checkout root: no ``go.mod`` above it is read.
    """

    def __init__(self, stop: Path) -> None:
        self.stop = stop.resolve()
        self._files: dict[Path, File | None] = {}

    def file(self, path: Path, source: str | None = None) -> File | None:
        path = path.resolve()
        if path not in self._files:
            if source is None:
                from flag_cleanup import mock_stubs

                try:
                    # Byte-exact, as the wrapper path's other readers are.
                    source = mock_stubs._read_exact(str(path))
                except (OSError, UnicodeDecodeError):
                    source = None
            self._files[path] = None if source is None else self._parse(path, source)
        return self._files[path]

    def _parse(self, path: Path, source: str) -> File:
        root = syntax._parse(source, "go")
        return File(
            path, root, path.parent, go_module.package_clause(root), go_module.module_of(path.parent, self.stop), source
        )

    def package(self, directory: Path, clause: str) -> list[File]:
        """Every file of the package: ``directory``'s Go files with ``clause``,
        test files of the same package included."""
        found: list[File] = []
        for path in sorted(directory.glob("*.go")):
            file = self.file(path)
            if file is not None and file.clause == clause:
                found.append(file)
        return found

    def _clause_of(self, directory: Path) -> str | None:
        """The clause an import of ``directory`` binds: its non-test files'."""
        clauses = {
            file.clause
            for path in sorted(directory.glob("*.go"))
            if not path.name.endswith("_test.go") and (file := self.file(path)) is not None
        }
        return next(iter(clauses)) if len(clauses) == 1 and None not in clauses else None

    def imported(self, file: File, name: str) -> Import | None:
        """The import that binds ``name`` in ``file``, when it is a package of
        this checkout: of ``file``'s own module, or of another module that
        :func:`go_module.resolve` proves every build reads from here.

        An unaliased import binds its package clause. A compiling file has one
        import per bound name, so a match here is the only one. An import that
        does not resolve never matches, even when it binds ``name``.
        """
        if file.module is None:
            return None
        for spec in import_specs(file.root):
            path_node = spec.child_by_field_name("path")
            if path_node is None:
                continue
            alias_node = spec.child_by_field_name("name")
            alias = None if alias_node is None else _text(alias_node)
            if alias in (".", "_"):
                continue
            path = _text(path_node).strip('"`')
            directory = go_module.resolve(path, file.module, self.stop)
            if directory is None:
                continue
            clause = self._clause_of(directory)
            if clause is not None and (alias or clause) == name:
                return Import(path, alias, directory, clause)
        return None

    def resolve_type(self, node: Node, file: File) -> TypeRef | None:
        """The named type a written type means: ``T``, ``*T``, ``pkg.T`` or
        ``*pkg.T``. A local ``type T`` in scope, or ``pkg`` bound locally,
        means something else."""
        if node.type == "pointer_type":
            inner = node.named_children
            if len(inner) != 1:
                return None
            node = inner[0]
        if node.type in ("type_identifier", "identifier"):
            name = _text(node)
            if file.clause is None or local_binding(node, name) is not None:
                return None
            return TypeRef(file.directory, file.clause, name)
        if node.type in ("qualified_type", "selector_expression"):
            package = node.child_by_field_name("package") or node.child_by_field_name("operand")
            name = node.child_by_field_name("name") or node.child_by_field_name("field")
            if package is None or name is None or package.type not in ("package_identifier", "identifier"):
                return None
            if local_binding(node, _text(package)) is not None:
                return None
            imported = self.imported(file, _text(package))
            return None if imported is None else TypeRef(imported.directory, imported.clause, _text(name))
        return None

    def static_type(self, expression: Node, file: File, depth: int = 0) -> TypeRef | None:
        """The named type of an identifier or a ``.field`` chain on one."""
        if depth > 8:
            return None
        if expression.type == "identifier":
            name = _text(expression)
            bound = local_binding(expression, name)
            if bound is None:
                return None if file.clause is None else self.package_var(file.directory, file.clause, name)
            return self._binding_type(bound, file)
        if expression.type != "selector_expression":
            return None
        operand = expression.child_by_field_name("operand")
        field_node = expression.child_by_field_name("field")
        if operand is None or field_node is None or field_node.type != "field_identifier":
            return None
        if operand.type == "identifier" and local_binding(operand, _text(operand)) is None:
            imported = self.imported(file, _text(operand))
            if imported is not None:
                return self.package_var(imported.directory, imported.clause, _text(field_node))
        inner = self.static_type(operand, file, depth + 1)
        return None if inner is None else self.field_type(inner, _text(field_node))

    def _binding_type(self, binding: Binding, file: File) -> TypeRef | None:
        if binding.type is not None:
            return self.resolve_type(binding.type, file)
        if binding.value is not None:
            return self._value_type(binding.value, file)
        return None

    def _value_type(self, value: Node, file: File) -> TypeRef | None:
        """``T{...}``, ``&T{...}`` or ``new(T)``; nothing else is read."""
        if value.type == "unary_expression":
            operator = value.child_by_field_name("operator")
            operand = value.child_by_field_name("operand")
            if operator is None or _text(operator) != "&" or operand is None or operand.type != "composite_literal":
                return None
            value = operand
        if value.type == "composite_literal":
            written = value.child_by_field_name("type")
            return None if written is None else self.resolve_type(written, file)
        if value.type == "call_expression":
            function = value.child_by_field_name("function")
            arguments = value.child_by_field_name("arguments")
            if function is None or function.type != "identifier" or _text(function) != "new" or arguments is None:
                return None
            if local_binding(function, "new") is not None or (
                file.clause is not None and self._declares(file.directory, file.clause, "new")
            ):
                return None
            items = [c for c in arguments.named_children if c.type != "comment"]
            return self.resolve_type(items[0], file) if len(items) == 1 else None
        return None

    def declares(self, directory: Path, clause: str, name: str) -> bool:
        """Whether the package declares ``name`` as a function, ``var``,
        ``const`` or type at package level."""
        return self._declares(directory, clause, name)

    def _declares(self, directory: Path, clause: str, name: str) -> bool:
        """Whether the package declares ``name`` at package level."""
        for file in self.package(directory, clause):
            for declaration in file.root.named_children:
                if declaration.type == "function_declaration":
                    found = declaration.child_by_field_name("name")
                    if found is not None and _text(found) == name:
                        return True
                elif declaration.type in ("var_declaration", "const_declaration", "type_declaration"):
                    if any(_text(n) == name for n, _ in _statement_sites(declaration)):
                        return True
        return False

    def package_var(self, directory: Path, clause: str, name: str) -> TypeRef | None:
        """The type of a package-level ``var`` declared exactly once."""
        site = self.package_var_binding(directory, clause, name)
        return None if site is None else self._binding_type(site[1], site[0])

    def package_var_binding(self, directory: Path, clause: str, name: str) -> tuple[File, Binding] | None:
        """What the one declaration of a package-level ``var`` says, and its
        file; ``None`` unless declared exactly once, with a type or value."""
        sites: list[tuple[File, Binding]] = []
        for file in self.package(directory, clause):
            for declaration in file.root.named_children:
                if declaration.type != "var_declaration":
                    continue
                for spec in _specs(declaration, "var_spec"):
                    sites += [(file, b) for n, b in var_spec_sites(spec) if _text(n) == name]
        if len(sites) != 1 or sites[0][1].opaque:
            return None
        return sites[0]

    def _struct(self, owner: TypeRef) -> tuple[File, Node] | None:
        """The one non-generic ``struct`` type declaration of ``owner``, and
        its file; ``None`` when there is not exactly one, or it is not one."""
        specs = [
            (file, spec)
            for file in self.package(owner.directory, owner.clause)
            for declaration in file.root.named_children
            if declaration.type == "type_declaration"
            for spec in _specs(declaration, "type_spec")
            if (n := spec.child_by_field_name("name")) is not None and _text(n) == owner.name
        ]
        if len(specs) != 1:
            return None
        file, spec = specs[0]
        body = spec.child_by_field_name("type")
        if spec.child_by_field_name("type_parameters") is not None or body is None or body.type != "struct_type":
            return None
        return file, body

    def is_struct(self, owner: TypeRef) -> bool:
        """Whether ``owner`` is declared, once, as a non-generic struct."""
        return self._struct(owner) is not None

    def field_type(self, owner: TypeRef, name: str) -> TypeRef | None:
        """The type of field ``name`` declared directly in struct ``owner``
        (an embedded field by its type name); never a promoted one."""
        written = self.field_written(owner, name)
        return None if written is None else self.resolve_type(written[1], written[0])

    def field_written(self, owner: TypeRef, name: str) -> tuple[File, Node] | None:
        """The written type of field ``name`` of struct ``owner``, as
        :meth:`field_type` finds it, and the struct's file."""
        found = self._struct(owner)
        if found is None:
            return None
        file, body = found
        fields = next((c for c in body.named_children if c.type == "field_declaration_list"), None)
        hits: list[Node | None] = []
        for declaration in [] if fields is None else fields.named_children:
            if declaration.type != "field_declaration":
                continue
            written = declaration.child_by_field_name("type")
            names = declaration.children_by_field_name("name")
            if names:
                if any(_text(n) == name for n in names):
                    hits.append(written)
            elif written is not None and _embedded_name(written) == name:
                hits.append(written)
        if len(hits) != 1 or hits[0] is None:
            return None
        return file, hits[0]


# --- the key proof's Go profile (see :mod:`flag_cleanup.key_proof`) -----------------

#: Written types a receiver of a read cannot have: strings, collections, patterns and
#: the packages that test strings.
_STRING_PACKAGES = frozenset({"strings", "regexp", "bytes", "unicode", "utf8", "strconv", "sort", "slices", "maps", "path", "filepath"})
_NUMERIC = frozenset(
    {"bool", "int", "int8", "int16", "int32", "int64", "uint", "uint8", "uint16", "uint32", "uint64", "uintptr",
     "float32", "float64", "complex64", "complex128", "byte", "rune", "error"}
)
_GO_LITERALS = frozenset({"true", "false", "nil", "int_literal", "float_literal", "imaginary_literal"})


class KeyProfile:
    """Go's answers for :func:`flag_cleanup.key_proof.key_refusal`.

    Test code is a ``_test.go`` file or one under ``testdata/``, which Go never
    compiles into a program. A method in any other file is test-only when its
    receiver type is named nowhere but in test code and its own file
    (:meth:`test_only`): no production code can make a value of it, so no
    production call can run it. Names, directories and generated-code markers
    decide nothing: Go compiles every such file into the package.
    """

    language = "go"

    def __init__(self, repo_dir: str) -> None:
        from flag_cleanup import source_index

        self.repo_dir = repo_dir
        self.packages = Packages(Path(source_index.checkout_root(repo_dir)))
        self._declared: dict[str, tuple[list, str | None]] = {}
        self._tests: dict[str, bool] = {}
        self._test_types: dict[str, bool] = {}
        #: The production files' text, read once (the profile lives for one content digest).
        self._production_texts: list[tuple[str, str | None]] | None = None
        self._values: dict[str, list[tuple[str, int]]] = {}

    # -- declarations -------------------------------------------------------

    def is_test(self, path: str, repo_dir: str) -> bool:
        if path not in self._tests:
            self._tests[path] = _go_test_file(path, repo_dir)
        return self._tests[path]

    def test_only(self, declaration, repo_dir: str) -> bool:
        if self.is_test(declaration.path, repo_dir):
            return True
        receiver = declaration.node.child_by_field_name("receiver") if declaration.node.type == "method_declaration" else None
        written = next((p.child_by_field_name("type") for p in receiver.named_children if p.type == "parameter_declaration"), None) if receiver is not None else None
        if written is None:
            return False
        while written.type in ("pointer_type", "generic_type") and written.named_children:
            written = written.named_children[0] if written.type == "generic_type" else written.named_children[-1]
        if written.type != "type_identifier":
            return False
        return self._type_test_only(_text(written), declaration.path, repo_dir)

    def _type_test_only(self, name: str, own: str, repo_dir: str) -> bool:
        """Whether no production code can make a value of type ``name``.

        Outside test code the type may be named only by its own declaration, by its
        methods' receivers, and by functions (a mock's ``NewMock…`` constructor) that
        themselves are named nowhere outside test code but their own declaration. Any
        other mention (a ``var``, a composite literal, a conversion, ``new(T)``, a
        field, another function's body) is a way production code may hold one.
        """
        return self._type_confined(name, repo_dir, set())

    def _type_confined(self, name: str, repo_dir: str, pending: set[str]) -> bool:
        """:meth:`_type_test_only` for ``name``; a mention inside a method of ANOTHER type
        (a mock's ``EXPECT()`` building its expecter) needs that type confined too. A type
        still being decided counts as confined: types named only by each other and by
        tests are all out of production's reach."""
        if name in self._test_types:
            return self._test_types[name]
        if name in pending:
            return True
        pending = pending | {name}
        constructors: set[str] = set()
        owners: set[str] = set()
        mock = self._generated_mock(name, repo_dir)
        # An exported type is the package's API: another module may build one. A
        # generated mock is the exception, since unconfigured it panics or answers
        # zero values on every call, so no program runs on one as its provider.
        only = mock or not name[:1].isupper()
        if only:
            only = self._mentions_confined(name, repo_dir, constructors, type_name=name, owners=owners, exported=not mock)
        if only:
            only = all(
                f not in ("main", "init")  # a program's entry runs, whoever names it
                # An exported constructor is API, unless only a test's `T` can call it.
                and (mock or not f[:1].isupper() or self._takes_testing(f, repo_dir))
                and self._mentions_confined(f, repo_dir, set(), function=f)
                for f in constructors
            )
        if only:
            only = all(self._type_confined(o, repo_dir, pending) for o in owners)
        if not (pending - {name}):
            self._test_types[name] = only
        return only

    def _mentions_confined(
        self,
        word: str,
        repo_dir: str,
        constructors: set[str],
        type_name: str | None = None,
        function: str | None = None,
        owners: set[str] | None = None,
        exported: bool = False,
    ) -> bool:
        """Whether every production mention of ``word`` is one :meth:`_type_confined`
        allows; ``exported`` makes a mention inside an exported method of another type
        (one that may return a value of the type to any caller) production."""
        pattern = re.compile(rf"(?<![\w]){re.escape(word)}(?![\w])")
        for path, text in self._production_sources(repo_dir):
            if text is None:
                return False
            if word not in text or not pattern.search(text):
                continue
            file = self.packages.file(Path(path), text)
            if file is None or file.root.has_error:
                return False
            for node in cross_file_keys.walk(file.root):
                if node.type not in ("identifier", "type_identifier", "field_identifier") or _text(node) != word:
                    continue
                top = node
                while top.parent is not None and top.parent.type != "source_file":
                    top = top.parent
                if top.type == "type_declaration" and type_name is not None and any(
                    (n := spec.child_by_field_name("name")) is not None and _text(n) == type_name
                    for spec in _specs(top, "type_spec")
                ) and len(_specs(top, "type_spec")) == 1:
                    continue  # the type's own declaration
                if top.type == "method_declaration" and type_name is not None:
                    receiver = top.child_by_field_name("receiver")
                    if receiver is not None and receiver.start_byte <= node.start_byte < receiver.end_byte:
                        continue  # a method of the type
                    receivers = {_text(t) for t in cross_file_keys.walk(receiver) if t.type == "type_identifier"} if receiver is not None else set()
                    if type_name in receivers:
                        continue  # inside a method of the type
                    named = top.child_by_field_name("name")
                    if exported and named is not None and _text(named)[:1].isupper():
                        return False  # an exported method may hand one to any caller
                    if owners is not None and len(receivers) == 1:
                        owners |= receivers  # inside a method of another type: confined if that type is
                        continue
                if top.type == "function_declaration":
                    named = top.child_by_field_name("name")
                    if function is not None and named is not None and _text(named) == function:
                        continue  # the function's own declaration
                    if type_name is not None and named is not None:
                        constructors.add(_text(named))
                        continue
                return False
        return True

    def _production_sources(self, repo_dir: str) -> list[tuple[str, str | None]]:
        """``(path, text)`` of every production ``.go`` file, read once (the profile lives
        for one content digest); ``None`` for one that cannot be read."""
        from flag_cleanup import source_index

        if self._production_texts is None:
            self._production_texts = []
            for source in source_index.files(repo_dir, (".go",), with_ignored=True):
                path = str(source.path)
                if self.is_test(path, repo_dir):
                    continue
                try:
                    self._production_texts.append((path, Path(path).read_text(encoding="utf-8")))
                except (OSError, UnicodeDecodeError):
                    self._production_texts.append((path, None))
        return self._production_texts

    def _takes_testing(self, function: str, repo_dir: str) -> bool:
        """Whether every declaration of ``function`` takes a ``*testing.T``, ``*testing.B``,
        ``*testing.F`` or ``testing.TB``: a test helper, which only a test can hand one."""
        pattern = re.compile(rf"\bfunc\s+{re.escape(function)}\b")
        found = False
        for path, text in self._production_sources(repo_dir):
            if text is None:
                return False
            if function not in text or not pattern.search(text):
                continue
            file = self.packages.file(Path(path), text)
            if file is None or file.root.has_error:
                return False
            for node in file.root.named_children:
                if node.type != "function_declaration" or (n := node.child_by_field_name("name")) is None or _text(n) != function:
                    continue
                found = True
                parameters = node.child_by_field_name("parameters")
                kinds = {
                    _text(t).replace(" ", "")
                    for p in (parameters.named_children if parameters is not None else ())
                    if p.type == "parameter_declaration" and (t := p.child_by_field_name("type")) is not None
                }
                if not kinds & {"*testing.T", "*testing.B", "*testing.F", "testing.TB"}:
                    return False
        return found

    def _generated_mock(self, name: str, repo_dir: str) -> bool:
        """Whether every declaration of type ``name`` is a generated mock: its file opens
        with Go's generated-code marker naming a mock generator, and the type embeds or
        holds a testify ``mock.Mock`` or holds a ``*gomock.Controller``."""
        pattern = re.compile(rf"\btype\s+{re.escape(name)}\b|^\s*{re.escape(name)}\s", re.M)
        found = False
        for path, text in self._production_sources(repo_dir):
            if text is None:
                return False
            if name not in text or not pattern.search(text):
                continue
            file = self.packages.file(Path(path), text)
            if file is None or file.root.has_error:
                return False
            for node in cross_file_keys.walk(file.root):
                if node.type != "type_spec" or (n := node.child_by_field_name("name")) is None or _text(n) != name:
                    continue
                found = True
                if not _GENERATED_MOCK.search(text.split("\npackage ", 1)[0] if not text.startswith("package ") else ""):
                    return False
                body = node.child_by_field_name("type")
                if body is None or body.type != "struct_type":
                    return False
                fields = [f for f in cross_file_keys.walk(body) if f.type == "field_declaration"]
                if not any(
                    (t := f.child_by_field_name("type")) is not None
                    and (_text(t).lstrip("*") == "mock.Mock" or _text(t) == "*gomock.Controller")
                    for f in fields
                ):
                    return False
        return found

    def base_names(self, declaration, repo_dir: str) -> set[str] | None:
        """A Go type declares no interface it implements: no external type is known to
        stand behind a no-op provider."""
        return set()

    def repository_declares(self, name: str, repo_dir: str) -> bool:
        return True

    def key_receivers(self, *_args) -> frozenset[str] | None:
        return None

    def value_bindings(self, repo_dir: str, name: str) -> list[tuple[str, int]]:
        """Package-level ``var``/``const`` specs and struct fields named ``name``: a call of
        the name may run the function value one holds."""
        if name not in self._values:
            from flag_cleanup import source_index

            word = re.compile(rf"\b{re.escape(name)}\b")
            found: list[tuple[str, int]] = []
            for source in source_index.files(repo_dir, (".go",), with_ignored=True):
                try:
                    text = Path(source.path).read_text(encoding="utf-8")
                except (OSError, UnicodeDecodeError):
                    continue
                if name not in text or not word.search(text):
                    continue
                file = self.packages.file(Path(source.path), text)
                if file is None:
                    continue
                for node in cross_file_keys.walk(file.root):
                    if node.type in ("var_spec", "field_declaration"):
                        if any(_text(n) == name for n in node.children_by_field_name("name")) and _may_hold_function(node):
                            found.append((str(source.path), node.start_point[0] + 1))
            self._values[name] = found
        return self._values[name]

    def declaration_refusal(self, declaration, repo_dir: str) -> str | None:
        """A ``defer`` that assigns a named result changes what the function returns
        after its ``return`` ran."""
        result = declaration.node.child_by_field_name("result")
        names = {
            _text(n)
            for p in (result.named_children if result is not None and result.type == "parameter_list" else ())
            if p.type == "parameter_declaration"
            for n in p.children_by_field_name("name")
        }
        if not names or declaration.body is None:
            return None
        for node in cross_file_keys.walk(declaration.body):
            if node.type != "defer_statement":
                continue
            for inner in cross_file_keys.walk(node):
                if inner.type in ("assignment_statement", "short_var_declaration", "inc_statement", "dec_statement"):
                    target = inner.child_by_field_name("left") or (inner.named_children[0] if inner.named_children else None)
                    if target is not None and any(c.type == "identifier" and _text(c) in names for c in cross_file_keys.walk(target)):
                        return "assigns a named result in a `defer`, after the read is returned"
        return None

    def index_refusal(self, index: Node, declaration) -> str | None:
        """A map built right there (a literal, or a local bound to one) is no flag store."""
        operand = index.child_by_field_name("operand")
        while operand is not None and operand.type == "parenthesized_expression" and operand.named_children:
            operand = operand.named_children[0]
        if operand is not None and operand.type == "composite_literal":
            return "indexes a map literal with the key"
        if operand is not None and operand.type == "identifier":
            bound = local_binding(operand, _text(operand))
            if bound is not None and bound.value is not None and bound.value.type in ("composite_literal", "call_expression"):
                return "indexes a map the function builds itself with the key"
        return None

    def on_own_receiver(self, call: Node, declaration) -> bool:
        function = call.child_by_field_name("function")
        if function is None or function.type == "identifier":
            return True
        operand = function.child_by_field_name("operand") if function.type == "selector_expression" else None
        receiver = declaration.node.child_by_field_name("receiver") if declaration.node.type == "method_declaration" else None
        names = {_text(n) for p in (receiver.named_children if receiver is not None else ()) for n in p.children_by_field_name("name")}
        return operand is not None and operand.type == "identifier" and _text(operand) in names

    def visible(self, caller_path: str, declaration) -> bool:
        return True

    def declarations(self, repo_dir: str, name: str):
        if name in self._declared:
            return self._declared[name]
        import re as _re

        from flag_cleanup import key_proof, source_index

        word = _re.compile(rf"\b{_re.escape(name)}\b")
        spelled = _re.compile(rf"\bfunc\b[^\n{{]*?\b{_re.escape(name)}\s*[(\[]")
        found: list = []
        unparsed: str | None = None
        for source in source_index.files(repo_dir, (".go",), with_ignored=True):
            try:
                text = Path(source.path).read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            if not word.search(text):
                continue
            file = self.packages.file(Path(source.path), text)
            if file is None:
                continue
            hits = []
            for declaration in file.root.named_children:
                if declaration.type not in ("function_declaration", "method_declaration"):
                    continue
                name_node = declaration.child_by_field_name("name")
                if name_node is None or _text(name_node) != name:
                    continue
                hits.append(declaration)
            if file.root.has_error and len(hits) < len(spelled.findall(text)) or any(h.has_error for h in hits):
                unparsed = unparsed or str(source.path)
                continue
            for declaration in hits:
                names: list[str | None] = []
                stringy: list[bool] = []
                binders: list[Node | None] = []
                variadic = False
                parameters = declaration.child_by_field_name("parameters")
                for parameter in [] if parameters is None else parameters.named_children:
                    if parameter.type not in ("parameter_declaration", "variadic_parameter_declaration"):
                        continue
                    variadic = variadic or parameter.type == "variadic_parameter_declaration"
                    written = parameter.child_by_field_name("type")
                    holds = written is None or _holds_string(written)
                    slots = parameter.children_by_field_name("name") or [None]
                    for slot in slots:
                        names.append(None if slot is None else _text(slot))
                        binders.append(slot)
                        stringy.append(holds)
                count = len(names)
                found.append(
                    key_proof.Declaration(
                        str(source.path),
                        declaration.start_point[0] + 1,
                        tuple(names),
                        tuple(stringy),
                        declaration.child_by_field_name("body"),
                        declaration,
                        (count - 1, None) if variadic else (count, count),
                        (file, binders),
                        declaration.type == "function_declaration",
                        variadic,
                    )
                )
        self._declared[name] = (found, unparsed)
        return found, unparsed

    def uses(self, declaration, parameter: str) -> list[Node]:
        from flag_cleanup import go_handle_keys

        go_handle_keys.note_parameter(declaration, parameter)
        body = declaration.body
        return [
            node
            for node in cross_file_keys.walk(body)
            if node.type == "identifier" and _text(node) == parameter
        ]

    def redeclares(self, node: Node) -> bool:
        binders = local_binders(node, _text(node))
        return not (
            len(binders) == 1
            and binders[0].parent is not None
            and binders[0].parent.type in ("parameter_declaration", "variadic_parameter_declaration")
        )

    def in_closure(self, node: Node, declaration) -> bool:
        parent = node.parent
        while parent is not None and parent.id != declaration.node.id:
            if parent.type == "func_literal":
                return True
            parent = parent.parent
        return False

    def carrying(self, declaration, position: int):
        """While ``declaration`` is judged at ``position``: the typed handle its key
        parameter holds, if proven (:mod:`flag_cleanup.go_handle_keys`)."""
        from flag_cleanup import go_handle_keys

        return go_handle_keys.judging(go_handle_keys.handle_of(self, declaration, position))

    def inert_parameter(self, declaration, parameter: str) -> bool:
        from flag_cleanup import go_handle_keys

        return go_handle_keys.bare_inert(declaration, parameter)

    def handle_use(self, node: Node, declaration):
        """``("key", read)`` for ``flag.Key()`` on the judged handle, ``("plain", read)``
        for one of its plain fields, else None."""
        from flag_cleanup import go_handle_keys

        return go_handle_keys.use(node, declaration)

    # -- shapes ---------------------------------------------------------------

    def unwrap(self, node: Node) -> Node:
        while node.parent is not None and node.parent.type == "parenthesized_expression":
            node = node.parent
        return node

    def index_read(self, node: Node) -> Node | None:
        parent = node.parent
        if parent is not None and parent.type == "index_expression" and parent.child_by_field_name("index") == node:
            return parent
        return None

    def overrides_index(self, repo_dir: str, tests: bool) -> bool:
        return False  # Go has no operator overloading

    def call_site(self, node: Node):
        arguments = node.parent
        if arguments is None or arguments.type != "argument_list":
            return None
        call = arguments.parent
        if call is None or call.type != "call_expression":
            return None
        items = [c for c in arguments.named_children if c.type != "comment"]
        if any(c.type == "..." for c in arguments.children):
            return None  # a spread
        function = call.child_by_field_name("function")
        if function is None:
            return None
        if function.type == "identifier":
            name = _text(function)
        elif function.type == "selector_expression" and function.child_by_field_name("field") is not None:
            name = _text(function.child_by_field_name("field"))
        else:
            return None
        return name, [c.id for c in items].index(node.id), call

    def place(self, node: Node, declaration) -> str | None:
        node = self.unwrap(node)
        parent = node.parent
        if parent is not None and parent.type == "expression_list":
            holder = parent.parent
            if holder is not None and holder.type == "return_statement" and len(parent.named_children) == 1:
                return "result"
            if holder is not None and holder.type == "short_var_declaration" and holder.child_by_field_name("right") == parent:
                return "result" if len(parent.named_children) == 1 and _returned_value(holder, declaration, self) else None
            return None
        if parent is not None and parent.type == "return_statement":
            return "result"
        if parent is not None and parent.type == "expression_statement":
            return "discarded"
        if (
            node.type == "call_expression"
            and parent is not None and parent.type == "argument_list"
            and parent.parent is not None and parent.parent.type == "call_expression"
            and parent.parent.parent is not None and parent.parent.parent.type == "expression_statement"
            and self._field_constructor(node, declaration)
        ):
            # `logger.Warn("…", zap.String("flag", key))`: a logging field handed to a call
            # whose value nothing reads; :func:`key_proof.body_refusal` holds that statement
            # to a known logging call.
            return "discarded"
        return None

    def _field_constructor(self, call: Node, declaration) -> bool:
        """A known logging field constructor (``zap.String``, ``slog.Any``)."""
        function = call.child_by_field_name("function")
        if function is None or function.type != "selector_expression":
            return False
        operand = function.child_by_field_name("operand")
        field_node = function.child_by_field_name("field")
        if operand is None or field_node is None or operand.type != "identifier" or local_binding(operand, _text(operand)) is not None:
            return False
        imports = _go_imports(declaration.context[0].root)
        return _text(operand) in imports and (imports[_text(operand)], _text(field_node)) in _GO_FIELD_CONSTRUCTORS

    # -- function values and early defaults (:mod:`flag_cleanup.go_bound_calls`) --------------

    def binding(self, call: Node, callee, caller):
        from flag_cleanup import go_bound_calls

        return go_bound_calls.binding(call, callee, caller)

    def bound_call(self, call: Node, declaration):
        from flag_cleanup import go_bound_calls

        return go_bound_calls.bound_call(call, declaration)

    def early_default(self, statement: Node, declaration, read: Node | None):
        from flag_cleanup import go_bound_calls

        return go_bound_calls.early_default(self, statement, declaration, read)

    def arguments(self, call: Node) -> list[Node]:
        arguments = call.child_by_field_name("arguments")
        return [] if arguments is None else [c for c in arguments.named_children if c.type != "comment"]

    # -- resolution -------------------------------------------------------------

    def reaches(self, call: Node, candidate, caller) -> bool:
        """A bare call or one through a package import runs functions; one on a value, methods.
        A bare call runs only a function of the caller's own package, and ``pkg.F(…)`` only
        one of the package that import resolves to: a function of the same name elsewhere
        is not what runs (a package-level ``var F = func…`` here would be)."""
        function = call.child_by_field_name("function")
        here = caller.context[0]
        there = candidate.context[0]
        if function is not None and function.type == "selector_expression":
            operand = function.child_by_field_name("operand")
            on_package = (
                operand is not None
                and operand.type == "identifier"
                and local_binding(operand, _text(operand)) is None
                and (here.clause is None or self.packages.package_var_binding(here.directory, here.clause, _text(operand)) is None)
                and _imports(here.root, _text(operand))
            )
            if candidate.top_level != on_package:
                return False
            if not on_package:
                return True
            imported = self.packages.imported(here, _text(operand))
            return imported is not None and imported.directory.resolve() == there.directory.resolve() and imported.clause == there.clause
        if function is not None and function.type == "identifier" and self._declares_var(here, _text(function)):
            return False  # a `var` of the name anywhere in the package (a build-tag twin) may be what runs
        return candidate.top_level and here.directory.resolve() == there.directory.resolve() and here.clause == there.clause

    def only_repository(self, call: Node, declaration, repo_dir: str) -> bool:
        """A bare call of a package function, or one through an import of a package of
        this checkout: it reaches nothing but the repository's declarations."""
        file = declaration.context[0]
        function = call.child_by_field_name("function")
        if function is not None and function.type == "identifier":
            return local_binding(function, _text(function)) is None and not self._declares_var(file, _text(function))
        if function is not None and function.type == "selector_expression":
            operand = function.child_by_field_name("operand")
            if operand is not None and operand.type == "identifier" and local_binding(operand, _text(operand)) is None:
                return self.packages.imported(file, _text(operand)) is not None
        return False

    def _written(self, expression: Node, file: File) -> Node | str | None:
        """What a receiver or argument name is declared as: its written type node, or
        its value node when it has none. ``"import"`` for a package name."""
        if expression.type == "identifier":
            name = _text(expression)
            bound = local_binding(expression, name)
            if bound is None:
                if file.clause is not None:
                    site = self.packages.package_var_binding(file.directory, file.clause, name)
                    if site is not None:
                        return site[1].type if site[1].type is not None else site[1].value
                return "import" if self.packages.imported(file, name) is not None or _imports(file.root, name) else None
            return bound.type if bound.type is not None else bound.value
        if expression.type == "selector_expression":
            operand = expression.child_by_field_name("operand")
            field_node = expression.child_by_field_name("field")
            if operand is None or field_node is None or operand.type != "identifier":
                return None
            if local_binding(operand, _text(operand)) is None and (
                self.packages.imported(file, _text(operand)) is not None or _imports(file.root, _text(operand))
            ):
                return "import"
            owner = self.packages.static_type(operand, file)
            if owner is None:
                return None
            written = self.packages.field_written(owner, _text(field_node))
            return None if written is None else written[1]
        return None

    def receiver_refusal(self, call: Node, declaration, repo_dir: str) -> str | None:
        file = declaration.context[0]
        function = call.child_by_field_name("function")
        if (
            function is not None and function.type == "identifier" and local_binding(function, _text(function)) is None
            and self._declares_var(file, _text(function))
        ):
            return "held in a package-level variable, a function value whose body cannot be judged"
        if function is None or function.type != "selector_expression":
            return "on no object this can resolve"
        operand = function.child_by_field_name("operand")
        while operand is not None and operand.type == "parenthesized_expression" and operand.named_children:
            operand = operand.named_children[0]
        if operand is None:
            return "on no object this can resolve"
        written = self._written(operand, file)
        label = _text(operand)
        field_name = function.child_by_field_name("field")
        owner = self.packages.static_type(operand, file) if operand.type in ("identifier", "selector_expression") else None
        if owner is not None and field_name is not None and self.packages.field_written(owner, _text(field_name)) is not None:
            return f"on `{label}`, whose `{_text(field_name)}` is a field holding a function value, not a method"
        if written == "import":
            return f"on the package `{label}` rather than an object"
        if written is None:
            return f"on `{label}`, which resolves to no parameter, local, variable or field this can read"
        kind = _receiver_kind(written)
        if kind is None:
            return f"on `{label}`, whose type is neither written nor a composite literal"
        if _string_type(kind):
            return f"on `{label}`, a `{_text(kind)}`, which holds or tests strings rather than reading flags"
        return None

    def declared_return(self, declaration) -> tuple[str, bool] | None:
        """``(written result, whether it is a boolean)``: ``bool``, or ``(bool, error)``."""
        result = declaration.node.child_by_field_name("result")
        if result is None:
            return ("no value", False)
        text = re.sub(r"\s+", " ", _text(result)).strip()
        if text == "bool":
            return (f"a `{text}`", True)
        kinds = [c.child_by_field_name("type") for c in result.named_children if c.type == "parameter_declaration"]
        spelled = [re.sub(r"\s+", "", _text(k)) for k in kinds if k is not None]
        return (f"a `{text}`", bool(spelled) and spelled[0] == "bool" and all(k == "error" for k in spelled[1:]) and len(spelled) <= 2)

    def callee_name(self, call: Node) -> str:
        function = call.child_by_field_name("function")
        if function is None:
            return ""
        if function.type == "identifier":
            return _text(function)
        if function.type == "selector_expression":
            field_node = function.child_by_field_name("field")
            return _text(field_node) if field_node is not None else ""
        return ""

    def body_parts(self, declaration):
        body = declaration.body
        if body is None or body.type != "block":
            return None
        holder = next((c for c in body.named_children if c.type == "statement_list"), body)
        return [c for c in holder.named_children if c.type != "comment"], None

    def classify(self, statement: Node, declaration) -> tuple:
        kind = statement.type
        if kind == "return_statement":
            listed = next((c for c in statement.named_children if c.type == "expression_list"), None)
            exprs = list(listed.named_children) if listed is not None else [c for c in statement.named_children if c.type != "comment"]
            return ("return", [_text(e) for e in exprs if e.type == "identifier"], exprs)
        if kind == "expression_statement" and statement.named_children and statement.named_children[0].type == "call_expression":
            return ("call", statement.named_children[0])
        if kind == "defer_statement":
            call = next((c for c in statement.named_children if c.type == "call_expression"), None)
            return ("defer", call) if call is not None else ("other",)
        if kind == "short_var_declaration":
            left, right = statement.child_by_field_name("left"), statement.child_by_field_name("right")
            names = [_text(c) for c in (left.named_children if left is not None else ()) if c.type == "identifier"]
            values = list(right.named_children) if right is not None else []
            return ("bind", names, values[0] if len(values) == 1 else None)
        if kind == "if_statement" and statement.child_by_field_name("initializer") is None and statement.child_by_field_name("alternative") is None:
            condition = statement.child_by_field_name("condition")
            consequence = statement.child_by_field_name("consequence")
            inner = []
            if consequence is not None:
                holder = next((c for c in consequence.named_children if c.type == "statement_list"), consequence)
                inner = [c for c in holder.named_children if c.type != "comment"]
            error_check = (
                condition is not None and condition.type == "binary_expression" and len(condition.named_children) == 2
                and condition.named_children[0].type == "identifier" and condition.named_children[1].type == "nil"
                and any(_text(c) == "!=" for c in condition.children)
            )
            if (
                error_check
                and len(inner) == 1 and inner[0].type == "return_statement"
                and all(e.type in _GO_INERT_LITERALS or _handle_plain(e, declaration) for e in self.classify(inner[0], declaration)[2])
            ):
                return ("guard", [_text(condition.named_children[0])], [])
            if error_check and inner and all(
                c.type == "expression_statement" and c.named_children and c.named_children[0].type == "call_expression" for c in inner
            ):
                # `if err != nil { logger.Warn(…) }`: the read's value is still returned; the
                # calls must be known logging calls (:func:`key_proof.body_refusal`).
                return ("guard", [_text(condition.named_children[0])], [c.named_children[0] for c in inner])
            # Possibly an early return of the read's default on a client that cannot
            # evaluate (:meth:`early_default`), judged once the read is known.
            return ("early", statement)
        if kind == "empty_statement":
            return ("skip",)
        return ("other",)

    def inert(self, node: Node, declaration, names: frozenset[str]) -> bool:
        while node.type == "parenthesized_expression" and node.named_children:
            node = node.named_children[0]
        if node.type in _GO_INERT_LITERALS:
            return True
        if node.type in ("call_expression", "selector_expression") and _handle_read(node, declaration) is not None:
            return True  # a getter of the judged handle: the key, or a plain field
        if node.type == "identifier":
            return _text(node) in names or self._plain_parameter(declaration, _text(node))
        if node.type == "binary_expression" and len(node.named_children) == 2 and any(_text(c) == "+" for c in node.children):
            return all(self.inert(c, declaration, names) for c in node.named_children)
        return False

    def _plain_parameter(self, declaration, name: str) -> bool:
        """A parameter (not the receiver) of a basic type, whose printing runs no method."""
        parameters = declaration.node.child_by_field_name("parameters")
        for item in parameters.named_children if parameters is not None else ():
            if item.type != "parameter_declaration":
                continue
            if any(_text(n) == name for n in item.children_by_field_name("name")):
                kind = item.child_by_field_name("type")
                return kind is not None and _text(kind) in _GO_BASIC_TYPES
        return False

    def mentions(self, node: Node, name: str) -> bool:
        return any(n.type == "identifier" and _text(n) == name for n in cross_file_keys.walk(node))

    def returns(self, declaration, allowed: set[int]) -> int:
        count = 0
        stack = [declaration.body]
        while stack:
            node = stack.pop()
            if node.id in allowed or node.type == "func_literal":
                continue
            if node.type == "return_statement":
                count += 1
            stack.extend(node.named_children)
        return count

    def lock(self, call: Node, declaration) -> bool:
        return self._typed_method(call, declaration, _GO_LOCKS)

    def lock_step(self, call: Node, declaration) -> tuple[tuple[str, str], int] | None:
        """``((receiver, kind), +1 or -1)`` for a lock call (``mu.Lock()`` acquires ``w``,
        ``mu.RUnlock()`` releases ``r``), so the body rule can hold them to pairs: an
        unpaired unlock is a fatal error the fold would drop."""
        if not self.lock(call, declaration):
            return None
        function = call.child_by_field_name("function")
        operand = function.child_by_field_name("operand") if function is not None else None
        field_node = function.child_by_field_name("field") if function is not None else None
        if operand is None or field_node is None:
            return None
        method = _text(field_node)
        kind = "r" if method in ("RLock", "RUnlock") else "w"
        return ("".join(_text(operand).split()), kind), (1 if method in ("Lock", "RLock") else -1)

    def effect_free(self, argument: Node, declaration) -> bool:
        """Whether evaluating an argument beside the key has no effect a fold would drop: a
        literal, a name or a chain of field reads, ``&``/``!``/``-`` of one, a composite of
        those, a getter of the judged handle, or a call that only builds a value (a
        conversion to a basic type, a known SDK or standard-library constructor,
        :data:`flag_cleanup.sdk_signatures.GO_PURE_CALLS`), a repository function proven
        pure (:func:`flag_cleanup.key_proof.pure_call`), or a name the customer lists in
        ``side-effect-free-calls``, its own arguments held to the same rule."""
        from flag_cleanup import inert_calls, key_proof, sdk_signatures

        node = argument
        while node.type == "parenthesized_expression" and node.named_children:
            node = node.named_children[0]
        if node.type in _GO_INERT_LITERALS or node.type in ("identifier", "field_identifier"):
            return True
        if node.type == "selector_expression":
            operand = node.child_by_field_name("operand")
            return operand is not None and operand.type in ("identifier", "selector_expression") and self.effect_free(operand, declaration)
        if node.type == "unary_expression":
            operator = node.child_by_field_name("operator")
            operand = node.child_by_field_name("operand")
            return operator is not None and _text(operator) in ("&", "!", "-") and operand is not None and self.effect_free(operand, declaration)
        if node.type == "composite_literal":
            body = node.child_by_field_name("body")
            return body is None or self._effect_free_values(body, declaration)
        if node.type != "call_expression":
            return False
        if _handle_read(node, declaration) is not None:
            return True
        arguments = self.arguments(node)
        function = node.child_by_field_name("function")
        if function is None or not all(self.effect_free(a, declaration) for a in arguments):
            return False
        file = declaration.context[0]
        if (
            function.type == "identifier" and _text(function) in _GO_BASIC_TYPES and len(arguments) == 1
            and local_binding(function, _text(function)) is None
            and not (file.clause is not None and self.packages.declares(file.directory, file.clause, _text(function)))
        ):
            return True  # a conversion (unless the package declares a function of that name)
        if function.type == "selector_expression":
            operand = function.child_by_field_name("operand")
            field_node = function.child_by_field_name("field")
            if operand is not None and field_node is not None and operand.type == "identifier" and local_binding(operand, _text(operand)) is None:
                path = _pure_import(file.root, _text(operand))
                if path is not None and self.packages.imported(file, _text(operand)) is None and sdk_signatures.go_pure_call(path, _text(field_node)):
                    return True
            if operand is not None and field_node is not None and operand.type == "call_expression":
                built = self._fresh_builder(operand, declaration)
                if built is not None and sdk_signatures.go_builder_method(built[0], built[1], _text(field_node)):
                    return True  # `ldcontext.NewBuilder("k").Name("x").Build()`
        name = self.callee_name(node)
        if name and name in inert_calls.declared():
            return True  # the customer's word (`side-effect-free-calls`)
        return key_proof.pure_call(self, self.repo_dir, node, declaration, frozenset()) is None

    def _fresh_builder(self, node: Node, declaration) -> tuple[str, str] | None:
        """``(import path, builder type)`` when ``node`` is a builder this same expression
        made: a :data:`flag_cleanup.sdk_signatures.GO_BUILDER_CONSTRUCTORS` call, or a builder
        method (not ``Build``) chained on one, every argument free of effects; else None."""
        from flag_cleanup import sdk_signatures

        function = node.child_by_field_name("function") if node.type == "call_expression" else None
        if function is None or function.type != "selector_expression":
            return None
        if not all(self.effect_free(a, declaration) for a in self.arguments(node)):
            return None
        operand = function.child_by_field_name("operand")
        field_node = function.child_by_field_name("field")
        if operand is None or field_node is None:
            return None
        name = _text(field_node)
        if operand.type == "identifier" and local_binding(operand, name) is None and local_binding(operand, _text(operand)) is None:
            path = _pure_import(declaration.context[0].root, _text(operand))
            made = sdk_signatures.GO_BUILDER_CONSTRUCTORS.get(name)
            if (
                path is not None and made is not None and sdk_signatures.go_pure_clause(path) == made[0]
                and sdk_signatures.go_pure_call(path, name)
                # a `replace` that points the SDK's path into this checkout makes it code of yours
                and self.packages.imported(declaration.context[0], _text(operand)) is None
            ):
                return path, made[1]
            return None
        if operand.type == "call_expression" and name != "Build":
            inner = self._fresh_builder(operand, declaration)
            if inner is not None and sdk_signatures.go_builder_method(inner[0], inner[1], name):
                return inner
        return None

    def function_value(self, argument: Node, declaration) -> bool:
        """Whether an argument is a function value the callee may call: a closure, a name
        declared with a function type or bound to one, a package function's name, a field
        of function type, or a method value of a type of this checkout."""
        node = argument
        while node.type == "parenthesized_expression" and node.named_children:
            node = node.named_children[0]
        file = declaration.context[0]
        if node.type == "func_literal":
            return True
        if node.type == "identifier":
            name = _text(node)
            bound = local_binding(node, name)
            if bound is not None:
                if bound.type is not None:
                    return _bare(bound.type).type == "function_type" or self._sdk_function_type(bound.type, file)
                return bound.value is not None and self.function_value(bound.value, declaration)
            if file.clause is None:
                return False
            site = self.packages.package_var_binding(file.directory, file.clause, name)
            if site is not None:
                kind = site[1].type
                return (kind is not None and _bare(kind).type == "function_type") or (site[1].value is not None and site[1].value.type == "func_literal")
            return self.packages.declares(file.directory, file.clause, name)  # a function's name
        if node.type != "selector_expression":
            return False
        operand = node.child_by_field_name("operand")
        field_node = node.child_by_field_name("field")
        if operand is None or field_node is None:
            return False
        if operand.type == "identifier" and local_binding(operand, _text(operand)) is None:
            imported = self.packages.imported(file, _text(operand))
            if imported is not None:
                return self.packages.declares(imported.directory, imported.clause, _text(field_node))
        owner = self.packages.static_type(operand, file) if operand.type in ("identifier", "selector_expression") else None
        if owner is None:
            return False
        written = self.packages.field_written(owner, _text(field_node))
        if written is not None:
            return _bare(written[1]).type == "function_type"
        from flag_cleanup import go_handle_keys

        return any(
            item.type == "method_declaration" and go_handle_keys._receiver_named(item, owner.name)
            and (named := item.child_by_field_name("name")) is not None and _text(named) == _text(field_node)
            for member in self.packages.package(owner.directory, owner.clause)
            for item in member.root.named_children
        )

    def _sdk_function_type(self, written: Node, file: File) -> bool:
        """``unleash.FeatureOption`` and the like: an SDK type that is a function type
        (:data:`flag_cleanup.sdk_signatures.GO_SDK_FUNCTION_TYPES`)."""
        from flag_cleanup import sdk_signatures

        kind = _bare(written)
        if kind.type != "qualified_type":
            return False
        package = kind.child_by_field_name("package")
        name = kind.child_by_field_name("name")
        if package is None or name is None:
            return False
        path = _pure_import(file.root, _text(package))
        return path is not None and sdk_signatures.go_sdk_function_type(path, _text(name))

    def methods_in_composite(self, argument: Node, declaration) -> str | None:
        """The first value inside a composite (``map[string]any{"account": c.user}``) of an
        argument handed to an SDK's read whose type is a type of this checkout with methods
        (the SDK or its provider may run its ``MarshalJSON`` or ``String``), spelled; else None."""
        file = declaration.context[0]
        for node in cross_file_keys.walk(argument):
            if node.type != "composite_literal":
                continue
            body = node.child_by_field_name("body")
            for value in cross_file_keys.walk(body) if body is not None else ():
                owner = None
                if value.type in ("identifier", "selector_expression") and value.parent is not None and value.parent.type in ("literal_element", "keyed_element"):
                    owner = self.packages.static_type(value, file)
                elif value.type == "composite_literal" and value.child_by_field_name("type") is not None:
                    owner = self.packages.resolve_type(value.child_by_field_name("type"), file)
                if owner is not None and self._has_methods(owner):
                    return _text(value)
        return None

    def _has_methods(self, owner: TypeRef) -> bool:
        from flag_cleanup import go_handle_keys

        return any(
            item.type == "method_declaration" and go_handle_keys._receiver_named(item, owner.name)
            for member in self.packages.package(owner.directory, owner.clause)
            for item in member.root.named_children
        )

    def _declares_var(self, file: File, name: str) -> bool:
        """Whether any file of ``file``'s package declares a package-level ``var`` of
        ``name`` (a build-constrained twin of a function of the same name included)."""
        if file.clause is None:
            return False
        for member in self.packages.package(file.directory, file.clause):
            for item in member.root.named_children:
                if item.type == "var_declaration" and any(_text(n) == name for n, _ in _statement_sites(item)):
                    return True
        return False

    def _trusted_log(self, call: Node, declaration, inert: frozenset[str] = frozenset()) -> bool:
        """A call rooted at a logging entry point the customer trusts
        (:mod:`flag_cleanup.trusted_loggers`): ``p.F(…)`` itself, or method calls chained on
        it (``p.F(…).Warn(…)``), ``p`` bound by an import of exactly the declared path. Every
        argument at every link is held to the built-in logging rule (:meth:`_sink_argument`:
        inert, or a known logging field constructor over inert values), plus a parameter
        declared ``context.Context``; so no callback, no value whose methods it could run,
        and never the typed handle bare."""
        from flag_cleanup import go_handle_keys, trusted_loggers

        entries = trusted_loggers.declared()
        if not entries:
            return False
        imports = _go_imports(declaration.context[0].root)
        node = call
        while True:
            function = node.child_by_field_name("function")
            if function is None or function.type != "selector_expression":
                return False
            for argument in self.arguments(node):
                if go_handle_keys.hands_handle(argument, declaration):
                    return False
                if not (self._sink_argument(argument, declaration, inert, imports) or self._context_parameter(argument, declaration)):
                    return False
            operand = function.child_by_field_name("operand")
            field_node = function.child_by_field_name("field")
            if operand is None or field_node is None:
                return False
            if operand.type == "identifier":
                if local_binding(operand, _text(operand)) is not None:
                    return False
                path = self._import_path(declaration.context[0], _text(operand))
                return path is not None and (path, _text(field_node)) in entries
            if operand.type != "call_expression":
                return False
            node = operand

    def _context_parameter(self, argument: Node, declaration) -> bool:
        """A parameter of the function declared ``context.Context`` (the standard library's
        ``context`` imported unaliased), handed to a trusted logger as is."""
        if argument.type != "identifier":
            return False
        bound = local_binding(argument, _text(argument))
        if bound is None or bound.type is None or bound.value is not None:
            return False
        binder = bound.type.parent
        if binder is None or binder.type != "parameter_declaration":
            return False
        return " ".join(_text(bound.type).split()) == "context.Context" and any(
            _text(s.child_by_field_name("path")).strip('"`') == "context" and s.child_by_field_name("name") is None
            for s in import_specs(declaration.context[0].root) if s.child_by_field_name("path") is not None
        )

    def _import_path(self, file: File, name: str) -> str | None:
        """The path of the import that binds ``name`` in ``file``, when that is certain: an
        import aliased ``name``, or an unaliased import of a package of this checkout whose
        real package clause is ``name``. An outside package's clause is not readable here and
        its path does not say it (``…/client/v3`` declares ``clientv3``; any path may declare
        ``logger``), so an unaliased outside import never binds: alias it."""
        sure: list[str] = []
        for spec in import_specs(file.root):
            path_node = spec.child_by_field_name("path")
            alias = spec.child_by_field_name("name")
            if path_node is None:
                continue
            path = _text(path_node).strip('"`')
            if alias is not None:
                if _text(alias) == name:
                    sure.append(path)
                continue
            directory = go_module.resolve(path, file.module, self.packages.stop) if file.module is not None else None
            if directory is not None and self.packages._clause_of(directory) == name:
                sure.append(path)
        return sure[0] if len(sure) == 1 else None

    def _effect_free_values(self, body: Node, declaration) -> bool:
        """Every key and value of a composite's ``{…}``, elided element literals included."""
        for element in body.named_children:
            if element.type == "comment":
                continue
            for part in element.named_children if element.type == "keyed_element" else [element]:
                inner = part.named_children[0] if part.type == "literal_element" and part.named_children else part
                if inner.type == "literal_value":
                    if not self._effect_free_values(inner, declaration):
                        return False
                elif not self.effect_free(inner, declaration):
                    return False
        return True

    def log_sink(self, call: Node, declaration, repo_dir: str, inert: frozenset[str] = frozenset()) -> bool:
        """:meth:`sink`, logging only: no lock (an early or failing branch holds no pair)."""
        return self.sink(call, declaration, repo_dir, inert) and not self.lock(call, declaration)

    def sink(self, call: Node, declaration, repo_dir: str, inert: frozenset[str] = frozenset()) -> bool:
        """A known logging or printing call (``log.Printf``, ``fmt.Println``, ``slog.Info``, a
        method of a ``*slog.Logger``, ``*zap.Logger`` or ``*zap.SugaredLogger``), or a lock,
        every argument of which is inert (:meth:`inert`) or a known logging field constructor
        over inert values. A value of another type may run its ``String`` method when printed."""
        file = declaration.context[0]
        if self._trusted_log(call, declaration, inert):
            return True
        function = call.child_by_field_name("function")
        if function is None or function.type != "selector_expression":
            return False
        operand = function.child_by_field_name("operand")
        field_node = function.child_by_field_name("field")
        if operand is None or field_node is None or operand.type not in ("identifier", "selector_expression"):
            return False
        imports = _go_imports(file.root)
        if not all(self._sink_argument(a, declaration, inert, imports) for a in self.arguments(call)):
            return False
        method = _text(field_node)
        name = _text(operand)
        if operand.type == "identifier" and local_binding(operand, name) is None and name in imports:
            return method in _GO_PACKAGE_SINKS.get(imports[name], ())
        return self._typed_method(call, declaration, _GO_TYPE_SINKS)

    def _sink_argument(self, argument: Node, declaration, inert: frozenset[str], imports: dict[str, str]) -> bool:
        if self.inert(argument, declaration, inert):
            return True
        if argument.type != "call_expression":
            return False
        function = argument.child_by_field_name("function")
        operand = function.child_by_field_name("operand") if function is not None and function.type == "selector_expression" else None
        field_node = function.child_by_field_name("field") if function is not None and function.type == "selector_expression" else None
        if operand is None or field_node is None or operand.type != "identifier" or _text(operand) not in imports:
            return False
        if (imports[_text(operand)], _text(field_node)) not in _GO_FIELD_CONSTRUCTORS:
            return False
        return all(self.inert(a, declaration, inert) for a in self.arguments(argument))

    def _typed_method(self, call: Node, declaration, table: dict) -> bool:
        """Whether ``call`` is a method, listed in ``table`` by (import path, type), of a value
        whose written type is that type."""
        file = declaration.context[0]
        function = call.child_by_field_name("function")
        operand = function.child_by_field_name("operand") if function is not None and function.type == "selector_expression" else None
        field_node = function.child_by_field_name("field") if function is not None and function.type == "selector_expression" else None
        if operand is None or field_node is None:
            return False
        written = self._written(operand, file)
        if written is None or isinstance(written, str):
            return False
        kind = _receiver_kind(written)
        while kind is not None and kind.type in ("pointer_type", "parenthesized_type") and kind.named_children:
            kind = kind.named_children[-1]
        if kind is None or kind.type != "qualified_type":
            return False
        package = kind.child_by_field_name("package")
        type_name = kind.child_by_field_name("name")
        root = self._home_root(kind)
        imports = _go_imports(root) if root is not None else {}
        if package is None or type_name is None or _text(package) not in imports:
            return False
        return _text(field_node) in table.get((imports[_text(package)], _text(type_name)), ())

    def _external_receiver(self, call: Node, file: File) -> bool:
        """Whether a method call's value is declared as a type of a package that is not this
        checkout's (``c acme.Checker``)."""
        function = call.child_by_field_name("function")
        operand = function.child_by_field_name("operand") if function is not None and function.type == "selector_expression" else None
        while operand is not None and operand.type == "parenthesized_expression" and operand.named_children:
            operand = operand.named_children[0]
        written = self._written(operand, file) if operand is not None else None
        if written is None or isinstance(written, str):
            return False
        kind = _receiver_kind(written)
        while kind is not None and kind.type in ("pointer_type", "parenthesized_type", "generic_type") and kind.named_children:
            kind = kind.named_children[0] if kind.type == "generic_type" else kind.named_children[-1]
        if kind is None or kind.type != "qualified_type":
            return False
        package = kind.child_by_field_name("package")
        if package is None:
            return False
        root = self._home_root(kind)
        home = next((f for f in self.packages._files.values() if f is not None and root is not None and f.root.id == root.id), None)
        if home is None:
            return False  # cannot tell which file's imports bind it: judged as before
        return self.packages.imported(home, _text(package)) is None

    def _home_root(self, node: Node) -> Node | None:
        """The tree root of the file a written type sits in: a struct field's type may be
        written in another file of the package, whose imports bind its package name."""
        root = node
        while root.parent is not None:
            root = root.parent
        return root

    def typed_sdk_read(self, call: Node, name: str, position: int, declaration, repo_dir: str, extensions: bool = True) -> bool:
        """A known SDK read on a receiver whose written type is the SDK's (``*ld.LDClient``),
        reached through an import of the SDK's path."""
        return self._sdk_typed(call, name, position, declaration.context[0], extensions)

    def _sdk_typed(self, call: Node, name: str, position: int, file: File, extensions: bool = True) -> bool:
        return self.sdk_read(call, name, position, file, extensions) is not None

    def sdk_read(self, call, name: str, position: int, file: File, extensions: bool = True):
        """The known SDK read (:class:`flag_cleanup.sdk_signatures.Read`) ``call`` is: a method
        ``name`` taking the key at ``position``, on a value whose written type is the SDK's
        type through an import of its path; or None."""
        from flag_cleanup import sdk_signatures

        function = call.child_by_field_name("function")
        operand = function.child_by_field_name("operand") if function is not None and function.type == "selector_expression" else None
        while operand is not None and operand.type == "parenthesized_expression" and operand.named_children:
            operand = operand.named_children[0]
        written = self._written(operand, file) if operand is not None else None
        if written is None or isinstance(written, str):
            return None
        kind = _receiver_kind(written)
        while kind is not None and kind.type in ("pointer_type", "parenthesized_type") and kind.named_children:
            kind = kind.named_children[-1]
        if kind is None or kind.type != "qualified_type":
            return None
        package = kind.child_by_field_name("package")
        type_name = kind.child_by_field_name("name")
        if package is None or type_name is None:
            return None
        home = self._home_root(kind)
        if home is None:
            return None
        for spec in cross_file_keys.walk(home):
            if spec.type != "import_spec":
                continue
            path = spec.child_by_field_name("path")
            alias = spec.child_by_field_name("name")
            if path is None:
                continue
            imported = _text(path).strip('"`')
            reads = [r for r in sdk_signatures.go_reads(_text(type_name), imported) if r.reads.get(name) == position]
            if extensions and any(r.sdk in sdk_signatures.EXTENSIBLE for r in reads):
                from flag_cleanup import key_proof

                if key_proof.repository_extends_sdk(self.repo_dir, "go", (".go",)):
                    reads = [r for r in reads if r.sdk not in sdk_signatures.EXTENSIBLE]
            if not reads:
                continue
            spelled = _text(alias) if alias is not None else sdk_signatures.GO_PACKAGE_NAMES.get(reads[0].sdk)
            if spelled == _text(package):
                return reads[0]
        return None

    def inert_sibling(self, argument: Node, declaration, repo_dir: str) -> bool:
        while argument.type == "parenthesized_expression" and argument.named_children:
            argument = argument.named_children[0]
        if argument.type in _GO_LITERALS or _handle_plain(argument, declaration):
            return True
        if argument.type not in ("identifier", "selector_expression"):
            return False
        written = self._written(argument, declaration.context[0])
        if written is None or isinstance(written, str):
            return False
        kind = _receiver_kind(written)
        if kind is None:
            return written.type in _GO_LITERALS
        return _non_string_type(kind, self.packages, declaration.context[0])

    def describe(self, node: Node) -> str:
        parent = node.parent
        kind = parent.type if parent is not None else ""
        if kind == "binary_expression":
            operator = parent.child_by_field_name("operator")
            op = _text(operator) if operator is not None else "?"
            if op == "+":
                return "builds another string from the key (`+`)"
            if op in ("==", "!=", "<", ">", "<=", ">="):
                return f"compares the key (`{op}`)"
            return f"uses the key as an operand of `{op}`"
        if kind in ("expression_switch_statement", "expression_case", "expression_list") and parent.parent is not None and parent.parent.type in ("expression_switch_statement", "expression_case"):
            return "branches on the key (`switch`)"
        if kind == "expression_switch_statement":
            return "branches on the key (`switch`)"
        if kind == "selector_expression":
            called = parent.parent is not None and parent.parent.type == "call_expression" and parent.parent.child_by_field_name("function") == parent
            name = parent.child_by_field_name("field")
            if called and name is not None:
                # A typed handle's method: proven only when it returns the handle's one
                # string field unchanged (see :mod:`flag_cleanup.go_handle_keys`).
                return f"calls `{_text(name)}` on the key, which is not proven to return the key unchanged"
            return "reads a member of the key"
        if kind in ("index_expression", "slice_expression"):
            return "indexes into the key"
        if kind in ("expression_list", "assignment_statement", "short_var_declaration", "var_spec"):
            return "binds the key to another name"
        if kind == "argument_list":
            return "hands the key to a call this cannot follow (a spread, a conversion or a function value)"
        return f"uses the key in a `{kind}`" if kind else "uses the key where this cannot follow"

    def key_calls(self, path: str, accessor: str, key: str, constants: frozenset[str], positions: frozenset[int], opaque: list | None = None):
        """``{position: arities}`` of the calls of ``accessor`` in one file handed the key (its
        literal, or a name ending in one of ``constants``) at one of ``positions``; None
        when the file does not parse whole."""
        try:
            text = Path(path).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return None
        root = syntax._parse(text, "go")
        if root.has_error:
            return None
        found: dict[int, set[int]] = {}
        for node in cross_file_keys.walk(root):
            if node.type != "call_expression":
                continue
            function = node.child_by_field_name("function")
            if function is None:
                continue
            name = _text(function) if function.type == "identifier" else (
                _text(function.child_by_field_name("field"))
                if function.type == "selector_expression" and function.child_by_field_name("field") is not None
                else ""
            )
            if name != accessor:
                continue
            items = self.arguments(node)
            for position in positions:
                if position >= len(items):
                    continue
                if opaque is not None:
                    opaque.extend(_last_identifier(items[position]))  # a name: does it hold the key?
                if _spells_key(items[position], key, constants):
                    found.setdefault(position, set()).add(len(items))
        return found


    def key_call_forms(self, path: str, accessor: str, key: str, constants: frozenset[str], positions: frozenset[int]) -> frozenset[str] | None:
        """How ``path``'s calls of ``accessor`` handed the key are made: ``"function"`` for a bare
        call or one on an imported package (it runs a package-level function), ``"method"``
        for one on a value (it runs a method), ``"sdk-method"`` for one on a value declared
        as a known SDK type whose read of the name takes the key there, ``"unknown"`` when
        it may be either. None when the file does not parse whole."""
        try:
            text = Path(path).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return None
        file = self.packages.file(Path(path), text)
        if file is None or file.root.has_error:
            return None
        root = file.root
        imported: set[str] = set()
        for spec in cross_file_keys.walk(root):
            if spec.type != "import_spec":
                continue
            alias = spec.child_by_field_name("name")
            written = spec.child_by_field_name("path")
            if alias is not None:
                imported.add(_text(alias))
            elif written is not None:
                # Only a package clause this can read names the import: the repository's
                # own package's, or a known SDK's. A guess from the path's last segment
                # (`…/internal/client` declaring `package ffclient`) is no name.
                known = _package_clause(_text(written).strip('"`'), path)
                if known is not None:
                    imported.add(known)
        forms: set[str] = set()
        for node in cross_file_keys.walk(root):
            if node.type != "call_expression":
                continue
            function = node.child_by_field_name("function")
            if function is None:
                continue
            if function.type == "identifier":
                # A local, a parameter or a short-var binding of the name holds a function
                # value (`IsEnabled := f.IsEnabled`): it may run a method as well.
                name = _text(function)
                form = "unknown" if local_binding(function, name) is not None else "function"
            elif function.type == "selector_expression" and function.child_by_field_name("field") is not None:
                name = _text(function.child_by_field_name("field"))
                operand = function.child_by_field_name("operand")
                if operand is None:
                    form = "unknown"
                elif operand.type != "identifier":
                    form = "method"  # `a.flags.X()`, `f().X()`: only a value has a selector of its own
                elif local_binding(operand, _text(operand)) is not None:
                    form = "method"  # a parameter or local: a value
                elif _text(operand) in imported:
                    form = "function"
                else:
                    form = "unknown"  # a package-level variable, or a package named unlike its path
            else:
                continue
            if name != accessor:
                continue
            items = self.arguments(node)
            at = [p for p in positions if p < len(items) and _spells_key(items[p], key, constants)]
            if at and form == "method" and all(self._sdk_typed(node, name, p, file) for p in at):
                # On a value declared as a known SDK type, whose read of this name takes
                # the key there (:mod:`flag_cleanup.sdk_signatures`): the method it runs
                # is the SDK's, or a repository type's implementing that SDK type.
                form = "sdk-method"
            elif at and form == "method" and self._external_receiver(node, file):
                # On a value declared as a type of a package outside the repository (an
                # interface or a struct): the method it runs is that package's, or an
                # implementation the repository cannot see, whatever the repository declares.
                form = "external-method"
            if at:
                forms.add(form)
        return frozenset(forms)


#: Logging and printing functions, by import path: their value nothing reads and they write
#: nothing a flag read sees. `Fatal`/`Panic` stop the program, so they are not here.
_GO_PACKAGE_SINKS = {
    "log": frozenset({"Print", "Printf", "Println"}),
    "fmt": frozenset({"Print", "Printf", "Println"}),
    "log/slog": frozenset({"Debug", "Info", "Warn", "Error"}),
}
#: Locks, by (import path, type): they change no value a read returns, only order it.
_GO_LOCKS = {
    ("sync", "Mutex"): frozenset({"Lock", "Unlock"}),
    ("sync", "RWMutex"): frozenset({"Lock", "Unlock", "RLock", "RUnlock"}),
}
_GO_INERT_LITERALS = frozenset(
    {"interpreted_string_literal", "raw_string_literal", "int_literal", "float_literal", "rune_literal", "true", "false", "nil", "imaginary_literal"}
)
_GO_BASIC_TYPES = frozenset(
    {"string", "bool", "int", "int8", "int16", "int32", "int64", "uint", "uint8", "uint16", "uint32", "uint64",
     "uintptr", "float32", "float64", "byte", "rune"}
)
#: Logging methods, by (import path, type); a lock is one too.
_GO_TYPE_SINKS = {
    ("sync", "Mutex"): frozenset({"Lock", "Unlock"}),
    ("sync", "RWMutex"): frozenset({"Lock", "Unlock", "RLock", "RUnlock"}),
    ("log/slog", "Logger"): frozenset({"Debug", "Info", "Warn", "Error"}),
    ("go.uber.org/zap", "Logger"): frozenset({"Debug", "Info", "Warn", "Error"}),
    ("go.uber.org/zap", "SugaredLogger"): frozenset(
        {"Debug", "Info", "Warn", "Error", "Debugf", "Infof", "Warnf", "Errorf", "Debugw", "Infow", "Warnw", "Errorw"}
    ),
}
#: Field constructors a logging call's arguments may make: (import path, function).
_GO_FIELD_CONSTRUCTORS = {
    ("log/slog", n) for n in ("String", "Int", "Int64", "Bool", "Any", "Duration", "Float64")
} | {("go.uber.org/zap", n) for n in ("String", "Int", "Int64", "Bool", "Any", "Error", "Duration", "Float64", "Strings")}


def _pure_import(root: Node, name: str) -> str | None:
    """The import path ``name`` binds in a file, among the packages of
    :data:`flag_cleanup.sdk_signatures.GO_PURE_CALLS`: by its alias, or unaliased by the
    package clause the table records for it (``unleash`` for ``…/unleash-client-go/v4``)."""
    from flag_cleanup import sdk_signatures

    for spec in import_specs(root):
        path = spec.child_by_field_name("path")
        alias = spec.child_by_field_name("name")
        if path is None:
            continue
        written = _text(path).strip('"`')
        clause = sdk_signatures.go_pure_clause(written)
        if clause is None:
            continue
        bound = _text(alias) if alias is not None else clause
        if bound == name:
            return written
    return None


def _go_imports(root: Node) -> dict[str, str]:
    """Local package name -> import path, for the imports this can name (an alias, or a path
    whose last element is the package name: the standard library and the logging packages)."""
    names: dict[str, str] = {}
    for spec in cross_file_keys.walk(root):
        if spec.type != "import_spec":
            continue
        path = spec.child_by_field_name("path")
        alias = spec.child_by_field_name("name")
        if path is None:
            continue
        written = _text(path).strip('"`')
        if alias is not None:
            if _text(alias) not in ("_", "."):
                names[_text(alias)] = written
        elif written in ("log", "fmt", "log/slog", "go.uber.org/zap", "sync"):
            names[written.rsplit("/", 1)[-1]] = written
    return names


def _package_clause(import_path: str, from_file: str) -> str | None:
    """The package name an unaliased import of ``import_path`` binds: read from the package
    clause of the repository's own package (through the nearest ``go.mod``), or a known
    SDK's documented name; None when neither tells."""
    from flag_cleanup import sdk_signatures

    for read in sdk_signatures.GO:
        if any(sdk_signatures.go_path_is(import_path, origin) for origin in read.origins):
            return sdk_signatures.GO_PACKAGE_NAMES.get(read.sdk)
    directory = Path(from_file).resolve().parent
    for parent in (directory, *directory.parents):
        mod = parent / "go.mod"
        if not mod.is_file():
            continue
        try:
            module = re.search(r"^\s*module\s+(\S+)", mod.read_text(encoding="utf-8"), re.M)
        except OSError:
            return None
        if module is None or not (import_path == module.group(1) or import_path.startswith(module.group(1) + "/")):
            return None
        package_dir = parent / import_path[len(module.group(1)):].lstrip("/")
        names: set[str] = set()
        for source in sorted(package_dir.glob("*.go")) if package_dir.is_dir() else ():
            if source.name.endswith("_test.go"):
                continue
            try:
                clause = re.search(r"^\s*package\s+(\w+)", source.read_text(encoding="utf-8"), re.M)
            except (OSError, UnicodeDecodeError):
                return None
            if clause is not None:
                names.add(clause.group(1))
        return names.pop() if len(names) == 1 else None
    return None


#: Go's generated-code marker naming a mock generator, in a file's leading comment.
_GENERATED_MOCK = re.compile(
    r"^//\s*Code generated\b[^\n]*\b(?:mockery|MockGen|mockgen|counterfeiter|moq)\b[^\n]*DO NOT EDIT\.\s*$", re.M
)


def _may_hold_function(spec: Node) -> bool:
    """Whether a ``var`` spec or struct field may hold a function value a call can run: a
    function type or a named type (which may be one), or a value that is a function
    literal, a name, a selector or a call. A ``bool``, string, number, pointer, slice, map or
    channel cannot be called."""
    written = spec.child_by_field_name("type")
    if written is not None:
        if written.type in ("pointer_type", "slice_type", "array_type", "map_type", "channel_type", "struct_type", "interface_type"):
            return False
        return _text(written) not in _NUMERIC and _text(written) != "string"
    value = spec.child_by_field_name("value")
    items = [] if value is None else [c for c in value.named_children if c.type != "comment"] if value.type == "expression_list" else [value]
    return any(v.type in ("func_literal", "identifier", "selector_expression", "call_expression", "index_expression") for v in items)


def _go_test_file(path: str, repo_dir: str) -> bool:
    """Whether Go never compiles ``path`` into a program: a ``_test.go`` file, or one under
    a ``testdata/`` directory."""
    from flag_cleanup import source_index

    file = Path(path)
    if file.name.endswith("_test.go"):
        return True
    try:
        relative = file.resolve().relative_to(Path(source_index.checkout_root(repo_dir)).resolve())
    except ValueError:
        relative = file
    return "testdata" in relative.parts[:-1]


def _returned_value(declaration_node: Node, declaration, profile=None) -> bool:
    """Whether ``v, … := read(…)`` hands the read's value back: ``v`` is never written
    again, and every ``return`` of the function returns ``v`` or a ``true``/``false``
    literal (an error path's default), at least one of them ``v``.

    Go's SDK reads return ``(bool, error)``, so ``v, err := client.BoolVariation(key, …)``
    then ``return v`` is how a read is returned."""
    left = declaration_node.child_by_field_name("left")
    names = [] if left is None else [c for c in left.named_children if c.type == "identifier"]
    if not names or _text(names[0]) == "_":
        return False
    value = _text(names[0])
    guard = _text(names[1]) if len(names) > 1 and _text(names[1]) != "_" else None
    body = declaration.body
    returned = 0
    for node in cross_file_keys.walk(body):
        if node.type == "func_literal":
            continue
        if node.type in ("assignment_statement", "short_var_declaration", "inc_statement", "dec_statement") and node.id != declaration_node.id:
            target = node.child_by_field_name("left") or (node.named_children[0] if node.named_children else None)
            if target is not None and any(c.type == "identifier" and _text(c) == value for c in cross_file_keys.walk(target)):
                return False
        if node.type == "unary_expression" and _text(node).startswith("&") and _text(node)[1:].strip() == value:
            return False
        if node.type == "return_statement":
            values = node.named_children[0] if node.named_children else None
            items = [] if values is None else ([c for c in values.named_children] if values.type == "expression_list" else [values])
            if len(items) != 1:
                return False
            if items[0].type == "identifier" and _text(items[0]) == value:
                returned += 1
            elif profile is not None and _early_return(profile, node, declaration, declaration_node):
                continue  # the read's own default, before it, on a client that cannot evaluate
            elif (items[0].type not in ("true", "false") and not _handle_plain(items[0], declaration)) or not _error_guarded(node, guard):
                return False  # a literal only on the read's error path
    return returned > 0


def _early_return(profile, node: Node, declaration, holder: Node) -> bool:
    """A ``return`` of :func:`flag_cleanup.go_bound_calls.early_return_allowed`, the read
    being ``holder``'s value."""
    from flag_cleanup import go_bound_calls

    right = holder.child_by_field_name("right")
    values = [] if right is None else right.named_children
    if len(values) != 1:
        return False
    return go_bound_calls.early_return_allowed(profile, node, declaration, values[0])


def _handle_read(node: Node, declaration) -> str | None:
    """``"key"`` or ``"plain"`` when ``node`` reads the judged typed handle through a
    proven getter or field (:func:`flag_cleanup.go_handle_keys.value_kind`)."""
    from flag_cleanup import go_handle_keys

    found = go_handle_keys.value_kind(node, declaration)
    return None if found is None else found[0]


def _handle_plain(node: Node, declaration) -> bool:
    """A plain (non-string) field of the judged handle, its default: a value as inert
    as a literal beside the read or on its error path."""
    return _handle_read(node, declaration) == "plain"


def _error_guarded(node: Node, guard: str | None) -> bool:
    """Whether ``node`` sits in the consequence of ``if <guard> != nil`` or ``if !<guard>``,
    ``guard`` being the read's second result (its error, or its ``ok``)."""
    if guard is None:
        return False
    parent = node.parent
    while parent is not None and parent.type != "if_statement":
        if parent.type in ("function_declaration", "method_declaration", "func_literal"):
            return False
        parent = parent.parent
    if parent is None:
        return False
    condition = parent.child_by_field_name("condition")
    consequence = parent.child_by_field_name("consequence")
    if condition is None or consequence is None or not (consequence.start_byte <= node.start_byte < consequence.end_byte):
        return False
    text = " ".join(_text(condition).split())
    return text in (f"{guard} != nil", f"!{guard}")


def _imports(root: Node, name: str) -> bool:
    """Whether a file imports a package bound to ``name`` (any import, of this checkout or not)."""
    for spec in import_specs(root):
        alias = spec.child_by_field_name("name")
        path = spec.child_by_field_name("path")
        bound = _text(alias) if alias is not None else (_text(path).strip('"`').rsplit("/", 1)[-1] if path is not None else "")
        if bound == name:
            return True
    return False


def _receiver_kind(written: Node) -> Node | None:
    """The type a receiver's declaration names: its written type, or the type of a
    ``T{…}``, ``&T{…}`` or ``new(T)`` value. None for any other value."""
    if written.type == "unary_expression":
        operand = written.child_by_field_name("operand")
        operator = written.child_by_field_name("operator")
        if operator is None or _text(operator) != "&" or operand is None:
            return None
        written = operand
    if written.type == "composite_literal":
        return written.child_by_field_name("type")
    if written.type == "call_expression":
        function = written.child_by_field_name("function")
        arguments = written.child_by_field_name("arguments")
        if function is not None and _text(function) == "new" and arguments is not None and arguments.named_children:
            return arguments.named_children[0]
        return None
    if written.type.endswith("_type") or written.type in ("type_identifier", "qualified_type"):
        return written
    return None


def _bare(kind: Node) -> Node:
    while kind.type in ("pointer_type", "parenthesized_type") and kind.named_children:
        kind = kind.named_children[-1]
    return kind


def _string_type(kind: Node) -> bool:
    """Whether a receiver's type holds or tests strings: a string, a slice, array or
    map, a channel or function, an empty interface, or a type of ``strings``,
    ``regexp``, ``bytes`` and their kin (``sync.Map`` included)."""
    kind = _bare(kind)
    if kind.type in ("slice_type", "array_type", "map_type", "channel_type", "function_type", "interface_type"):
        return True
    text = _text(kind)
    if text in ("string", "any") or text in _NUMERIC:
        return True
    if kind.type == "qualified_type":
        package = kind.child_by_field_name("package")
        name = kind.child_by_field_name("name")
        return (package is not None and _text(package) in _STRING_PACKAGES) or (
            name is not None and _text(name) == "Map" and package is not None and _text(package) == "sync"
        )
    return False


def _holds_string(written: Node) -> bool:
    """Whether a parameter of this written type can be handed a string literal: a
    ``string``, an empty interface, or a named type (which may be a string type)."""
    if written.type in ("pointer_type", "slice_type", "array_type", "map_type", "channel_type", "function_type", "struct_type"):
        return False
    if written.type == "interface_type":
        return not written.named_children
    text = _text(written)
    return text not in _NUMERIC


def _non_string_type(kind: Node, packages: "Packages", file: File) -> bool:
    """Whether a sibling of this type cannot be a string: a number, a bool, a pointer,
    ``context.Context``, or a struct this checkout declares."""
    if kind.type in ("pointer_type", "struct_type"):
        return True
    text = _text(kind)
    if text in _NUMERIC or text == "context.Context":
        return True
    resolved = packages.resolve_type(kind, file)
    return resolved is not None and packages.is_struct(resolved)


def _last_identifier(argument: Node) -> list[str]:
    """The name a key argument ends in (``K``, ``keys.K``), the only kind a constant can be."""
    last = argument
    if last.type == "selector_expression":
        last = last.child_by_field_name("field") or last
    return [_text(last)] if last.type in ("identifier", "field_identifier") else []


def _spells_key(argument: Node, key: str, constants: frozenset[str]) -> bool:
    if argument.type in ("interpreted_string_literal", "raw_string_literal"):
        return _text(argument)[1:-1] == key
    last = argument
    if last.type == "selector_expression":
        last = last.child_by_field_name("field") or last
    return last.type in ("identifier", "field_identifier") and _text(last) in constants
