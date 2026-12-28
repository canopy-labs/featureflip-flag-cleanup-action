"""A table read by a function's own parameter is read by the keys its callers pass.

:mod:`flag_cleanup.ts_table_reads` deletes a flag-keyed table entry only when
every read of the table names a key the run can read. ``FLAGS[key]`` inside

    export function useFlag(key: FlagKey) { return FLAGS[key].default; }

names no key on its own, but it reads exactly the keys the calls of ``useFlag``
pass. So such a read is proven when every reference to the function anywhere
in the checkout is proven, and this module decides that. Everything is a
whitelist; anything not proven keeps the table.

A key (a call's argument, a JSX attribute's value, or a table's index) is
proven when it is

* a string literal (no escape, no substitution), or a top-level ``const`` bound
  to one in the same module that nothing else there binds;
* a top-level ``const`` bound to ``vi.hoisted(() => 'literal')``;
* a named import of a top-level ``export const`` bound to a string literal in
  the module it resolves to; or
* a parameter of the top-level function the key sits in (``function F(key)``,
  ``function F({ flag })``, ``const F = (key) => …``): unshadowed, never written,
  with no default. The key is then whatever the callers of ``F`` pass in that
  slot, and ``F`` is proven the same way, recursively.

No key may be a member every object has (``valueOf``, ``__proto__``…): reading
one hands the table on.

A function is proven when it is declared at the top of a module (not a script,
whose names are global) with no ``eval``, ``Function``, ``with`` or
``arguments``, and every mention of its name is a comment, a type query, its
own declaration, a plain ``export { F }``, a call ``F(…)`` whose argument in the
slot is a proven key, or a JSX element ``<F flag={…}>`` (with no spread
attribute) whose attribute for the slot is one. An EXPORTED function is then
put to the importer proof of :mod:`flag_cleanup.ts_table_importers`, with that
same test for each use: every module that can load it is resolved and calls it
that way. A cycle (a function that forwards its own key to itself) adds no key
and is accepted.
"""

from __future__ import annotations

import re
from contextvars import ContextVar
from dataclasses import dataclass

from tree_sitter import Node

from flag_cleanup import source_bytes, ts_new, ts_syntax

_TRANSPARENT = frozenset(
    {"parenthesized_expression", "as_expression", "non_null_expression", "satisfies_expression", "type_assertion"}
)
_OBJECT_MEMBERS = frozenset(
    {
        "valueOf", "toString", "toLocaleString", "hasOwnProperty", "isPrototypeOf", "propertyIsEnumerable",
        "constructor", "__proto__", "__defineGetter__", "__defineSetter__", "__lookupGetter__", "__lookupSetter__",
    }
)
_FUNCTIONS = frozenset(
    {
        "function_declaration", "function_expression", "arrow_function", "method_definition",
        "generator_function", "generator_function_declaration", "function_signature",
    }
)


def _text(node: Node) -> str:
    return node.text.decode("utf-8", "replace")


def _peel(node: Node | None) -> Node | None:
    while node is not None and node.type in _TRANSPARENT and node.named_children:
        node = node.named_children[0]
    return node


def literal(node: Node | None) -> str | None:
    """The text a string literal spells, ``None`` for anything else."""
    node = _peel(node)
    if node is None:
        return None
    if any(c.type == "escape_sequence" for c in node.named_children):
        return None
    if node.type == "string":
        return "".join(_text(c) for c in node.named_children if c.type == "string_fragment")
    if node.type == "template_string" and not any(c.type == "template_substitution" for c in node.named_children):
        return _text(node)[1:-1]
    return None


@dataclass(frozen=True)
class Slot:
    """Where a function takes the key: its parameter ``index``, or the
    property ``prop`` of an object destructured there (``{ flag }``)."""

    index: int
    prop: str | None = None


#: The files the run rewrites (``orchestrate`` sets it for a flag's passes).
#: ``None``: every TS-family file of the checkout (a direct caller).
RUN_FILES: ContextVar[frozenset[str] | None] = ContextVar("ts_table_keys_run_files", default=None)


@dataclass(frozen=True)
class Folding:
    """The calls this run's rules fold: a configured accessor called by its
    bare name with the key in its slot, or a gate component with the key in
    its prop. A call passing the removed flag's key is accepted only there,
    in a file the run rewrites: the fold removes it, and one the rules leave
    still spells the key, which keeps the entry (``orchestrate``'s re-run
    without entry rules)."""

    slots: tuple[tuple[str, Slot], ...] = ()

    @classmethod
    def of(cls, accessors=(), gates=(), key_positions=None, negated_accessors=()) -> "Folding":
        from flag_cleanup import rule_synthesis

        everything = (*accessors, *negated_accessors)
        positions = {**rule_synthesis.positions_of(everything), **(key_positions or {})}
        found: set[tuple[str, Slot]] = set()
        for accessor in everything:
            name = rule_synthesis.plain_name(accessor)
            if not re.fullmatch(r"[A-Za-z_$][\w$]*", name):
                continue  # a member or chained accessor: a bare call is not it
            position = positions.get(name, 0)
            found.add((name, Slot(position) if isinstance(position, int) else Slot(0, position)))
        for gate in gates:
            if getattr(gate, "show", None) is None:
                found.add((gate.component, Slot(0, gate.prop)))
        return cls(tuple(sorted(found, key=lambda item: (item[0], item[1].index, item[1].prop or ""))))

    def folds(self, name: str, slot: Slot, path: str) -> bool:
        import os

        if (name, slot) not in self.slots:
            return False
        run = RUN_FILES.get()
        return run is None or os.path.realpath(path) in run


@dataclass(frozen=True)
class _Function:
    path: str
    name: str
    slot: Slot


def _is_module(root: Node) -> bool:
    return any(c.type in ("import_statement", "export_statement", "export_assignment") for c in root.children)


def _top_function(node: Node) -> tuple[Node, Node] | None:
    """``(the function node, its name node)`` of the outermost function ``node``
    sits in, when that function is declared at the top of the module:
    ``function F`` / ``export function F``, or ``const F = (…) => …`` /
    ``= function …`` in a top-level ``const``. ``None`` otherwise."""
    outermost = None
    current = node.parent
    while current is not None:
        if current.type in _FUNCTIONS:
            outermost = current
        current = current.parent
    if outermost is None:
        return None
    holder = outermost.parent
    if outermost.type == "function_declaration":
        statement = holder
        name = outermost.child_by_field_name("name")
    elif outermost.type in ("arrow_function", "function_expression") and holder is not None and holder.type == "variable_declarator":
        if holder.child_by_field_name("value") != outermost:
            return None
        name = holder.child_by_field_name("name")
        lexical = holder.parent
        if lexical is None or lexical.type != "lexical_declaration" or not any(c.type == "const" for c in lexical.children):
            return None
        statement = lexical.parent
    else:
        return None
    if statement is None or name is None or name.type != "identifier":
        return None
    if statement.type == "export_statement":
        statement = statement.parent
    if statement is None or statement.type != "program":
        return None
    return outermost, name


def _parameters(function: Node) -> list[Node]:
    single = function.child_by_field_name("parameter")
    if single is not None:
        return [single]
    parameters = function.child_by_field_name("parameters")
    return [c for c in parameters.named_children if c.type != "comment"] if parameters is not None else []


def _slot_of(function: Node, binding: Node) -> Slot | None:
    """The slot ``binding`` (an identifier node) takes in ``function``'s own
    parameters, or ``None`` when it is not one of them in a shape this reads."""
    for index, parameter in enumerate(_parameters(function)):
        pattern = parameter.child_by_field_name("pattern") if parameter.type in ("required_parameter", "optional_parameter") else parameter
        if parameter.type in ("required_parameter", "optional_parameter") and parameter.child_by_field_name("value") is not None:
            if binding.start_byte >= parameter.start_byte and binding.end_byte <= parameter.end_byte:
                return None  # a default is a key of its own
            continue
        if pattern is None:
            continue
        if pattern.id == binding.id:
            return Slot(index) if pattern.type == "identifier" else None
        if pattern.type == "object_pattern":
            for part in pattern.named_children:
                if part.type == "shorthand_property_identifier_pattern" and part.id == binding.id:
                    return Slot(index, _text(part))
                if part.type == "pair_pattern":
                    key, value = part.child_by_field_name("key"), part.child_by_field_name("value")
                    if value is not None and value.id == binding.id and key is not None and key.type == "property_identifier":
                        return Slot(index, _text(key))
    return None


class Prover:
    """Proves keys and functions over one checkout's parsed TS/JS files.

    ``files`` is ``{path: (source, root)}`` (:class:`ts_table_reads._Checkout`).
    Answers are kept for the prover's life, which is one question of
    :func:`flag_cleanup.ts_table_reads.holds`.
    """

    def __init__(
        self, repo_dir: str, files: dict[str, tuple[str, Node]], flag_key: str | None = None,
        folding: Folding | None = None,
    ) -> None:
        self.repo_dir = repo_dir
        self.files = files
        #: The key being removed: a key equal to it is proven only at a call
        #: the run folds (:class:`Folding`).
        self.flag_key = flag_key
        self.folding = folding or Folding()
        self._mocked: tuple[frozenset[str], tuple[str, ...]] | None = None
        self._proven: dict[_Function, str | None] = {}
        self._active: set[_Function] = set()
        #: What :func:`flag_cleanup.ts_table_importers.hold_reason` keeps across calls.
        self.importer_cache: dict = {}
        self._resolved: dict[tuple[str, str], str | None] = {}
        #: Calls accepted while proving each function: an exported one that
        #: nothing in the checkout calls is called from outside it.
        self._calls: dict[_Function, int] = {}
        #: The first caller this could not prove, for the reason it reports.
        self.first_failure: str | None = None

    def _show(self, path: str) -> str:
        import os

        return os.path.relpath(path, self.repo_dir)

    # --- keys -------------------------------------------------------------------

    def key(self, path: str, root: Node, node: Node | None, whole: bool = True, folds: bool = False) -> str | None:
        """Why ``node`` (in the file ``path``, parsed as ``root``) is not a
        proven key, else ``None``. ``whole``: ``root`` is the whole file (not a
        component's script block), so a top-level function in it can be found
        by its importers. ``folds``: the key is the slot of a call the run's
        rules fold, the only place the removed flag's own key is proven."""
        node = _peel(node)
        if node is None:
            return "no key is passed"
        spelled = literal(node)
        if spelled is not None:
            return self.spelled(spelled, folds)
        if node.type not in ("identifier", "shorthand_property_identifier"):
            return f"the key `{ts_new.plain(_text(node))[:40]}` is not a literal, a constant or a parameter"
        return self._name_key(path, root, node, whole, folds)

    def spelled(self, spelled: str, folds: bool = False) -> str | None:
        """Why the key ``spelled`` is not proven where it is passed, else ``None``."""
        if spelled in _OBJECT_MEMBERS:
            return f"the key `{spelled}` is a member every object has"
        if self.flag_key is not None and spelled == self.flag_key and not folds:
            return (
                f"it passes the removed flag's own key `{spelled}` where no read this run folds takes it, "
                "so the deleted entry would read as missing there"
            )
        return None

    def _name_key(self, path: str, root: Node, node: Node, whole: bool, folds: bool = False) -> str | None:
        """A key spelled as a name: the constant it is bound to, or the
        parameter of the top-level function it sits in."""
        name = _text(node)
        if _written(root, name):
            return f"`{name}` is written in {self._show(path)}"
        binding = _binding_of(root, node, name)
        if isinstance(binding, str):
            return f"`{name}` {binding} in {self._show(path)}"
        found = self._constant(path, root, binding)
        if found is not None:
            return self.spelled(found, folds)
        if binding.parent is not None and binding.parent.type == "import_specifier":
            return f"`{name}` is imported from a module where it is not a string constant this reads, or that a test mocks"
        top = _top_function(node)
        if top is None or not whole:
            return f"`{name}` is not a constant or a parameter of a top-level function"
        function, function_name = top
        if not (function.start_byte <= binding.start_byte < function.end_byte):
            return f"`{name}` is not a constant or a parameter of a top-level function"
        slot = _slot_of(function, binding)
        if slot is None:
            return f"`{name}` is not a parameter of `{_text(function_name)}` in a shape this reads (a default, a rest or a nested pattern)"
        if any(n.type == "identifier" and _text(n) == "arguments" for n in ts_syntax._walk(function)):
            return f"`{_text(function_name)}` reads `arguments`"
        return self.function(path, root, function_name, slot)

    def _constant(self, path: str, root: Node, binding: Node) -> str | None:
        """The string a binding is a constant for, else ``None``."""
        declarator = binding.parent
        if declarator is not None and declarator.type == "variable_declarator" and declarator.child_by_field_name("name") == binding:
            lexical = declarator.parent
            statement = lexical.parent if lexical is not None else None
            if statement is not None and statement.type == "export_statement":
                statement = statement.parent
            if (
                lexical is None or lexical.type != "lexical_declaration"
                or not any(c.type == "const" for c in lexical.children)
                or statement is None or statement.type != "program"
            ):
                return None
            value = declarator.child_by_field_name("value")
            spelled = literal(value)
            return spelled if spelled is not None else _hoisted(value)
        specifier = binding.parent
        if specifier is None or specifier.type != "import_specifier":
            return None
        imported = specifier.child_by_field_name("name")
        statement = specifier
        while statement is not None and statement.type != "import_statement":
            statement = statement.parent
        source = statement.child_by_field_name("source") if statement is not None else None
        spec = literal(source)
        if imported is None or spec is None:
            return None
        module = self.resolve(path, spec)
        if module is None or module not in self.files or self._mocked_module(module) or self._remapped(spec, module):
            return None  # a test that mocks the module chooses what the name holds
        _source, other = self.files[module]
        exported = _text(imported)
        for child in other.children:
            if child.type != "export_statement":
                continue
            declaration = child.child_by_field_name("declaration")
            if declaration is None or declaration.type != "lexical_declaration" or not any(c.type == "const" for c in declaration.children):
                continue
            for declarator in declaration.named_children:
                name = declarator.child_by_field_name("name") if declarator.type == "variable_declarator" else None
                if name is None or _text(name) != exported:
                    continue
                if len([b for b in ts_syntax.binding_nodes(other) if _text(b) == exported]) != 1 or _written(other, exported):
                    return None
                return literal(declarator.child_by_field_name("value"))
        return None

    def _remapped(self, spec: str, module: str) -> bool:
        """Whether a runner's alias or ``moduleNameMapper`` entry may send
        ``spec`` somewhere other than ``module`` (a stub of the keys module)."""
        import os

        from flag_cleanup import ts_table_importers

        aliases = self.importer_cache.get("aliases") or ts_table_importers._alias_state(self.repo_dir)
        self.importer_cache.setdefault("aliases", aliases)
        mapped = ts_table_importers._alias_files(spec, aliases, {})
        return mapped is None or any(os.path.realpath(m) != os.path.realpath(module) for m in mapped)

    def _mocked_module(self, module: str) -> bool:
        """Whether some ``vi.mock``/``jest.mock``-family call in the checkout may
        replace ``module``: its specifier resolves there, or to a file this
        cannot tell (a relative one naming nothing, a name an alias maps to
        code this cannot read)."""
        import os

        if self._mocked is None:
            from flag_cleanup import ts_table_importers

            found: set[str] = set()
            #: Files holding a mock of a module this cannot tell.
            unknown: list[str] = []
            aliases = self.importer_cache.get("aliases") or ts_table_importers._alias_state(self.repo_dir)
            self.importer_cache.setdefault("aliases", aliases)
            for path, (source, root) in self.files.items():
                if "mock" not in source and "Mock" not in source:
                    continue
                for node in ts_syntax._walk(root):
                    if node.type != "call_expression" or ts_table_importers._mock_api(node) is None:
                        continue
                    args = ts_table_importers._arguments(node)
                    spec = ts_table_importers.mock_specifier(args[0]) if args else None
                    if spec is None:
                        unknown.append(path)
                        continue
                    target = self.resolve(path, spec)
                    if target is not None:
                        found.add(target)
                        continue
                    if spec.startswith((".", "/")):
                        unknown.append(path)
                        continue
                    mapped = ts_table_importers._alias_files(spec, aliases, {})
                    if mapped is None:
                        unknown.append(path)
                    else:
                        found.update(os.path.realpath(m) for m in mapped)
            self._mocked = (frozenset(found), tuple(unknown))
        found, unknown = self._mocked
        if os.path.realpath(module) in found:
            return True
        # A computed specifier may be of any module, whatever package holds
        # the mock: even one that starts with a package name can climb out of
        # it (`pkg/../../app/flags`), and an undeclared name can reach a
        # hoisted workspace package.
        return bool(unknown)

    def resolve(self, path: str, spec: str) -> str | None:
        import os

        from flag_cleanup import cross_file_ts

        asked = (path, spec)
        if asked not in self._resolved:
            found = cross_file_ts._resolve(path, spec, cross_file_ts._stop_for(self.repo_dir), workspace=True, solution=True)
            self._resolved[asked] = os.path.realpath(found) if found else None
        return self._resolved[asked]

    # --- functions --------------------------------------------------------------

    def function(self, path: str, root: Node, name_node: Node, slot: Slot) -> str | None:
        """Why the function named by ``name_node`` (top-level in ``path``) is
        not proven to receive only proven keys in ``slot``, else ``None``."""
        import os

        asked = _Function(os.path.realpath(path), _text(name_node), slot)
        if asked in self._proven:
            return self._proven[asked]
        if asked in self._active:
            return None  # a cycle adds no key
        self._active.add(asked)
        try:
            why = self._function(asked, root, name_node)
        finally:
            self._active.discard(asked)
        self._proven[asked] = why
        return why

    def _function(self, asked: _Function, root: Node, name_node: Node) -> str | None:
        from flag_cleanup import ts_table_importers, ts_table_reads

        name = asked.name
        if not _is_module(root):
            return f"`{name}` is declared in a script file, whose top-level names are global"
        for node in ts_syntax._walk(root):
            if node.type == "with_statement":
                return f"`{name}`'s file uses `with`"
            if node.type == "identifier" and node.child_count == 0 and _text(node) in ("eval", "Function"):
                return f"`{name}`'s file uses `eval` or `Function`"
        if len([b for b in ts_syntax.binding_nodes(root) if _text(b) == name]) != 1:
            return f"`{name}` is bound more than once in {self._show(asked.path)}"
        # The file's own bytes, so a match's offset is a node's offset (a
        # BOM or leading whitespace comes before the root node).
        data = source_bytes.of(root)
        pattern = re.compile(rb"(?<![\w$])" + re.escape(name.encode("utf-8")) + rb"(?![\w$])")
        matches = {m.start() for m in pattern.finditer(data)}
        skipped = ts_table_reads.comment_ranges(root) + string_ranges(root)
        exported = _exported_plainly(name_node)
        if _default_export(name_node):
            # `import getFlag from './useFlag'`, `m.default(…)`: the callers
            # spell no name of the function, so none of them can be found.
            return f"`{name}` is the module's default export, whose callers this cannot follow"
        explained: set[int] = set()
        first: str | None = None
        for node in ts_syntax._walk(root):
            if node.type not in ("identifier", "property_identifier") or node.child_count or _text(node) != name:
                continue
            if node.id == name_node.id or node.type == "property_identifier" or ts_table_reads.type_only(node):
                explained.add(node.start_byte)
                continue
            parent = node.parent
            if parent is not None and parent.type == "export_specifier" and parent.child_by_field_name("name") == node:
                if parent.child_by_field_name("alias") is None:
                    exported = True
                    explained.add(node.start_byte)
                continue
            why = self.use(asked.path, root, node, asked.slot, whole=True)
            if why is None:
                explained.add(node.start_byte)
                self._calls[asked] = self._calls.get(asked, 0) + 1
            elif first is None:
                first = why
                self.first_failure = self.first_failure or why
        left = sorted(m for m in matches - explained if not any(a <= m < b for a, b in skipped))
        if left:
            return first or f"`{name}` is used in {self._show(asked.path)} in a way this cannot follow"
        elsewhere = self._spelled_elsewhere(asked.path, name)
        if elsewhere is not None:
            return elsewhere
        if not exported:
            return None
        from flag_cleanup import ts_barrels

        if ts_barrels.public_entry(asked.path):
            return f"`{name}` is exported from a package that may be published, whose callers this cannot see"
        other = ts_table_importers.hold_reason(
            self.repo_dir, self.files, asked.path, {name}, keys=self, use=self._importer_use(asked), cache=self.importer_cache
        )
        if other is not None:
            return f"`{name}` is exported and {other}"
        if not self._calls.get(asked):
            # Exported and called nowhere here: a framework, a script or
            # another repository calls it, with keys this cannot see.
            return f"`{name}` is exported and nothing in the repository calls it"
        return None

    def _spelled_elsewhere(self, declaring: str, name: str) -> str | None:
        """A spelling of ``name`` this cannot follow outside the declaring file:
        in a component's markup or an HTML file (a template can call what a
        script or an auto-import exposes), or in code of a module that neither
        imports nor declares the name (a global or an auto-import)."""
        import os
        from pathlib import Path

        from flag_cleanup import cross_file_ts, source_index, ts_table_reads

        from flag_cleanup.ts_exported_props import _Packages

        # Only where code could reach the declaring file: its own package, one
        # depending on it by name, or a file in no package. A global or an
        # auto-import lives in one build; a sibling package that does not
        # depend on this one is another build. Node resolves a relative path
        # across packages, so such a build can still load the function's
        # module by a computed path and expose it (`Object.assign(globalThis,
        # await import(…))`): it gets the module's exports only, and for an
        # exported function the importer proof below follows every computed
        # load, whatever package holds it.
        packages = self.importer_cache.setdefault("packages", _Packages(self.repo_dir))
        word = re.compile(r"(?<![\w$])" + re.escape(name) + r"(?![\w$])")
        for listed in source_index.files(self.repo_dir, frozenset((*source_index.COMPONENT_SUFFIXES, ".html", ".htm"))):
            location = listed.path if listed.path.is_absolute() else Path(self.repo_dir) / listed.path
            try:
                text = location.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                return f"{self._show(str(location))} cannot be read"
            if not packages.may_load(str(location), declaring):
                continue
            if word.search(cross_file_ts._component_view(str(location), text)):
                return f"`{name}` is spelled in {self._show(str(location))}, whose markup this does not read"
        for path, (source, root) in self.files.items():
            if os.path.realpath(path) == declaring or not word.search(source) or not packages.may_load(path, declaring):
                continue
            if _module_binds(root, name):
                continue
            skipped = ts_table_reads.comment_ranges(root) + string_ranges(root)
            for node in ts_syntax._walk(root):
                if (
                    node.type == "identifier" and node.child_count == 0 and _text(node) == name
                    and not ts_table_reads.type_only(node)
                    and not any(a <= node.start_byte < b for a, b in skipped)
                ):
                    return f"`{name}` is used in {self._show(path)} without an import (a global or an auto-import)"
        return None

    def _importer_use(self, asked: _Function):
        def use(unit, outer: Node, holder: Node) -> bool:
            if holder.type == "jsx_closing_element":
                return True
            why = self._call(unit.path, unit.root, outer, holder, asked.slot, unit.whole)
            if why is not None:
                self.first_failure = self.first_failure or why
                return False
            self._calls[asked] = self._calls.get(asked, 0) + 1
            return True

        return use

    def use(self, path: str, root: Node, node: Node, slot: Slot, whole: bool) -> str | None:
        """Why the mention ``node`` of a function is not a proven call, else ``None``."""
        outer = node
        while outer.parent is not None and outer.parent.type in _TRANSPARENT:
            outer = outer.parent
        holder = outer.parent
        if holder is None:
            return f"`{_text(node)}` is used in {self._show(path)} in a way this cannot follow"
        if holder.type == "jsx_closing_element":
            return None
        return self._call(path, root, outer, holder, slot, whole)

    def _call(self, path: str, root: Node, outer: Node, holder: Node, slot: Slot, whole: bool) -> str | None:
        why = self._call_reason(path, root, outer, holder, slot, whole)
        if why is None:
            return None
        import os

        where = os.path.relpath(path, self.repo_dir)
        line = holder.start_point[0] + 1
        return why if why.startswith("`" + _text(outer)) else f"`{_text(outer)}` in {where}:{line}: {why}"

    def _call_reason(self, path: str, root: Node, outer: Node, holder: Node, slot: Slot, whole: bool) -> str | None:
        name = _text(outer)
        if holder.type == "call_expression" and holder.child_by_field_name("function") == outer:
            if holder.child_by_field_name("arguments") is None:
                return f"`{name}` is called with a template in {self._show(path)}"
            arguments = [c for c in holder.child_by_field_name("arguments").named_children if c.type != "comment"]
            if any(a.type == "spread_element" for a in arguments[: slot.index + 1]):
                return f"`{name}` is called with a spread argument in {self._show(path)}"
            if slot.index >= len(arguments):
                return f"`{name}` is called without its key in {self._show(path)}"
            argument = arguments[slot.index]
            folds = self.folding.folds(name, slot, path)
            if slot.prop is None:
                return self.key(path, root, argument, whole, folds)
            argument = _peel(argument)
            if argument is None or argument.type != "object":
                return f"`{name}` is called with props that are not an object literal in {self._show(path)}"
            return self._property(path, root, argument, slot.prop, name, whole, folds)
        if holder.type in ("jsx_opening_element", "jsx_self_closing_element") and holder.child_by_field_name("name") == outer:
            if slot.index != 0 or slot.prop is None:
                return f"`{name}` is a component here but takes its key positionally"
            value = None
            found = False
            for attribute in holder.named_children:
                if attribute.type == "jsx_expression":
                    return f"`<{name}>` takes spread props in {self._show(path)}"
                if attribute.type != "jsx_attribute":
                    continue
                attribute_name = attribute.named_children[0] if attribute.named_children else None
                if attribute_name is None or _text(attribute_name) != slot.prop:
                    continue
                if found:
                    return f"`<{name}>` sets `{slot.prop}` twice in {self._show(path)}"
                found = True
                value = attribute.named_children[1] if len(attribute.named_children) > 1 else None
            if not found or value is None:
                return f"`<{name}>` is used without `{slot.prop}` in {self._show(path)}"
            if value.type == "jsx_expression":
                inner = [c for c in value.named_children if c.type != "comment"]
                value = inner[0] if len(inner) == 1 else None
            return self.key(path, root, value, whole, self.folding.folds(name, slot, path))
        return f"`{name}` is used in {self._show(path)} other than by a call (`{ts_new.plain(_text(holder))[:40]}`)"

    def _property(self, path: str, root: Node, props: Node, prop: str, name: str, whole: bool, folds: bool = False) -> str | None:
        value = None
        for member in props.named_children:
            if member.type == "comment":
                continue
            if member.type == "spread_element":
                return f"`{name}` is called with spread props in {self._show(path)}"
            if member.type == "pair":
                key = member.child_by_field_name("key")
                spelled = _text(key) if key is not None and key.type == "property_identifier" else literal(key)
                if spelled is None:
                    return f"`{name}` is called with a computed prop in {self._show(path)}"
                if spelled == prop:
                    if value is not None:
                        return f"`{name}` is called with `{prop}` twice in {self._show(path)}"
                    value = member.child_by_field_name("value")
            elif member.type == "shorthand_property_identifier" and _text(member) == prop:
                if value is not None:
                    return f"`{name}` is called with `{prop}` twice in {self._show(path)}"
                value = member
            elif member.type not in ("shorthand_property_identifier", "pair"):
                return f"`{name}` is called with props this cannot read in {self._show(path)}"
        if value is None:
            return f"`{name}` is called without `{prop}` in {self._show(path)}"
        return self.key(path, root, value, whole, folds)


def _module_binds(root: Node, name: str) -> bool:
    """Whether the module binds ``name`` itself: an import, or a binding
    outside every function (a declaration, a parameter of none)."""
    if _import_bindings(root, name):
        return True
    functions = [n for n in ts_syntax._walk(root) if n.type in _FUNCTIONS]
    return any(
        _text(b) == name and not any(_inside(b, f) for f in functions) for b in ts_syntax.binding_nodes(root)
    ) or any(
        n.type in ("function_declaration", "generator_function_declaration", "class_declaration")
        and (k := n.child_by_field_name("name")) is not None and _text(k) == name
        for n in root.named_children + [c.child_by_field_name("declaration") for c in root.named_children if c.type == "export_statement" and c.child_by_field_name("declaration") is not None]
    )


def _inside(node: Node, outer: Node) -> bool:
    return outer.start_byte <= node.start_byte and node.end_byte <= outer.end_byte


def _binding_of(root: Node, node: Node, name: str) -> Node | str:
    """The one binding ``node`` (a use of ``name``) refers to, or why there is
    not exactly one this can tell.

    Inside a function, any binding of the name within the OUTERMOST function
    around the use is the candidate, and there must be one: two (a parameter
    and a local, a closure's own) could be either. With none there, the
    binding is the module's: the one binding of the name outside every
    function (an import, a top-level declaration)."""
    outermost = None
    current = node.parent
    while current is not None:
        if current.type in _FUNCTIONS:
            outermost = current
        current = current.parent
    every = {b.id: b for b in ts_syntax.binding_nodes(root) if _text(b) == name}
    for b in _import_bindings(root, name):
        every[b.id] = b
    # An import specifier's imported name is not a local binding when aliased.
    every = {
        k: b for k, b in every.items()
        if not (b.parent is not None and b.parent.type == "import_specifier" and b.parent.child_by_field_name("alias") not in (None, b))
    }
    if outermost is not None:
        inner = [b for b in every.values() if _inside(b, outermost)]
        if len(inner) == 1:
            return inner[0]
        if inner:
            return f"is bound {len(inner)} times in the function it is used in"
    functions = [n for n in ts_syntax._walk(root) if n.type in _FUNCTIONS]
    module = [b for b in every.values() if not any(_inside(b, f) for f in functions)]
    if len(module) != 1:
        return f"is bound {len(module)} times at the top of the module" if module else "is not bound"
    return module[0]


def _import_bindings(root: Node, name: str) -> list[Node]:
    """The local names a module's imports bind, spelled ``name``."""
    found: list[Node] = []
    for node in ts_syntax._walk(root):
        if node.type == "import_specifier":
            local = node.child_by_field_name("alias") or node.child_by_field_name("name")
            if local is not None and _text(local) == name:
                found.append(local)
        elif node.type in ("import_clause", "namespace_import", "import_require_clause"):
            for part in node.named_children:
                if part.type == "identifier" and _text(part) == name:
                    found.append(part)
    # `binding_nodes` counts an import specifier's imported name; drop it there.
    return found


def _written(root: Node, name: str) -> bool:
    """Whether ``name`` is incremented or decremented anywhere in the module (an
    assignment already counts as a second binding)."""
    for node in ts_syntax._walk(root):
        if node.type == "update_expression":
            target = _peel(node.child_by_field_name("argument"))
            if target is not None and target.type == "identifier" and _text(target) == name:
                return True
    return False


def _hoisted(value: Node | None) -> str | None:
    """``vi.hoisted(() => 'literal')``: the literal, else ``None``."""
    value = _peel(value)
    if value is None or value.type != "call_expression":
        return None
    function = value.child_by_field_name("function")
    if function is None or _text(function) != "vi.hoisted":
        return None
    arguments = value.child_by_field_name("arguments")
    args = [c for c in arguments.named_children if c.type != "comment"] if arguments is not None else []
    if len(args) != 1 or args[0].type != "arrow_function":
        return None
    body = args[0].child_by_field_name("body")
    return literal(body) if body is not None and body.type != "statement_block" else None


def string_ranges(root: Node, shift: int = 0) -> list[tuple[int, int]]:
    """Byte ranges of string and regex literal text, moved by ``shift``: a
    name spelled in it is text, not a reference. A template's substitutions
    are code and stay out. Only in a parse with no error: JSX read by a
    grammar without it lexes as a regex (``<i>{x}</i> && <b>{f[k]}</b>`` holds
    ``/i> && <b>{f[k]}</``) or a string (``<b>it's {f[k]} Bob's</b>``), and so
    may any code a parse went wrong on, so there no text is skipped."""
    if root.has_error:
        return []
    return [
        (n.start_byte + shift, n.end_byte + shift)
        for n in ts_syntax._walk(root)
        if n.type in ("string", "regex")
        or (n.type == "string_fragment" and n.parent is not None and n.parent.type == "template_string")
    ]


def _default_export(name_node: Node) -> bool:
    """``export default function F`` / ``export default (…) => …`` around ``name_node``."""
    current = name_node.parent
    while current is not None and current.type != "program":
        if current.type == "export_statement":
            return any(c.type == "default" for c in current.children)
        current = current.parent
    return False


def _exported_plainly(name_node: Node) -> bool:
    """``export function F`` / ``export const F = …``."""
    current = name_node.parent
    while current is not None and current.type != "program":
        if current.type == "export_statement":
            return True
        current = current.parent
    return False
