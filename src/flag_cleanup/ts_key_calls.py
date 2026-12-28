"""Whether a test's ``expect(m).toHaveBeenCalledWith('k')`` is about something
other than the flag (TypeScript and JavaScript).

A removal takes away every read of the key, so an assertion that a double saw
the key refuses (:func:`ts_expectations.called_with_key`). But a key can be an
ordinary word: ``expect(knex).toHaveBeenCalledWith('orders')`` names a table.
Such an assertion is set aside only when every call that can reach ``m`` is
found, and each either spells other arguments or spells the expected ones as
literals in a file the removal does not touch. Then no call handing on a key
(the accessor's own, or one of a client it forwards to) can be what satisfied
the assertion, and the call that did is still there.

The calls are all found in two cases only:

- ``m`` is a named import of a package the test's own ``package.json``
  declares, replaced (if at all) by a fresh mock, and nothing in the checkout
  takes that name for anything but calling it (:func:`_imported`);
- ``m`` is a ``const`` of the test holding a fresh mock, handed only to
  functions whose source is found and which only call it (:func:`_local`).

Everything else (a mock stored in an object, spied on, renamed, returned,
passed to a constructor) is not set aside, and the flag is refused.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from pathlib import Path

from tree_sitter import Node

from flag_cleanup import source_index, ts_new, ts_scope, ts_syntax
from flag_cleanup.ts_test_files import RUNNER_NAME, declared_by_version, package_name
from flag_cleanup.ts_trusted_reads import _arguments, _bare, _constant, _in_type, _text, _walk, _written

_MATCHER = re.compile(r"\AtoHaveBeen(?:Last|Nth)?CalledWith\Z|\AtoHaveBeenCalledExactlyOnceWith\Z")
_SPECIFIER = re.compile(r"['\"`]([^'\"`\s]+)['\"`]")
_FUNCTIONS = frozenset({"arrow_function", "function_expression", "function", "function_declaration", "method_definition"})
#: What puts one module in another's place: a mock, a runner's or a bundler's alias.
_REPLACES = re.compile(r"(?i)mock|alias|moduleNameMapper|proxyquire|rewire|testdouble|\btd\.replace")
_DECLARES = _FUNCTIONS | {
    "variable_declarator", "pair", "assignment_expression", "public_field_definition", "field_definition"
}
_SUFFIXES = frozenset("." + e.rsplit(".", 1)[-1] for e in ts_scope.FAMILY_EXTENSIONS)
#: A string whose content is known, or ``None`` for anything else.
_UNKNOWN = None

#: What a call hands over: each argument's literal text, ``None`` where it
#: cannot be told; or ``None`` when even their number cannot.
Handed = "tuple[str | None, ...] | None"


def _literal(node: Node) -> str | None:
    if node.type in ("string", "template_string") and not any(
        c.type in ("template_substitution", "escape_sequence") for c in node.named_children
    ):
        return "s" + _text(node)[1:-1]
    return "n" + _text(node) if node.type in ("number", "true", "false", "null") else _UNKNOWN


def _handed(call: Node):
    arguments = _arguments(call)
    if call.child_by_field_name("arguments") is None or any(a.type == "spread_element" for a in arguments):
        return None
    return tuple(_literal(a) for a in arguments)


class Judge:
    """Answers for one removal: ``changed`` maps the resolved path of each
    file it touched or deleted to the text it had before."""

    def __init__(self, repo_dir: str, changed: Mapping[str, str], accessors: Iterable[str] = ()) -> None:
        self.root = source_index.checkout_root(repo_dir)
        self.changed = changed
        self.files = ts_scope.Files(self.root)
        #: The flag's accessors, by name.
        self.accessors = frozenset(re.split(r"[.\[{]", a.rsplit(".", 1)[-1], maxsplit=1)[0] for a in accessors)
        #: ``(path, line, text)`` of each assertion left standing.
        self.kept: list[tuple[str, int, str]] = []
        self._sites: dict[tuple[str, str], list[tuple[str, Node]] | None] = {}
        self._kept_answers: dict[tuple[str, str], bool] = {}

    def unrelated(self, path: str, assertion: Node) -> bool:
        """Whether ``assertion``, a called-with matcher spelling the flag's
        key in the test ``path``, cannot be about a call the removal takes."""
        path = str(Path(path).resolve())
        file = self.files.file(path)
        function = assertion.child_by_field_name("function")
        if file is None or file.root.has_error or function is None or path in self.changed:
            return False
        if not _MATCHER.match(_text(function.child_by_field_name("property"))):
            return False
        nth = _text(function.child_by_field_name("property")).startswith("toHaveBeenNth")
        subject = _subject(function.child_by_field_name("object"))
        expected = _handed(assertion)
        if subject is None or expected is None:
            return False
        expected = expected[1:] if nth else expected
        if not expected or None in expected:
            return False
        bound = file.binding_of(subject)
        if bound is None:
            return False
        sites = self._imported(subject, file) if file.import_of(_text(subject)) is not None else self._local(bound, file)
        if sites is None:
            return False
        kept = 0
        for where, call in sites:
            handed = _handed(call)
            if handed is None:
                return False
            if len(handed) != len(expected) or any(h is not None and h != e for h, e in zip(handed, expected)):
                continue  # it hands something else over
            if None in handed:
                return False  # it may hand on a key
            home = self.files.file(where)
            if home is None or self._declares_accessor(home) or not self._still_called(call, home):
                return False
            kept += 1
        if not kept:
            return False
        self.kept.append((path, assertion.start_point[0] + 1, ts_new.plain(" ".join(_text(assertion).split()))[:200]))
        return True

    def _declares_accessor(self, file: ts_scope.File) -> bool:
        """Whether ``file`` declares a function of an accessor's name: a call
        in it may be the flag read's own, made only for the key."""
        for node in _walk(file.root):
            label = node.child_by_field_name("name") or node.child_by_field_name("key")
            if node.type == "assignment_expression":
                left = node.child_by_field_name("left")
                label = left.child_by_field_name("property") if left.type == "member_expression" else left
            if (
                node.type in _DECLARES and _text(label).strip("'\"") in self.accessors
            ):
                return True
        return False

    def _still_called(self, call: Node, home: ts_scope.File) -> bool:
        """Whether something this removal leaves alone may still run ``call``:
        the function around it is named in some file it did not change."""
        current = call.parent
        name = ""
        while current is not None:
            if current.type in _FUNCTIONS:
                label = current.child_by_field_name("name")
                holder = current.parent
                if label is None and holder is not None:
                    label = holder.child_by_field_name("name") or holder.child_by_field_name("key")
                name = _text(label) or name
            current = current.parent
        if not name:
            return True  # run when its module loads
        word = re.compile(rf"(?<![\w$]){re.escape(name)}(?![\w$])")
        elsewhere = [
            s for s in source_index.files(self.root, _SUFFIXES | set(source_index.COMPONENT_SUFFIXES))
            if s.resolved != home.path and word.search(s.path.read_text(encoding="utf-8", errors="replace"))
        ]
        return any(s.resolved not in self.changed for s in elsewhere) or not elsewhere and len(word.findall(_text(home.root))) > 1

    def _replaced(self, module: ts_scope.File, test: ts_scope.File) -> bool:
        """Whether some file may put another module in ``module``'s place, or
        another function in place of one of its own, while ``test`` runs: its
        path is spelled other than to load it, in the test or in a file that
        mocks or aliases modules and is not named for the runner."""
        home = Path(module.path)
        if any((home.parent / "__mocks__" / f"{home.name.split('.', 1)[0]}{e}").exists() for e in ts_scope.FAMILY_EXTENSIONS):
            return True
        stem = home.name.split(".", 1)[0]
        ends = {home.parent.name, ".", ".."} if stem == "index" else {stem}
        for source in source_index.files(self.root, _SUFFIXES):
            if source.resolved != test.path and RUNNER_NAME.search(source.resolved):
                continue
            try:
                text = source.path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                return True
            if source.resolved != test.path and not _REPLACES.search(text):
                continue
            # A file that mocks may name it by an alias of any spelling.
            mocks = re.search(r"(?i)mock", text) is not None
            if not self._spells(source.resolved, text, home, ends, mocks):
                continue
            file = self.files.file(source.resolved)
            if file is None or file.root.has_error:
                return True
            for node in _walk(file.root):
                if node.type not in ("string", "template_string") or _in_type(node):
                    continue
                if self._spells(source.resolved, _text(node), home, ends, mocks) and not _plain_load(node):
                    return True
        return False

    def _replaced_in(self, module: ts_scope.File, name: str, test: ts_scope.File) -> bool:
        """Whether ``test`` may put another function in place of the export
        ``name`` of ``module`` (``vi.spyOn(q, 'count')``): it does more with
        the module as a whole than read its members."""
        spaces = {
            i.local for i in test.imports
            if i.imported in (None, "=") and i.module is not None and str(Path(i.module).resolve()) == module.path
        }
        for node in _walk(test.root):
            if node.type not in ("string", "template_string") or _in_type(node) or not _plain_load(node):
                continue
            call = node.parent.parent if node.parent.type == "arguments" else None
            if call is None:
                continue  # a static import, whose names are above
            found = ts_scope.resolve(test.path, _text(node)[1:-1], self.root)
            if found is None or str(Path(found).resolve()) != module.path:
                continue
            while call.parent is not None and call.parent.type in ("await_expression", "parenthesized_expression", "as_expression"):
                call = call.parent
            holder = call.parent
            if holder is None or holder.type != "variable_declarator":
                if holder is None or _text(holder).endswith(".then") or holder.type not in ("expression_statement", "member_expression") or _written(holder):
                    return True
            elif holder.child_by_field_name("name").type == "identifier":
                spaces.add(_text(holder.child_by_field_name("name")))
        return any(_writes_members(test, space, frozenset({name}), name) for space in spaces)

    def _spells(self, reader: str, text: str, home: Path, ends: set[str], mocks: bool) -> bool:
        for spec in set(_SPECIFIER.findall(text)):
            last = re.sub(r"\.[cm]?[jt]sx?\Z", "", spec.rstrip("/").rsplit("/", 1)[-1])
            if last not in ends and not mocks:
                continue
            found = ts_scope.resolve(reader, spec, self.root)
            if found is not None and str(Path(found).resolve()) == str(home) or found is None and last in ends and "/" in spec and not spec.endswith("/") and (
                _may_be_path(spec, home) and not declared_by_version(reader, spec, self.root)
            ):
                return True
        return False

    # --- a name a package exports ---------------------------------------------------

    def _imported(self, subject: Node, file: ts_scope.File) -> list[tuple[str, Node]] | None:
        imported = file.import_of(_text(subject))
        if (
            imported is None or imported.imported != imported.local or imported.imported == "default"
            or imported.module is not None or imported.specifier is None
            or not declared_by_version(file.path, imported.specifier, self.root)
        ):
            return None
        name, package = imported.local, imported.specifier
        if not _freshly_mocked(file.root, package, name):
            return None
        key = (name, package)
        if key not in self._sites:
            self._sites[key] = self._calls_of(name, package)
        return self._sites[key]

    def _calls_of(self, name: str, package: str) -> list[tuple[str, Node]] | None:
        """Every call of ``name``, a named export of ``package``, on any
        receiver, in the checkout; ``None`` when some file takes the name, or
        the whole package, for something that is not read here."""
        found: list[tuple[str, Node]] = []
        if any(
            f"/__mocks__/{package}" in s.path.as_posix() for s in source_index.files(self.root, _SUFFIXES)
        ):
            return None  # a mock the runner puts in the package's place by itself
        word = re.compile(rf"(?<![\w$]){re.escape(name)}(?![\w$])")
        if any(word.search(before) for before in self.changed.values()):
            return None  # the removal may have taken a call of it
        for source in source_index.files(self.root, _SUFFIXES | set(source_index.COMPONENT_SUFFIXES)):
            try:
                text = source.path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                return None
            loads = package in text
            if not (loads or word.search(text)):
                continue
            if not str(source.path).endswith(ts_scope.FAMILY_EXTENSIONS):
                return None  # a component file, not parsed here
            file = self.files.file(source.resolved)
            if file is None or file.root.has_error:
                return None
            if loads and _takes_whole(file, package):
                return None
            for node in _walk(file.root):
                if node.type in ("string", "string_fragment") and _text(node).strip("'\"`") == name:
                    return None  # `lib['name']`, `spyOn(lib, 'name')`
                if not node.type.endswith("identifier") and node.type not in (
                    "shorthand_property_identifier_pattern", "shorthand_property_identifier"
                ) or _text(node) != name:
                    continue
                use = _use(node)
                if use is None:
                    return None
                if use:
                    found.append((source.resolved, use[0]))
        return found

    # --- a mock the test makes --------------------------------------------------------

    def _local(self, bound: Node, file: ts_scope.File) -> list[tuple[str, Node]] | None:
        declarator = bound.parent
        if (
            declarator is None or declarator.type != "variable_declarator" or not _constant(declarator)
            or declarator.child_by_field_name("name") != bound
            or not _fresh(declarator.child_by_field_name("value"), file)
        ):
            return None
        found: list[tuple[str, Node]] = []
        name = _text(bound)
        for node in _walk(file.root):
            if node == bound or not node.type.endswith("identifier") and node.type != "shorthand_property_identifier":
                continue
            if _text(node) != name or node.type in ("property_identifier", "type_identifier"):
                continue
            meant = file.binding_of(node)
            if meant is None:
                return None
            if meant != bound:
                continue  # another test's mock of the same name
            use = _use(node)
            if use is not None:
                found += [(file.path, call) for call in use]
                continue
            called = self._called_by(node, file)
            if called is None:
                return None
            found += called
        return found

    def _called_by(self, use: Node, file: ts_scope.File) -> list[tuple[str, Node]] | None:
        """The calls a function makes of ``use``, handed to it by position."""
        holder = use.parent
        call = holder.parent if holder is not None and holder.type == "arguments" else None
        if call is None or call.type != "call_expression":
            return None
        arguments = _arguments(call)
        index = arguments.index(use)
        if any(a.type == "spread_element" for a in arguments[:index]):
            return None
        self._passed = {}
        target = self._function(call.child_by_field_name("function"), file, 0)
        if target is None:
            return None
        function, home = target
        if home.path in self.changed or any(
            self._replaced(m, file) or self._replaced_in(m, name, file) for (_path, name), m in self._passed.items()
        ):
            return None
        if any(n.type == "identifier" and _text(n) == "arguments" for n in _walk(function)):
            return None
        single = function.child_by_field_name("parameter")
        listed = function.child_by_field_name("parameters")
        parameters = [single] if single is not None else [
            p for p in (listed.named_children if listed is not None else []) if p.type != "comment"
        ]
        if any("rest_pattern" in (p.type, _text_type(p)) for p in parameters):
            return None
        if index >= len(parameters):
            return []
        parameter = parameters[index]
        if parameter.type in ("required_parameter", "optional_parameter"):
            if parameter.child_by_field_name("value") is not None:
                return None
            parameter = parameter.child_by_field_name("pattern")
        if parameter is None or parameter.type != "identifier":
            return None
        name = _text(parameter)
        if len(ts_scope.bindings(function, name)) != 1:
            return None
        found: list[tuple[str, Node]] = []
        for node in _walk(function):
            if node == parameter or _text(node) != name:
                continue
            if node.type not in ("identifier", "shorthand_property_identifier"):
                continue
            use_ = _use(node)
            if use_ is None:
                return None
            found += [(home.path, c) for c in use_]
        return found

    def _function(self, node: Node | None, file: ts_scope.File, depth: int) -> tuple[Node, ts_scope.File] | None:
        found = self._value(node, file, depth)
        return found if found is not None and found[0].type in _FUNCTIONS else None

    def _value(self, node: Node | None, file: ts_scope.File, depth: int) -> tuple[Node, ts_scope.File] | None:
        """The literal ``node`` holds: a function or an object, followed
        through ``const`` names, members of object literals and imports."""
        node = _bare(node)
        if node is None or depth > 8:
            return None
        if node.type in _FUNCTIONS or node.type == "object":
            return node, file
        if node.type == "identifier":
            bound = file.binding_of(node)
            if bound is None:
                return None
            imported = file.import_of(_text(node))
            if imported is not None:
                module = self.files.file(imported.module) if imported.module is not None else None
                if module is None or imported.imported in (None, "="):
                    return None
                self._passed[module.path, imported.imported] = module
                held = self._exported(module, imported.imported, depth + 1)
                if held is not None and held[0].type == "object" and not self._kept(module.path, imported.imported, _functions_of(held[0])):
                    return None
                return held
            holder = bound.parent
            if holder is not None and holder.type == "function_declaration":
                return None if _rewritten(file.root, _text(bound)) else (holder, file)
            if (
                holder is None or holder.type != "variable_declarator" or not _constant(holder)
                or holder.child_by_field_name("name") != bound
            ):
                return None
            return _unless_changed(self._value(holder.child_by_field_name("value"), file, depth + 1), node, file)
        if node.type != "member_expression":
            return None
        name = _text(node.child_by_field_name("property"))
        held = self._value(node.child_by_field_name("object"), file, depth + 1)
        if held is None or held[0].type != "object":
            return None
        matches: list[Node] = []
        for part in held[0].named_children:
            if part.type == "comment":
                continue
            label = part.child_by_field_name("key" if part.type == "pair" else "name")
            if part.type not in ("pair", "method_definition") or label is None or label.type != "property_identifier":
                return None
            if _text(label) == name:
                matches.append(part)
        if len(matches) != 1:
            return None
        part = matches[0]
        return self._value(part.child_by_field_name("value") if part.type == "pair" else part, held[1], depth + 1)

    def _exported(self, module: ts_scope.File, name: str, depth: int) -> tuple[Node, ts_scope.File] | None:
        for statement in module.root.named_children:
            if statement.type != "export_statement":
                continue
            default = any(c.type == "default" for c in statement.children)
            declaration = statement.child_by_field_name("declaration")
            if name == "default":
                if default:
                    value = statement.child_by_field_name("value")
                    return self._value(value, module, depth) if value is not None else None
            elif declaration is not None and not default:
                if declaration.type == "function_declaration" and _text(declaration.child_by_field_name("name")) == name:
                    return None if _rewritten(module.root, name) else (declaration, module)
                for part in declaration.named_children:
                    if (
                        part.type == "variable_declarator" and _text(part.child_by_field_name("name")) == name
                        and any(c.type == "const" for c in declaration.children)
                    ):
                        return self._value(part.child_by_field_name("value"), module, depth)
        return None

    def _may_load(self, reader: str, text: str, home: str, package: str | None) -> bool:
        """Whether some string in ``text`` names the module ``home``: asked of
        the text, so a file that does not parse is asked too."""
        stem = Path(home).name.split(".", 1)[0]
        ends = {stem, Path(home).parent.name, ".", "..", ""} if stem == "index" else {stem}
        for spec in set(_SPECIFIER.findall(text)):
            if package is not None and (spec == package or spec.startswith(package + "/")):
                return True
            last = re.sub(r"\.[cm]?[jt]sx?\Z", "", spec.rsplit("/", 1)[-1])
            if last in ends and _loads_module(ts_scope.resolve(reader, spec, self.root), None, home, None):
                return True
        return False

    def _kept(self, module: str, exported: str, functions: frozenset[str]) -> bool:
        """Whether no file of the checkout may write the members of the
        object ``module`` exports as ``exported``: every name bound to it,
        there or through a re-export, only has its members read."""
        key = (module, exported)
        if key in self._kept_answers:
            return self._kept_answers[key]
        pending, seen = [key], {key}
        declaring = self.files.file(module)
        answer = declaring is not None and _exported_once(declaring.root, exported)
        while pending and answer:
            home, name = pending.pop()
            package = package_name(home, self.root)
            for source in source_index.files(self.root, _SUFFIXES):
                try:
                    text = source.path.read_text(encoding="utf-8")
                except (OSError, UnicodeDecodeError):
                    answer = False
                    break
                if source.resolved == home or not self._may_load(source.resolved, text, home, package):
                    continue
                file = self.files.file(source.resolved)
                if file is None or file.root.has_error:
                    answer = False
                    break
                for target in _reexported(file, home, name, package, self.root):
                    if target is None:
                        answer = False
                    elif (target := (source.resolved, target)) not in seen:
                        seen.add(target)
                        pending.append(target)
                for imported in file.imports:
                    if imported.type_only or not _loads_module(imported.module, imported.specifier, home, package):
                        continue
                    if imported.imported == name:
                        answer = answer and not _writes_members(file, imported.local, functions)
                    elif imported.imported in (None, "="):
                        answer = answer and not _writes_members(file, imported.local, functions, name)
                if not answer:
                    break
        self._kept_answers[key] = answer
        return answer


def _may_be_path(spec: str, home: Path) -> bool:
    """Whether a specifier nothing resolves can be ``home``'s: past an alias
    of one name (or ``@scope/name``), it ends as the path of the file does."""
    named = [p for p in re.sub(r"\.[cm]?[jt]sx?\Z", "", spec).split("/") if p not in (".", "..", "")]
    own = [*home.parts[:-1], home.name.split(".", 1)[0]]
    own = own[:-1] if own[-1] == "index" and named[-1:] != ["index"] else own
    return any(
        not (tail := named[cut:]) or own[-len(tail):] == tail
        for cut in (0, 1, *([2] if named and named[0].startswith("@") else []))
        if cut <= len(named)
    )


def _rewritten(root: Node, name: str) -> bool:
    """Whether the module assigns its own function ``name`` something else."""
    from flag_cleanup.ts_sync_exports import _pattern_write

    return any(
        n.type in ("identifier", "shorthand_property_identifier_pattern") and _text(n) == name and (
            _written(n) and n.parent.type != "pair_pattern" or _pattern_write(n)
        )
        for n in _walk(root)
    )


def _text_type(parameter: Node) -> str:
    pattern = parameter.child_by_field_name("pattern")
    return pattern.type if pattern is not None else ""


def _subject(chain: Node | None) -> Node | None:
    """``m`` of ``expect(m)`` or ``expect(vi.mocked(m))``, nothing between."""
    if chain is None or chain.type != "call_expression" or _text(chain.child_by_field_name("function")) != "expect":
        return None
    arguments = _arguments(chain)
    node = _bare(arguments[0]) if len(arguments) == 1 else None
    if node is not None and node.type == "call_expression" and _mocked(node):
        inner = _arguments(node)
        node = _bare(inner[0]) if len(inner) == 1 else None
    return node if node is not None and node.type == "identifier" else None


def _mocked(call: Node) -> bool:
    return _text(call.child_by_field_name("function")) in ("vi.mocked", "jest.mocked")


def _use(node: Node) -> list[Node] | None:
    """What a use of a watched name does: the call it is the callee of, ``[]``
    for a use that hands it nowhere (a type, an import, ``expect(m)``,
    ``m.mock…``, a fresh mock declared under the name), ``None`` for any other."""
    if node.type == "type_identifier" or _in_type(node):
        return []
    parent = node.parent
    if parent is None:
        return None
    if parent.type == "import_specifier":
        return [] if parent.child_by_field_name("alias") is None else None
    if parent.type in ("method_definition", "method_signature", "property_signature", "function_declaration"):
        return [] if parent.child_by_field_name("name") == node else None
    if parent.type == "pair" and parent.child_by_field_name("key") == node:
        value = parent.child_by_field_name("value")
        return [] if value is not None and (value.type in _FUNCTIONS or _mock_call(value)) else None
    held = node
    if parent.type == "member_expression" and parent.child_by_field_name("property") == node:
        held, parent = parent, parent.parent
        if parent is None:
            return None
    if parent.type == "call_expression" and parent.child_by_field_name("function") == held:
        return [parent]
    if parent.type == "member_expression" and parent.child_by_field_name("object") == held:
        return [] if re.match(r"mock(?:[A-Z]\w*)?\Z", _text(parent.child_by_field_name("property"))) and not _written(
            parent
        ) else None
    if parent.type == "arguments" and parent.parent is not None and parent.parent.type == "call_expression":
        call = parent.parent
        if _text(call.child_by_field_name("function")) == "expect":
            return []
        if _mocked(call):
            outer = call.parent
            if outer is not None and outer.type == "member_expression":
                return [] if _text(outer.child_by_field_name("property")).startswith("mock") else None
            return _use_of_mocked(call)
    return None


def _use_of_mocked(call: Node) -> list[Node] | None:
    holder = call.parent
    outer = holder.parent if holder is not None and holder.type == "arguments" else None
    return [] if outer is not None and _text(outer.child_by_field_name("function")) == "expect" else None


def _mock_call(node: Node | None) -> bool:
    """``vi.fn()``/``jest.fn()``, with ``.mockX(…)`` calls after it."""
    node = _bare(node)
    while node is not None and node.type == "call_expression":
        function = node.child_by_field_name("function")
        if _text(function) in ("vi.fn", "jest.fn"):
            return True
        if (
            function is None or function.type != "member_expression"
            or not _text(function.child_by_field_name("property")).startswith("mock")
        ):
            return False
        node = _bare(function.child_by_field_name("object"))
    return False


def _fresh(value: Node | None, file: ts_scope.File) -> bool:
    """Whether ``value`` is a mock nothing else holds: ``vi.fn()``, or a call
    of a function of this file every ``return`` of which makes one."""
    if _mock_call(value):
        return True
    value = _bare(value)
    callee = value.child_by_field_name("function") if value is not None and value.type == "call_expression" else None
    if callee is None or callee.type != "identifier":
        return False
    bound = file.binding_of(callee)
    maker = bound.parent if bound is not None else None
    if maker is None or maker.type != "function_declaration" or any(c.type in ("async", "*") for c in maker.children):
        return False
    returns: list[Node] = []
    pending = [maker.child_by_field_name("body")]
    while pending:
        node = pending.pop()
        if node is None:
            continue
        if node.type == "return_statement":
            returns.append(node)
        pending += [c for c in node.named_children if c.type not in _FUNCTIONS]
    return bool(returns) and all(
        len(kept := [c for c in r.named_children if c.type != "comment"]) == 1 and _mock_call(kept[0]) for r in returns
    )


def _unless_changed(
    held: tuple[Node, ts_scope.File] | None, name: Node, file: ts_scope.File
) -> tuple[Node, ts_scope.File] | None:
    """``held``, what a name the file never rebinds holds: a function whoever
    is handed it, an object only while the file does nothing that may write
    its members."""
    return None if held is not None and held[0].type == "object" and _writes_members(
        file, _text(name), _functions_of(held[0])
    ) else held


def _functions_of(held: Node) -> frozenset[str]:
    """The names an object literal gives functions and nothing else, at any
    depth: such a member is the same function wherever it is handed."""
    functions: set[str] = set()
    others: set[str] = set()
    for node in _walk(held):
        if node.type == "method_definition":
            functions.add(_text(node.child_by_field_name("name")))
        elif node.type == "pair":
            value = _bare(node.child_by_field_name("value"))
            (functions if value is not None and value.type in _FUNCTIONS else others).add(_text(node.child_by_field_name("key")))
        elif node.type == "shorthand_property_identifier":
            others.add(_text(node))
    return frozenset(functions - others)


def _writes_members(
    file: ts_scope.File, name: str, functions: frozenset[str], member: str | None = None
) -> bool:
    """Whether ``file`` may write a member of the object ``name`` holds, at
    any depth: any use of the name but reading its members, exporting it, or
    handing it to a call that only reads. With ``member``, ``name`` is a
    whole module, and only what may reach that export of it counts."""
    for other in _walk(file.root):
        if other.type not in ("identifier", "shorthand_property_identifier") or _text(other) != name or _in_type(other):
            continue
        parent = other.parent
        if parent is None or parent.type in (
            "import_clause", "import_specifier", "namespace_import", "import_require_clause", "export_statement",
            "export_specifier",
        ):
            continue
        if parent.type == "variable_declarator" and parent.child_by_field_name("name") == other:
            continue
        top = other
        while (
            top.parent is not None and top.parent.type in ("member_expression", "subscript_expression", "non_null_expression")
            and top.parent.named_children[0] == top
        ):
            top = top.parent
        if member is not None:
            if top != other and other.parent.type == "member_expression" and _text(
                other.parent.child_by_field_name("property")
            ) != member:
                continue
            if top == other and parent.type in ("new_expression", "call_expression"):
                continue  # the module itself called: its default export
            if top == other and parent.type == "variable_declarator":
                pattern = parent.child_by_field_name("name")
                if pattern.type == "object_pattern" and not any(_text(n) == member for n in _walk(pattern)):
                    continue
                return True
        if _written(top):
            return True
        if top.type == "member_expression" and _text(top.child_by_field_name("property")) in functions:
            continue
        holder = top.parent
        while holder is not None and holder.type in ("parenthesized_expression", "as_expression", "satisfies_expression"):
            top, holder = holder, holder.parent
        if holder is None or holder.type in ("expression_statement", "if_statement", "binary_expression", "unary_expression",
                                              "template_substitution"):
            continue
        if holder.type in ("call_expression", "ternary_expression") and holder.named_children[0] == top:
            continue  # called, or tested
        if holder.type == "arguments":
            called = _text(holder.parent.child_by_field_name("function"))
            if called in _HARMLESS or called == "Object.assign" and _arguments(holder.parent)[0] != top:
                continue
        if top != other and holder.type == "variable_declarator" and holder.child_by_field_name("value") == top:
            bound = holder.child_by_field_name("name")
            # A member taken into a name: judged where that name is read as an
            # object; a function is the same function wherever it goes.
            if bound.type == "identifier" and not _writes_members(file, _text(bound), functions):
                continue
        return True
    return False


def _loads_module(module: str | None, specifier: str | None, home: str, package: str | None) -> bool:
    if module is not None:
        return str(Path(module).resolve()) == home
    return package is not None and specifier is not None and (specifier == package or specifier.startswith(package + "/"))


def _reexported(file: ts_scope.File, home: str, name: str, package: str | None, root: str) -> list[str | None]:
    """The names ``file`` re-exports ``name`` of ``home`` under; ``None`` for
    one that cannot be told."""
    from flag_cleanup import cross_file_ts

    found: list[str | None] = []
    for statement in file.root.named_children:
        source = statement.child_by_field_name("source") if statement.type == "export_statement" else None
        if source is None:
            continue
        spec = cross_file_ts._string_value(source)
        module = ts_scope.resolve(file.path, spec, root) if spec else None
        if not _loads_module(module, spec, home, package):
            continue
        specifiers = [n for n in _walk(statement) if n.type == "export_specifier"]
        if not specifiers:
            found.append(None if any(n.type == "namespace_export" for n in statement.named_children) else name)
        for specifier in specifiers:
            if _text(specifier.child_by_field_name("name")) == name:
                found.append(_text(specifier.child_by_field_name("alias") or specifier.child_by_field_name("name")))
    return found


def _exported_once(root: Node, exported: str) -> bool:
    """Whether the object exported as ``exported`` goes by no other name: the
    ``const`` behind ``export default config`` is in no second export."""
    names = {exported}
    for statement in root.named_children:
        value = statement.child_by_field_name("value") if statement.type == "export_statement" else None
        if exported == "default" and value is not None and value.type == "identifier":
            names = {_text(value)}
    uses = [
        n for s in root.named_children if s.type == "export_statement" for n in _walk(s)
        if n.type == "identifier" and _text(n) in names
        and (n.parent == s or n.parent.type in ("export_specifier", "variable_declarator"))
    ]
    return len(uses) <= 1


#: Calls that only look at what they are handed.
_HARMLESS = frozenset({"expect", "assert", "assert.ok", "assert.equal"})


def _freshly_mocked(root: Node, package: str, name: str) -> bool:
    """Whether every mock the test makes of ``package`` gives ``name`` a mock
    of its own: a factory returning an object literal whose ``name`` is a
    fresh ``vi.fn()``, or none (an automock)."""
    for node in _walk(root):
        if node.type != "string" or _text(node)[1:-1] != package or node.parent is None:
            continue
        parent = node.parent
        if parent.type in ("import_statement", "literal_type") or _in_type(node):
            continue
        call = parent.parent
        if parent.type != "arguments" or call is None or call.type != "call_expression":
            return False
        if _text(call.child_by_field_name("function")) not in ("vi.mock", "jest.mock"):
            return False
        arguments = _arguments(call)
        if len(arguments) == 1:
            continue
        factory = _bare(arguments[1])
        body = _bare(factory.child_by_field_name("body")) if factory is not None and factory.type == "arrow_function" else None
        if len(arguments) > 2 or body is None or body.type != "object":
            return False
        held = 0
        for part in body.named_children:
            if part.type == "comment":
                continue
            if part.type == "spread_element":
                held = 0  # a later spread replaces what came before it
                continue
            if part.type != "pair" or part.child_by_field_name("key").type != "property_identifier":
                return False
            if _text(part.child_by_field_name("key")) == name:
                if not _mock_call(part.child_by_field_name("value")):
                    return False
                held += 1
        if held != 1:
            return False
    return True


def _plain_load(node: Node) -> bool:
    """Whether the string ``node`` is the module path of a static ``import``
    or re-export, of ``require('…')`` or of ``import('…')``."""
    parent = node.parent
    if parent is None or parent.type in ("import_statement", "export_statement", "import_require_clause"):
        return parent is not None
    call = parent.parent if parent.type == "arguments" and _arguments(parent.parent) == [node] else None
    function = call.child_by_field_name("function") if call is not None else None
    return function is not None and (function.type == "import" or _text(function) == "require")


def _takes_whole(file: ts_scope.File, package: str) -> bool:
    """Whether ``file`` takes ``package`` other than by the names of what it
    exports. Every string that spells the package must be the path of a static
    import, of a ``require`` bound to a name or to plain names, or (in a file
    named for the runner) of a mock made for that file; a whole-module name
    may only have a member read by name."""
    spaces: set[str] = {i.local for i in file.imports if i.specifier == package and i.imported in (None, "=", "default")}
    for node in _walk(file.root):
        if node.type not in ("string", "template_string") or _in_type(node):
            continue
        spelled = _text(node)[1:-1]
        if spelled != package and not spelled.startswith(package + "/"):
            continue
        parent = node.parent
        if spelled != package or parent is None:
            return True
        if parent.type == "import_statement":
            continue
        call = parent.parent if parent.type == "arguments" else None
        called = _text(call.child_by_field_name("function")) if call is not None else ""
        if called in ("vi.mock", "jest.mock") and RUNNER_NAME.search(file.path):
            continue
        holder = call.parent if called == "require" else None
        if holder is None or holder.type != "variable_declarator":
            return True
        bound = holder.child_by_field_name("name")
        if bound.type == "identifier":
            spaces.add(_text(bound))
        elif bound.type != "object_pattern" or any(
            c.type not in ("shorthand_property_identifier_pattern", "comment") for c in bound.named_children
        ):
            return True
    for node in _walk(file.root) if spaces else ():
        if node.type not in ("identifier", "shorthand_property_identifier") or _text(node) not in spaces or _in_type(node):
            continue
        parent = node.parent
        if parent is None or parent.type in ("import_clause", "namespace_import", "import_require_clause"):
            continue
        if parent.type == "variable_declarator" and parent.child_by_field_name("name") == node:
            continue
        if parent.type != "member_expression" or parent.child_by_field_name("object") != node:
            return True
    return False


def report(flag_key: str, rows: Iterable[tuple[str, int, str]]) -> None:
    """Keep the assertions one removal left standing, for its pull request."""
    memo = source_index.run_memo("ts_key_calls.kept")
    if memo is not None:
        memo[flag_key] = tuple(sorted(set(rows)))


def reported(flag_key: str) -> tuple[tuple[str, int, str], ...]:
    return (source_index.run_memo("ts_key_calls.kept") or {}).get(flag_key, ())
