"""Which flag a Python test pin names, when its key is not a plain literal.

``@override_switch(KEY, active=False)`` pins this flag exactly when ``KEY`` holds its key.
Two questions, asked on the customer's text before anything is changed:

* **What string is it?** (:meth:`PinKeys.value`) A list of what is proven, and nothing
  else: a string literal, literals joined by adjacency, ``+`` or a plain f-string
  placeholder, and a name or attribute that one plain assignment binds. The name is
  resolved as Python scopes it (a local of the function, the class body a decorator sits
  in, the module), through an import that can only mean one file of the checkout, and as a
  member of a class (``Keys.KEY``, ``self.KEY``, an enum's ``Keys.KEY.value``). Each
  binding must be the only one, with no way in its file to change the name unseen and no
  spelling in the checkout that writes it.
* **May it be the key at all?** (:meth:`PinKeys.unsettled`) For a pin whose key has no
  proven string, :class:`flag_cleanup.python_key_reach.Reach` follows where the key goes
  in the checkout: into a collection, a ``partial``, a parametrization, an attribute. A
  parameter of the function around the pin is asked through that function's calls. A pin
  that may name the flag, and does not set the value the flag keeps, refuses the flag: the
  test it covers would run the branch that is gone.
"""

from __future__ import annotations

import ast
import os
import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path

from tree_sitter import Node

from flag_cleanup import cross_file_python, cross_file_python_enums as enums, python_class_family, python_key_reach, source_index, syntax
from flag_cleanup.cross_file_python_imports import _loads_other_code, _resolve
from flag_cleanup.cross_file_python_packages import (
    _OPAQUE,
    _opaque_spots,
    _spells_other_dunder,
    _sys_modules,
    _transparent_path,
)
from flag_cleanup.cross_file_python_syntax import (
    _ast_bound,
    _decoded_otherwise,
    _Module,
    _nfkc,
    _parse,
    _python_parse,
    _walk,
)

#: The pins ``waffle.testutils`` provides, all ``(name, active)``.
PINS = frozenset({"override_flag", "override_switch", "override_sample"})
_NAMES = "|".join(sorted(PINS))
_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
_SCOPES = (*_FUNCTIONS, ast.ClassDef, ast.Lambda)
_COMPREHENSIONS = (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)
#: Bases (by the dotted name an import gives them) whose classes keep a string attribute
#: exactly as their body binds it.
_PLAIN_BASES = re.compile(r"^(?:unittest(?:\.case)?|django\.test(?:\.testcases)?|rest_framework\.test)\.\w+$")
_QUIET_DECORATORS = re.compile(
    r"^(?:waffle\.testutils\.override_\w+|django\.test(?:\.utils)?\.(?:override_settings|modify_settings|tag)"
    r"|unittest(?:\.case)?\.skip\w*|pytest\.mark\.\w+)$"
)
_DEPTH = 8
#: Where a call is: 0-based lines, byte columns.
Span = tuple[int, int, int, int]


def aliases(root: Node, text: bytes) -> dict[str, str]:
    """Each local name of the module that is one of :data:`PINS`: its own, and one an
    import gives it (``from waffle.testutils import override_switch as pin``) and nothing
    else in the file binds: a ``pin`` that is a parameter somewhere is no pin there."""
    from flag_cleanup.cross_file_python_syntax import _import_bound_names, _imported_name

    found = {name: name for name in PINS}
    if not re.search(rf"\b(?:{_NAMES})[\s\\]+as\b".encode(), text):
        return found
    for node in _walk(root):
        if node.type != "import_from_statement":
            continue
        source = node.child_by_field_name("module_name")
        if source is None or source.text not in (b"waffle.testutils", b"waffle.testutils.override"):
            continue
        for entry, local in _import_bound_names(node):
            if _imported_name(entry) in PINS:
                found[local] = _imported_name(entry)
    if len(found) > len(PINS):
        bound = _File(None, text.decode("utf-8", "replace")).bound
        found = {local: name for local, name in found.items() if local in PINS or bound.get(local) == 1}
    return found


#: An import of pins under their own names, which pins nothing.
_IMPORT = re.compile(r"^[ \t]*from[ \t]+[\w.]+[ \t]+import[ \t]*(?:\([^()]*\)|[^\n(;]*)$", re.MULTILINE)
_LITERAL_PIN = re.compile(rf"""\b(?:{_NAMES})\s*\(\s*(?:name\s*=\s*)?(?:"[^"\\\n{{]*"|'[^'\\\n{{]*')\s*[,)]""")
#: A pin whose key is one plain name, and that name.
_NAME_PIN = re.compile(rf"\b(?:{_NAMES})\s*\(\s*(?:name\s*=\s*)?([A-Za-z_]\w*)\s*[,)]", re.ASCII)
_DIRECT_PIN = re.compile(rf"\b(?:{_NAMES})\s*\((?!\s*\*)")
_PIN = re.compile(rf"\b(?:{_NAMES})\b")


def _uses(text: str) -> str:
    """``text`` without the imports that only bind a pin under its own name."""
    return _IMPORT.sub(lambda m: m.group() if re.search(r"\bas\b", m.group()) else "", text)


def _only_called(text: str) -> bool:
    """Whether every pin ``text`` spells is called there, with no splat for its key."""
    return _PIN.search(_DIRECT_PIN.sub("", _uses(text))) is None


#: What follows a name in prose alone: a word no code has there, or a backtick.
_PROSE = re.compile(r"[ \t]+(?!(?:in|is|if|else|and|or|not|for|as|async|import)\b)[A-Za-z_]|`")
_COMMENT = re.compile(r"[^\n\"'#]*#[^\n\"']*")
#: The start of a call, up to its first argument. Not `del(NAME)` and the like, which bind.
_CALLED = re.compile(r"(?:\)|(?<!\w)(?!(?:del|for|as|and|or|not|in|is)\b)[A-Za-z_]\w*)\(\s*(?:\w+\.)*\Z", re.ASCII)
_PARAMETERS = re.compile(r"\bdef[\s\\]+\w+\(\s*\Z")
_CASE = re.compile(r"^[ \t]*case\b", re.MULTILINE)


def _only_told(text: str, start: int, end: int) -> bool:
    """Whether the name at ``text[start:end]`` is spelled in prose, or by an import that
    binds it under its own name: no code reads or binds it there."""
    line = text.rfind("\n", 0, start) + 1
    if start > line and text[start - 1] in " \t@`" and _PROSE.match(text, end):
        return True
    stop = text.find("\n", end)
    if _COMMENT.fullmatch(text, line, len(text) if stop < 0 else stop) and "#" in text[line:start]:
        return True
    word = text.rfind("import", 0, start)
    if word < 0:
        return False
    found = _IMPORT.match(text, text.rfind("\n", 0, word) + 1)
    return found is not None and end <= found.end() and not re.search(r"\bas\b", found[0])


def _plain_constant(name: str, flag_key: str, sources: list[tuple[str, str]]) -> bool:
    """Whether the checkout's text alone shows that ``name`` never holds ``flag_key``: every
    place spelling it is ``name = "another string"`` on a line of its own, an import under
    its own name, a read as the first argument of a call, or prose. Any other spelling (a
    parameter, another target, a pattern, a string of its own) leaves the question to the
    parse."""
    word = re.compile(rf"(?<!\w){name}(?!\w)")
    assigned = re.compile(
        rf"""[ \t]*{name}[ \t]*(?::[ \t]*\w+[ \t]*)?=[ \t]*("[^"\\\n]*"|'[^'\\\n]*')[ \t]*(?:\#.*)?$""", re.MULTILINE
    )
    argument = re.compile(r"\s*[,)]")
    bound = False
    for _, text in sources:
        if name not in text:
            continue
        for spelled in word.finditer(text):
            start, end = spelled.span()
            value = assigned.match(text, text.rfind("\n", 0, start) + 1)
            if value is not None:
                if flag_key in value[1]:
                    return False
                bound = True
                continue
            before = text[max(0, start - 200):start]
            called = _CALLED.search(before) and argument.match(text, end) and not _PARAMETERS.search(before)
            # `case Key(NAME):` binds, and where its pattern ends takes a parse to say.
            if called and not _CASE.search(text, 0, start):
                continue
            if not _only_told(text, start, end):
                return False
    return bound


def pin_files(repo_dir: str, sources: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """The files under ``repo_dir`` whose text spells a pin, and that text. ``sources``:
    the checkout's files, by their resolved paths."""
    base = Path(repo_dir)
    resolved = base.resolve()
    return [
        (str(base / Path(path).relative_to(resolved)), text)
        for path, text in sources
        if any(name in text for name in PINS) and resolved in Path(path).parents
    ]


#: The most frequent nodes, none of which binds a name.
_BIND_NOTHING = frozenset({ast.Load, ast.Store, ast.Constant, ast.Call, ast.keyword, ast.Expr, ast.Assign, ast.Dict, ast.arguments})


def _read(path: str) -> str | None:
    try:
        return Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


class _File:
    """One module as Python parses it, with what is around each node."""

    def __init__(self, path: str | None, text: str, root: Node | None = None) -> None:
        self.path, self.text = path, text
        root = root or _parse(text)
        self.root = root
        self.tree = None if root.has_error or "\r" in text.replace("\r\n", "") else _python_parse(text, root)
        self.parents: dict[int, ast.AST] = {}
        self.calls: dict[Span, ast.Call] = {}
        self._fixed: dict[str, bool] = {}
        self._sealed: list[tuple[int, int]] | None = None
        self.bound: dict[str, int] = {}
        self.star = False
        self._binders: dict[int, dict[str, list[ast.AST]]] = {}
        #: What the pins of the file were found to name, by where the name is.
        self.values: dict[tuple[int, int], str | None] = {}
        for node in ast.walk(self.tree) if self.tree is not None else ():
            for child in ast.iter_child_nodes(node):
                self.parents[id(child)] = node
            if isinstance(node, ast.Call):
                self.calls[python_key_reach.span(node)] = node
            if type(node) in _BIND_NOTHING or type(getattr(node, "ctx", None)) is ast.Load:  # identity: types
                continue
            for name in _bound(node):
                if name == "*":
                    self.star = True
                self.bound[name] = self.bound.get(name, 0) + 1

    def binders(self, scope: ast.AST) -> dict[str, list[ast.AST]]:
        """What binds each name in ``scope`` itself (:func:`_own`)."""
        found = self._binders.get(id(scope))
        if found is None:
            found = self._binders[id(scope)] = {}
            for node in _own(scope):
                for name in set(_bound(node)):
                    found.setdefault(name, []).append(node)
        return found

    def once(self, name: str) -> bool:
        """Whether the file binds, stores or deletes ``name`` (an attribute's name too) in
        exactly one place, and nothing in it can change a name without spelling it."""
        if self.bound.get(name) != 1 or self.star:
            return False
        if name not in self._fixed:
            self._fixed[name] = self._unseen(name)
        return self._fixed[name]

    def _unseen(self, name: str) -> bool:
        read = _nfkc(self.text)
        if _decoded_otherwise(self.text) or ("sys" in read and _sys_modules(self.root)):
            return False
        # Tokens hold a gateway only where the text does; Python parsed it, so they can be read.
        if not _OPAQUE.search(read) and not _spells_other_dunder(read):
            return True
        lines = self.text.splitlines()
        inert = cross_file_python._inert_spots(self.root) | self._named_writes(name)
        for line, column in _opaque_spots(self.text):
            if column is None or line > len(lines):
                return False
            if (line, len(lines[line - 1][:column].encode("utf-8"))) not in inert:
                return False
        return True

    def _named_writes(self, name: str) -> set[tuple[int, int]]:
        """Where ``setattr`` or ``delattr`` is called with a literal other name: the
        builtin, or a ``monkeypatch``'s, whose target may be one dotted string."""
        found = set()
        for call in self.calls.values():
            callee = call.func
            written = callee.id if isinstance(callee, ast.Name) else callee.attr if isinstance(callee, ast.Attribute) else ""
            if written not in ("setattr", "delattr") or any(isinstance(a, ast.Starred) for a in call.args):
                continue
            names = [a.value for a in call.args[:2] if isinstance(a, ast.Constant) and isinstance(a.value, str)]
            dotted = isinstance(callee, ast.Attribute) and call.args and isinstance(call.args[0], ast.Constant)
            literal = names[:1] if dotted else names if len(call.args) > 1 and isinstance(call.args[1], ast.Constant) else []
            if len(literal) != 1 or literal[0].rsplit(".", 1)[-1] == name:
                continue
            if isinstance(callee, ast.Name):
                found.add((callee.lineno, callee.col_offset))
            elif callee.end_lineno is not None:
                found.add((callee.end_lineno, callee.end_col_offset - len(written)))
        return found


def _bound(node: ast.AST) -> list[str]:
    if isinstance(node, (ast.Import, ast.ImportFrom)):
        return [_nfkc(a.asname or a.name.split(".")[0]) for a in node.names]
    return [_nfkc(n) for n in _ast_bound(node)]


def _own(scope: ast.AST) -> Iterator[ast.AST]:
    """The nodes that run in ``scope`` itself: not a nested function's or class's body.
    A comprehension's are included, which only ever counts a binding too many."""
    work: list[ast.AST] = list(scope.body) if isinstance(scope.body, list) else [scope.body]
    if isinstance(scope, (*_FUNCTIONS, ast.Lambda)):
        work.append(scope.args)
    while work:
        node = work.pop()
        yield node
        if isinstance(node, (*_FUNCTIONS, ast.ClassDef)):
            work.extend(node.decorator_list)
            work.extend([*node.bases, *node.keywords] if isinstance(node, ast.ClassDef) else [])
        elif not isinstance(node, ast.Lambda):
            work.extend(ast.iter_child_nodes(node))


@dataclass(frozen=True)
class _Class:
    file: _File
    node: ast.ClassDef


@dataclass(frozen=True)
class _Package:
    """What an import binds: a module, as ``reader`` spells it."""

    reader: str
    module: _Module


class PinKeys:
    """Whether the pins of one checkout name ``flag_key``. Built on the customer's bytes and
    asked about texts of the same files; without ``repo_dir`` only a file's own names count."""

    def __init__(self, flag_key: str, repo_dir: str | None) -> None:
        self.flag_key, self.repo_dir = flag_key, repo_dir
        self._files: dict[str, _File] = {}
        self._written: dict[str, bool] = {}
        self._others: dict[str, bool] = {}
        self._settled: dict[str, bool] = {}
        self._roots: dict[str, Node] = {}
        self._family = python_class_family.Family(self._sources)
        self._texts: list[tuple[str, str]] | None = None
        self._reach: python_key_reach.Reach | None = None

    def edited(self, paths: Iterable[str]) -> None:
        """A pass has changed ``paths``, deleting some of their tests: read those again."""
        changed = {os.path.realpath(p) for p in paths}
        if not changed:
            return
        for file in self._files.values():
            file.values.clear()
        if self._texts is not None:
            self._texts = [
                (path, text)
                for path, known in self._texts
                if (text := _read(path) if path in changed else known) is not None
            ]
        self._reach = None

    def release(self) -> None:
        """Drop the syntax trees: kept through the rest of a transform, they would cost the
        garbage collector more than all of this did."""
        self._files, self._roots, self._reach, self._texts = {}, {}, None, None
        self._family.forget()
        python_key_reach.forget(PINS)

    def root(self, text: str) -> Node:
        """The tree of a file with pins, kept: the passes ask about the same text in turn."""
        if text not in self._roots:
            self._roots[text] = syntax._parse(text, "python")
        return self._roots[text]

    # --- What the text alone settles, before anything is parsed.

    def another(self, name: str) -> bool:
        """Whether the plain name ``name``, wherever a pin is given it, holds another string
        than the key, by the checkout's text alone (:func:`_plain_constant`)."""
        if self.repo_dir is None or not name.isascii() or not name.isidentifier():
            return False
        if name not in self._others:
            self._others[name] = _plain_constant(name, self.flag_key, self._sources())
        return self._others[name]

    def settled(self, text: str) -> bool:
        """Whether every pin ``text`` spells is called with a plain literal for its key. In a
        file that does not spell the key, a name that is :meth:`another`'s will do, and prose
        naming a pin does not count."""
        known = self._settled.get(text)
        if known is None and self.flag_key in text:
            known = self._settled[text] = _PIN.search(_LITERAL_PIN.sub("", _uses(text))) is None
        elif known is None:
            known = self._settled[text] = all(
                _LITERAL_PIN.match(text, m.start())
                or (named := _NAME_PIN.match(text, m.start())) and self.another(named[1])
                or _only_told(text, *m.span())
                for m in _PIN.finditer(text)
            )
        return known

    def pin_files(self) -> list[tuple[str, str]]:
        """The files of the checkout whose text spells a pin, and that text."""
        return [] if self.repo_dir is None else pin_files(self.repo_dir, self._sources())

    # --- What string an expression is.

    def value(self, argument: Node, text: str, path: str | None) -> str | None:
        """The string the tree-sitter expression ``argument`` of ``text`` always is, or
        ``None`` when that is not proven."""
        if argument.type in ("subscript", "call"):
            return None
        file = self._file(path, text)
        at = (argument.start_byte, argument.end_byte)
        if at not in file.values:
            found = _expression(argument, file.calls)
            file.values[at] = None if found is None else self._string(found, file, _DEPTH)
        return file.values[at]

    def constant(self, node: Node, text: str, path: str) -> str | None:
        """:meth:`value` of a name or attribute that is no argument of a call: ``name == KEY``."""
        file, at = self._file(path, text), (*node.start_point, *node.end_point)
        for found in ast.walk(file.tree) if file.tree is not None else ():
            if isinstance(found, (ast.Name, ast.Attribute)) and python_key_reach.span(found) == at:
                return self._string(found, file, _DEPTH)
        return None

    def _file(self, path: str | None, text: str) -> _File:
        key = path or ""
        known = self._files.get(key)
        if known is None or known.text != text:
            known = self._files[key] = _File(path, text, self._roots.get(text))
        return known

    def _load(self, path: str) -> _File | None:
        text = _read(path)
        return None if text is None else self._file(path, text)

    def _string(self, node: ast.expr, file: _File, depth: int) -> str | None:
        if depth == 0:
            return None
        if isinstance(node, ast.Constant):
            return node.value if isinstance(node.value, str) else None
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            parts = [self._string(p, file, depth - 1) for p in (node.left, node.right)]
        elif isinstance(node, ast.JoinedStr):
            parts = []
            for piece in node.values:
                if isinstance(piece, ast.FormattedValue):
                    if piece.conversion != -1 or piece.format_spec is not None or self._member_of_enum(piece.value, file):
                        return None
                    piece = piece.value
                parts.append(self._string(piece, file, depth - 1))
        elif isinstance(node, ast.Name):
            return self._name(node, file, depth)
        elif isinstance(node, ast.Attribute):
            return self._attribute(node, file, depth)
        else:
            return None
        return None if any(p is None for p in parts) else "".join(parts)

    def _binding(self, node: ast.Name, file: _File) -> tuple[ast.AST, ast.AST] | None:
        """The scope binding the name read at ``node``, and the one statement that does."""
        name = _nfkc(node.id)
        child: ast.AST = node
        scope: ast.AST | None = file.parents.get(id(node))
        nested = False  # inside a function already: a class body around it is out of scope
        looped = False  # inside a comprehension, only part of which a class body's names reach
        while scope is not None:
            inside = isinstance(scope, _SCOPES) and _in_body(child, scope)
            if isinstance(scope, _COMPREHENSIONS) and any(name in _bound(n) for g in scope.generators for n in ast.walk(g.target)):
                return None
            looped = looped or isinstance(scope, _COMPREHENSIONS)
            if isinstance(scope, ast.Module) or inside and not (nested and isinstance(scope, ast.ClassDef)):
                binders = file.binders(scope).get(name, [])
                if binders and looped and isinstance(scope, ast.ClassDef):
                    return None
                if binders:
                    return self._sole(binders, name, node, scope, file)
            nested = nested or (inside and not isinstance(scope, ast.ClassDef))
            child, scope = scope, file.parents.get(id(scope))
        return None

    def _sole(
        self, binders: list[ast.AST], name: str, node: ast.Name, scope: ast.AST, file: _File
    ) -> tuple[ast.AST, ast.AST] | None:
        if len(binders) != 1:
            return None
        binder = binders[0]
        if isinstance(binder, ast.Name):
            statement = file.parents[id(binder)]
            if not _assigns(statement, binder):
                return None
        elif isinstance(binder, (ast.Import, ast.ImportFrom, ast.ClassDef)):
            statement = binder
        else:
            return None
        if isinstance(scope, ast.Module):
            # Read later, when anything of the file may have run.
            return (scope, statement) if file.once(name) else None
        if isinstance(scope, ast.ClassDef):
            # Read while the body runs: bound by then, and by a statement of the body itself.
            if scope.keywords or not _in_body(statement, scope) or statement.lineno >= node.lineno:
                return None
            return (scope, statement) if not any(n.id in ("locals", "vars", "exec", "eval") for n in ast.walk(scope) if isinstance(n, ast.Name)) else None
        if any(isinstance(n, ast.Nonlocal) and name in n.names for n in ast.walk(scope)):
            return None
        return scope, statement

    def _name(self, node: ast.Name, file: _File, depth: int) -> str | None:
        found = self._binding(node, file)
        if found is None:
            return None
        scope, statement = found
        if isinstance(statement, (ast.Assign, ast.AnnAssign)):
            if isinstance(scope, ast.Module) and self._writes(_nfkc(node.id)):
                return None
            return self._string(statement.value, file, depth - 1)
        if isinstance(statement, ast.ImportFrom):
            owner, name = _from(statement, node, file)
            return None if owner is None else self._exported(owner, name, depth - 1)
        return None

    def _module(self, package: _Package) -> _File | None:
        """The one file of the checkout the module can be."""
        if self.repo_dir is None:
            return None
        files = _resolve(self.repo_dir, package.reader, package.module)
        if len(files) != 1 or _loads_other_code(Path(files[0]), self.repo_dir):
            return None
        return self._load(files[0])

    def _exported(self, package: _Package, name: str, depth: int) -> str | None:
        """What module ``package`` holds under ``name``, when that is a string."""
        file = self._module(package)
        if file is None or file.tree is None or depth <= 0 or not file.once(name) or self._writes(name):
            return None
        for statement in file.tree.body:
            target = _target(statement)
            if target is not None and _nfkc(target.id) == name:
                return self._string(statement.value, file, depth - 1)
            if isinstance(statement, ast.ImportFrom) and name in _bound(statement):
                owner, original = _from(statement, ast.Name(id=name), file)
                return None if owner is None else self._exported(owner, original, depth - 1)
        return None

    def _object(self, node: ast.expr, file: _File, depth: int) -> _Package | _Class | None:
        """The module or class an expression is."""
        if depth <= 0:
            return None
        if isinstance(node, ast.Attribute):
            owner = self._object(node.value, file, depth - 1)
            return self._within(owner, _nfkc(node.attr), depth - 1) if isinstance(owner, _Package) else None
        if not isinstance(node, ast.Name):
            return None
        found = self._binding(node, file)
        if found is None:
            return None
        statement = found[1]
        if isinstance(statement, ast.ClassDef):
            return _Class(file, statement)
        if isinstance(statement, ast.Import) and file.path is not None:
            alias = next(a for a in statement.names if _nfkc(a.asname or a.name.split(".")[0]) == _nfkc(node.id))
            parts = alias.name.split(".")
            return _Package(file.path, _Module(0, tuple(parts if alias.asname else parts[:1])))
        if isinstance(statement, ast.ImportFrom):
            owner, name = _from(statement, node, file)
            return None if owner is None else self._within(owner, name, depth - 1)
        return None

    def _within(self, owner: _Package, name: str, depth: int) -> _Package | _Class | None:
        """The class or submodule ``owner`` holds under ``name``."""
        if self.repo_dir is None or depth <= 0:
            return None
        file = self._module(owner)
        if file is not None and file.tree is not None and name in file.bound:
            if not file.once(name) or self._writes(name):
                return None
            for statement in file.tree.body:
                if isinstance(statement, ast.ClassDef) and _nfkc(statement.name) == name:
                    return _Class(file, statement)
                if isinstance(statement, ast.ImportFrom) and name in _bound(statement):
                    package, original = _from(statement, ast.Name(id=name), file)
                    return None if package is None else self._within(package, original, depth - 1)
            return None
        inner = _Module(owner.module.level, (*owner.module.parts, name))
        files = _resolve(self.repo_dir, owner.reader, inner)
        if len(files) == 1 and not _transparent_path(self.repo_dir, owner.reader, inner, files[0], len(inner.parts) - 1):
            return None
        return _Package(owner.reader, inner)

    def _attribute(self, node: ast.Attribute, file: _File, depth: int) -> str | None:
        name = _nfkc(node.attr)
        if name == "value" and isinstance(node.value, ast.Attribute):
            owner = self._object(node.value.value, file, depth - 1)
            if isinstance(owner, _Class) and owner.file.tree is not None and enums._class_kind(owner.node, owner.file.tree) in ("enum", "choices"):
                return self._member(owner, _nfkc(node.value.attr), depth - 1)
            return None
        owner = self._object(node.value, file, depth - 1)
        if isinstance(owner, _Package):
            return self._exported(owner, name, depth - 1)
        if owner is None:
            owner = self._instance(node.value, file)
            if owner is None:
                return None
            held = self._member(owner, name, depth - 1)
            return None if held is None or self._overridden(owner, name) else held
        return self._member(owner, name, depth - 1)

    def _instance(self, node: ast.expr, file: _File) -> _Class | None:
        """The class whose method reads its own first parameter at ``node``."""
        if not isinstance(node, ast.Name):
            return None
        child, scope = node, file.parents.get(id(node))
        while scope is not None and not isinstance(scope, _SCOPES):
            child, scope = scope, file.parents.get(id(scope))
        if not isinstance(scope, _FUNCTIONS) or not _in_body(child, scope):
            return None
        owner = file.parents.get(id(scope))
        first = [*scope.args.posonlyargs, *scope.args.args][:1]
        if (
            not isinstance(owner, ast.ClassDef)
            or not first
            or first[0].arg != node.id
            or any(isinstance(d, ast.Name) and d.id == "staticmethod" for d in scope.decorator_list)
            or len(file.binders(scope).get(_nfkc(node.id), [])) != 1
        ):
            return None
        return _Class(file, owner)

    def _overridden(self, owner: _Class, name: str) -> bool:
        """Whether a class built on ``owner`` may hold another ``name``: one of another file
        (:class:`flag_cleanup.python_class_family.Family`), or, since its own file binds the
        name once, one that file makes in a call. (A write of an object's or a class's
        attribute counts in :meth:`_writes`, whatever it is written on.)"""
        if self.repo_dir is None:
            return True
        own = str(Path(owner.file.path).resolve()) if owner.file.path else ""
        return python_class_family.makes_a_class(owner.file.text, name) or self._family.overrides(_nfkc(owner.node.name), name, own)

    def _member(self, owner: _Class, name: str, depth: int) -> str | None:
        """The string class ``owner`` holds under ``name``, itself or from its one base."""
        file, node = owner.file, owner.node
        if depth <= 0 or file.tree is None or node.keywords:
            return None
        if enums._class_kind(node, file.tree) is None and not (
            self._plain_bases(owner, depth - 1) and all(self._quiet(d, file) for d in node.decorator_list)
        ):
            return None
        for statement in node.body:
            target = _target(statement)
            if target is not None and _nfkc(target.id) == name:
                if not file.once(name) or self._writes(name):
                    return None
                return self._string(statement.value, file, depth - 1)
        if name in file.binders(node) or len(node.bases) != 1:
            return None
        base = self._object(node.bases[0], file, depth - 1)
        return self._member(base, name, depth - 1) if isinstance(base, _Class) else None

    def _quiet(self, decorator: ast.expr, file: _File) -> bool:
        """A class decorator that binds no attribute of the class (``parameterized_class``
        does): a pin, a setting, a tag, a skip or a mark."""
        called = decorator.func if isinstance(decorator, ast.Call) else decorator
        found = self._object(called, file, _DEPTH) if isinstance(called, (ast.Name, ast.Attribute)) else None
        return isinstance(found, _Package) and _QUIET_DECORATORS.match(found.module.spelled) is not None

    def _plain_bases(self, owner: _Class, depth: int) -> bool:
        for base in owner.node.bases:
            if isinstance(base, ast.Name) and base.id == "object" and "object" not in owner.file.bound:
                continue
            found = self._object(base, owner.file, depth)
            if isinstance(found, _Class):
                if found.node.keywords or not self._plain_bases(found, depth - 1):
                    return False
                continue
            if depth <= 0 or not isinstance(found, _Package) or not _PLAIN_BASES.match(found.module.spelled):
                return False
            if self.repo_dir is not None and _resolve(self.repo_dir, found.reader, _Module(0, found.module.parts[:-1])):
                return False
        return True

    def _member_of_enum(self, node: ast.expr, file: _File) -> bool:
        """An enum member itself, which a format spells by its class."""
        if not isinstance(node, ast.Attribute):
            return False
        owner = self._object(node.value, file, _DEPTH)
        return isinstance(owner, _Class) and bool(owner.node.bases)

    def _writes(self, name: str) -> bool:
        """Whether a file of the checkout spells a write of a module's or a class's ``name``."""
        if self.repo_dir is None:
            return False
        if name not in self._written:
            pattern = cross_file_python._write_pattern(name)
            # `patch.multiple("app.keys", KEY="x")`, beside what every key constant is asked.
            # And a target that is no literal in the call: its string ends in the name.
            patched = re.compile(rf"\bmultiple\s*\([^)]*\b{re.escape(name)}\s*=|\.{re.escape(name)}[\"']")
            self._written[name] = any(
                name in text and (pattern.search(text) or patched.search(text)) for _, text in self._sources()
            )
        return self._written[name]

    def _sources(self) -> list[tuple[str, str]]:
        if self._texts is None:
            self._texts = []
            for source in source_index.files(self.repo_dir, (".py",)) if self.repo_dir is not None else ():
                text = _read(source.resolved)
                if text is not None:
                    self._texts.append((source.resolved, text))
        return self._texts

    # --- Whether an expression may be the key.

    def reaches(self, argument: Node | None, text: str, path: str | None) -> list[ast.Call | None]:
        """Why the pin argument ``argument`` may hold the key: ``[None]`` when it may by
        itself, or the calls handing the key to the parameter it is; empty when it may not."""
        # No parameter, in a file that spells neither the key nor a name holding it.
        if argument is not None and argument.type in ("subscript", "attribute", "call") and path is not None:
            if not self._reaching().mentions(path, text):
                return []
            calls = self._reaching().calls(path, text)
            found = None if calls is None else _expression(argument, calls)
            if found is not None:
                return [None] if self._reaching().holds(path, text, found) else []
        file = self._file(path, text)
        found = None if argument is None else _expression(argument, file.calls)
        if found is None or path is None:
            return [None] if self._spelled(text) else []
        # A parameter first: its default says less than the calls that fill it.
        return self._handed(found, file, set()) or ([None] if self._reaching().holds(path, text, found) else [])

    def _spelled(self, text: str) -> bool:
        return re.search(rf"(?<![\w-]){re.escape(self.flag_key)}(?![\w-])", text) is not None

    def _reaching(self) -> python_key_reach.Reach:
        if self._reach is None:
            self._reach = python_key_reach.Reach(self._sources(), self.flag_key, PINS)
        return self._reach

    def _handed(self, node: ast.expr, file: _File, seen: set[tuple[str, str]]) -> list[ast.Call | None]:
        """The calls of the function around ``node`` handing the key to the parameter it is."""
        if not isinstance(node, ast.Name):
            return []
        function = file.parents.get(id(node))
        while function is not None and not isinstance(function, _FUNCTIONS):
            function = file.parents.get(id(function))
        if function is None or (function.name, node.id) in seen:
            return []
        seen.add((function.name, node.id))
        names = [a.arg for a in (*function.args.posonlyargs, *function.args.args, *function.args.kwonlyargs)]
        if node.id not in names or len(file.binders(function).get(_nfkc(node.id), [])) != 1:
            return []
        owner = file.parents.get(id(function))
        method = isinstance(owner, ast.ClassDef)
        called = owner.name if method and function.name == "__init__" else function.name
        word = re.compile(rf"(?<!\w){re.escape(called)}(?!\w)")
        found: list[ast.Call | None] = []
        for path, text in self._sources():
            if not word.search(text):
                continue
            other = self._file(path, text) if file.path is None or path != str(Path(file.path).resolve()) else file
            for call in other.calls.values():
                if python_key_reach._called(call) != called:
                    continue
                handed = _argument(call, function, node.id, method)
                if handed is None:
                    continue
                if self._reaching().holds(path, text, handed) or self._handed(handed, other, seen):
                    found.append(call)
        return found

    def parameter(self, call: ast.Call, argument: Node | None, text: str, path: str | None) -> ast.expr | None:
        """What ``call`` hands the parameter the tree-sitter name ``argument`` is."""
        file = self._file(path, text)
        node = None if argument is None else _expression(argument, file.calls)
        function = None if node is None else file.parents.get(id(node))
        while function is not None and not isinstance(function, _FUNCTIONS):
            function = file.parents.get(id(function))
        if not isinstance(node, ast.Name) or function is None:
            return node
        return _argument(call, function, node.id, isinstance(file.parents.get(id(function)), ast.ClassDef))

    def handed_on(self, text: str, path: str) -> list[ast.Call]:
        """The calls of ``path`` that hand the key to a pin without calling it with the key
        written as its name: a ``partial``, a splat, a name bound to a pin."""
        if _only_called(text):
            return []
        reach = self._reaching()
        found: dict[int, ast.Call] = {}
        for pin in sorted(PINS):
            if pin in text:
                for hand_off in reach.hand_offs(path, text, pin, frozenset({0})):
                    if hand_off.call is not None and not self._shadowed(hand_off.call, pin, text, path):
                        found[id(hand_off.call)] = hand_off.call
        return sorted(found.values(), key=lambda c: (c.lineno, c.col_offset))

    def _shadowed(self, call: ast.Call, pin: str, text: str, path: str) -> bool:
        """Whether ``call`` is of a name ``pin`` is imported under that the file binds again
        (:func:`aliases`)."""
        name = call.func.id if isinstance(call.func, ast.Name) else pin
        if name == pin or not re.search(rf"\b{pin}[\s\\]+as[\s\\]+{re.escape(name)}\b", text):
            return False
        return self._file(path, text).bound.get(_nfkc(name)) != 1


def _in_body(node: ast.AST, scope: ast.AST) -> bool:
    body = scope.body if isinstance(scope.body, list) else [scope.body]
    return any(node is s for s in body)  # identity: nodes of one parse


def _assigns(statement: ast.AST, target: ast.Name) -> bool:
    return _target(statement) is target  # identity: nodes of one parse


def _target(statement: ast.AST) -> ast.Name | None:
    """The one name a plain ``NAME = value`` (annotated or not) binds."""
    if isinstance(statement, ast.Assign) and len(statement.targets) == 1:
        target = statement.targets[0]
    elif isinstance(statement, ast.AnnAssign) and statement.value is not None and statement.simple:
        target = statement.target
    else:
        return None
    return target if isinstance(target, ast.Name) else None


def _from(statement: ast.ImportFrom, node: ast.Name, file: _File) -> tuple[_Package | None, str]:
    """The module ``from M import N as K`` imports ``K`` from, and ``N``."""
    alias = next(a for a in statement.names if _nfkc(a.asname or a.name) == _nfkc(node.id))
    if file.path is None:
        return None, alias.name
    parts = tuple(statement.module.split(".")) if statement.module else ()
    return _Package(file.path, _Module(statement.level, parts)), _nfkc(alias.name)


def _argument(call: ast.Call, function: ast.AST, name: str, method: bool) -> ast.expr | None:
    """What ``call`` hands parameter ``name`` of ``function``: the argument, or its default."""
    arguments = function.args
    positional = [*arguments.posonlyargs, *arguments.args]
    for keyword in call.keywords:
        if keyword.arg in (name, None):
            return keyword.value
    names = [a.arg for a in positional]
    if name in names:
        index = names.index(name) - (1 if method and not any(
            isinstance(d, ast.Name) and d.id == "staticmethod" for d in function.decorator_list
        ) else 0)
        for at, argument in enumerate(call.args):
            if isinstance(argument, ast.Starred) and at <= index:
                return argument.value
            if at == index:
                return argument
        defaults = dict(zip(names[len(names) - len(arguments.defaults):], arguments.defaults))
        return defaults.get(name)
    return dict(zip([a.arg for a in arguments.kwonlyargs], arguments.kw_defaults)).get(name)


def _expression(node: Node, calls: dict[Span, ast.Call]) -> ast.expr | None:
    """Python's own node for the tree-sitter argument ``node`` of a call."""
    call = node.parent
    while call is not None and call.type != "call":
        call = call.parent
    if call is None:
        return None
    found = calls.get((*call.start_point, *call.end_point))
    if found is None:
        return None
    while node.type == "parenthesized_expression":
        inner = [c for c in node.named_children if not c.is_extra]
        if len(inner) != 1:
            return None
        node = inner[0]
    for value in [*found.args, *(k.value for k in found.keywords)]:
        if (value.lineno - 1, value.col_offset) == tuple(node.start_point):
            return value
    return None
