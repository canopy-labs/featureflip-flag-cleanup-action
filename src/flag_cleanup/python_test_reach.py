"""What a Python test runs while a patch of the flag's accessor is in place.

Questions of :mod:`flag_cleanup.python_accessor_patches`, about a patch the run cannot follow
to the read it answers:

* **Does a test, with the patch in place, leave for code it does not name?**
  (:meth:`Reach.left`) A request on a test client, or a function looked up at run time.
* **Which tests run with a patch made outside a test?** (:meth:`Reach.left_by_any`) One in a
  fixture, a base class or a helper, of this file or another.
* **Does a test provably run nothing that reads the flag?** (:meth:`Reach.runs_no_read`)

A test is walked in the order its runner takes: the fixtures by scope, ``setUp``, the test. The
patch counts from the call that makes it to the end of the ``with`` around it. A function that is
only handed on (what a fixture returns) runs where it is used. Only test support is followed: a file named for tests, or one
that imports a testing or mocking library.
"""

from __future__ import annotations

import configparser
import re
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from tree_sitter import Node

from flag_cleanup import mock_stubs, python_accessor_patches as patches, python_patches, syntax

if TYPE_CHECKING:
    from flag_cleanup.python_accessor_patches import Context

_text = patches._text
_inner = patches._definition_of

_REQUESTS = frozenset({"get", "post", "put", "patch", "delete", "head", "options", "request", "open"})
#: What only a client that is known for one has: Django's, and WebTest's.
_CLIENT_REQUESTS = _REQUESTS | {"generic", "post_json", "put_json", "patch_json", "delete_json"}
#: What a test calls its client when nothing says what it is (a plugin's fixture).
_CLIENT_NAME = re.compile(r"(?:^|[._])client$")
#: Classes of a test client. A request factory only builds a request: the test names the view it hands that to.
_CLIENTS = frozenset({"Client", "AsyncClient", "APIClient", "TestClient", "FlaskClient", "TestApp", "DjangoTestApp"})
#: A module of a testing library: ``django.test``, ``starlette.testclient``, ``webtest``.
_TESTING = re.compile(r"(?:^|[._])(?:tests?|testing|testclient|webtest|test_utils|test_client)(?:$|[._])")
_LIBRARIES = re.compile(r"^(?:django|rest_framework|starlette|fastapi|flask|werkzeug|webtest|django_webtest|aiohttp|ninja|litestar|sanic_testing)\b")
#: The same, when the checkout holds the library.
_VENDORED = re.compile(r"/(?:django|rest_framework|starlette|fastapi|flask|werkzeug|webtest)/(?:\w+/)*\w*(?:test|client)\w*\.py$")
_SUPPORT = re.compile(r"^(?:pytest\w*|unittest|mock|nose2?|webtest|django_webtest)\b")
#: Functions that find a module, or a member of one, by a string.
_LOOKUPS = frozenset({"import_module", "import_string", "__import__"})
_TEST_FILE = re.compile(r"(?:^|/)[^/]*(?:test|conftest)[^/]*(?:/|$)", re.IGNORECASE)
#: What a file that is no test file by its name spells when its imports make it test support.
_MAY_SUPPORT = re.compile(
    r"(?<![^\W_])(?:pytest|(?:tests?|testing|testclient|webtest|unittest|mock|nose2?)(?![^\W_]))|\b(?:return_value|side_effect)\b"
)
_MAY_SUPPORT_HINTS = ("test", "mock", "nose", "return_value", "side_effect")
_LIMIT = 400

REQUEST = "makes a request through a client, and this run cannot tell whether the page it asks for reads this flag"
LOOKUP = "looks up at run time what it calls, and this run cannot tell whether that reads this flag"
TOO_MUCH = "runs more helpers than this run follows, and it cannot tell whether they read this flag"
READS = "uses code that reads this flag"

#: What an expression is: a test client, something only its name says is one, something else.
_CLIENT, _NAMED, _OTHER = "client", "named", "other"

#: Builtins that run nothing they are handed.
_PLAIN = frozenset(
    "abs all any bool dict divmod enumerate float frozenset int isinstance len list max min print range repr reversed round set sorted str sum tuple type zip".split()
)
_SCOPES = {"session": 0, "package": 1, "module": 2, "class": 3, "function": 4}
_LITERAL = frozenset({"string", "concatenated_string", "integer", "float", "true", "false", "none", "list", "dictionary", "set", "tuple"})


@dataclass
class _File:
    path: str
    root: Node
    #: Local name -> what an import can bind it to (:func:`python_accessor_patches._imported_names`).
    imported: dict[str, list[tuple[str, str | None]]]
    #: Local name -> its dotted origin.
    dotted: dict[str, str]
    #: Module-level definitions, by name.
    top: dict[str, Node]
    #: Whether it is test support.
    followed: bool
    #: Name -> ``(the function it is given in, value)``, off an assignment or a ``with``.
    given: dict[str, list[tuple[int | None, Node]]] = field(default_factory=dict)
    fixtures: dict[str, Node] = field(default_factory=dict)
    #: The files a ``from .features import *`` of its top takes every name of.
    stars: list[str] = field(default_factory=list)
    #: What each class binds in its body, by the class's start (:meth:`members`).
    bound: dict[int, dict[str, list[Node]]] = field(default_factory=dict)

    def members(self, owner: Node) -> dict[str, list[Node]]:
        """The statements of the class ``owner`` of this file, by the name they bind."""
        if owner.start_byte not in self.bound:
            found = self.bound[owner.start_byte] = {}
            for statement in _statements(owner):
                name = _name(statement) if _inner(statement).type == "function_definition" else _bound(statement)
                if name:
                    found.setdefault(name, []).append(statement)
        return self.bound[owner.start_byte]

    def may_name(self, name: str) -> bool:
        """Whether ``name`` can be a definition of this file or of one it imports from."""
        return bool(self.stars) or name in self.top or name in self.imported


@dataclass(frozen=True)
class _Unit:
    """A function, a method or a class, and the class it runs on."""

    file: _File
    node: Node
    owner: tuple[_File, Node] | None = None

    @property
    def key(self) -> tuple[str, int, tuple[str, int] | None]:
        return self.file.path, self.node.start_byte, self.owner and (self.owner[0].path, self.owner[1].start_byte)

    def holds(self, at: tuple[str, int]) -> bool:
        return self.file.path == at[0] and self.node.start_byte <= at[1] < self.node.end_byte


@dataclass
class _Table:
    """The fixtures a test sees."""

    #: Name -> what it can be, nearest first.
    named: dict[str, list[_Unit]] = field(default_factory=dict)
    #: Those that run unasked, in the order a runner takes them.
    unasked: list[str] = field(default_factory=list)


@dataclass
class _Test:
    unit: _Unit
    test: python_patches._Test
    #: The file it is collected from.
    path: str


def _function_around(node: Node) -> Node | None:
    current = node.parent
    while current is not None and current.type != "function_definition":
        current = current.parent
    return current


def _class_of(node: Node) -> Node | None:
    block = node.parent
    owner = block.parent if block is not None and block.type == "block" else None
    return owner if owner is not None and owner.type == "class_definition" else None


def _name(statement: Node) -> str:
    return _text(_inner(statement).child_by_field_name("name"))


def _decorators(statement: Node) -> list[Node]:
    return [c for c in statement.children if c.type == "decorator"] if statement.type == "decorated_definition" else []


def _fixture(statement: Node) -> str | None:
    """The name ``statement`` can be asked for as a fixture."""
    decorators = " ".join(map(_text, _decorators(statement)))
    if not re.search(r"fixture\b", decorators):
        return None
    given = re.search(r"""\bname\s*=\s*["'](\w+)["']""", decorators)
    return given[1] if given else _name(statement)


def _autouse(statement: Node) -> bool:
    return any(re.search(r"\bautouse\b(?!\s*=\s*False)", _text(d)) for d in _decorators(statement))


def _statements(owner: Node) -> list[Node]:
    body = _inner(owner).child_by_field_name("body")
    return [] if body is None else body.named_children


def _methods(owner: Node) -> Iterator[tuple[str, Node]]:
    for statement in _statements(owner):
        if _inner(statement).type == "function_definition":
            yield _name(statement), statement


def _parameters(statement: Node) -> list[str]:
    """The parameters of a function that have no default: a fixture or a test asks for these."""
    parameters = _inner(statement).child_by_field_name("parameters")
    found = []
    for child in parameters.named_children if parameters is not None else ():
        if child.type == "typed_parameter":
            child = child.named_children[0]
        if child.type == "identifier":
            found.append(_text(child))
    return found


def _strings(call: Node) -> list[str]:
    return [t for n in mock_stubs._walk(call) if n.type == "string" and (t := python_patches._string(n)) is not None]


class _Texts:
    """Files with their texts, asked for the words they spell. The first questions search the
    texts; a checkout whose test files each have a patch of their own asks once per file, so
    the words are then read into an index, once."""

    #: How many questions searching answers. Reading the index costs about as many.
    SEARCHES = 24

    def __init__(self, sources: list[tuple[str, str]]) -> None:
        self.sources = sources
        self.at = {path: n for n, (path, _) in enumerate(sources)}
        self.text = dict(sources).__getitem__
        #: How many times all the texts were gone over.
        self.passes = 0
        self._index: dict[str, list[str]] | None = None
        self._below: dict[str, list[str]] | None = None

    def spelling(self, words: Iterable[str]) -> list[str]:
        """The files that spell one of ``words``, in order."""
        known = sorted(words)
        if not known:
            return []
        plain = all(re.fullmatch(r"\w+", w) for w in known)
        if self._index is None and plain and self.passes >= self.SEARCHES:
            self.passes += 1
            self._index = {}
            for path, text in self.sources:
                for word in set(re.findall(r"\w+", text)):
                    self._index.setdefault(word, []).append(path)
        if self._index is not None and plain:
            return sorted({p for w in known for p in self._index.get(w, ())}, key=self.at.__getitem__)
        self.passes += 1
        whole = re.compile(rf"(?<!\w)(?:{'|'.join(map(re.escape, known))})(?!\w)")
        # Most files hold none of them, which is told much faster without the pattern.
        return [p for p, text in self.sources if any(w in text for w in known) and whole.search(text)]

    def under(self, directory: str) -> list[str]:
        """The files in ``directory`` and below it."""
        if self._below is None:
            self._below = {}
            for path, _ in self.sources:
                for parent in Path(path).parents:
                    self._below.setdefault(str(parent), []).append(path)
        return self._below.get(directory, [])


class Reach:
    def __init__(self, context: Context, before: bool = False) -> None:
        self.context = context
        #: Whether it reads the files as they were before the run.
        self.before = before
        self._root = str(Path(context.repo_dir).resolve())
        self._parsed: dict[str, _File | None] = {}
        self._tables: dict[tuple[str, int | None], _Table] = {}
        self._directories: dict[str, list[_File]] = {}
        self._configured: tuple[str, ...] | None = None
        self._edges: dict[tuple, tuple[list[_Unit], frozenset[str]]] = {}
        self._support: dict[tuple, tuple[list[_Unit], frozenset[str]]] = {}
        self._reads: dict[tuple[str, str | None], bool] = {}
        self._closed: dict[tuple[str, int], bool] = {}
        self._again: dict[tuple, list] = {}
        self._telling: dict[tuple, tuple[bool, bool]] = {}
        self._globs: list[str] | None = None
        self._collected: dict[str, bool] = {}
        self._sorted: tuple[_Texts, _Texts] | None = None
        self._unrelated: dict[str, bool] = {}
        self._lent: dict[str, bool] = {}
        #: The last tree of a file that was found to say what the known one says.
        self._same: dict[str, Node] = {}
        if before:
            self._sorted, self._collected, self._globs = context.reach._apart(), context.reach._collected, context.reach._globs
        if before and not self._support_changed():
            # What the test support names is what it named after the run, and most of that is known.
            known = context.reach
            self._edges, self._support, self._unrelated = known._edges, known._support, known._unrelated
            self._tables, self._directories = known._tables, known._directories

    def _support_changed(self) -> bool:
        """Whether the run changed a file that is, or was, test support."""
        after = self.context.reach
        for path, text in self.context.originals.items():
            now = after.text_of(path)
            if now != text and (now is None or not (after._is_unrelated(path, text) and after._is_unrelated(path, now))):
                return True
        return False

    # --- files --------------------------------------------------------------------

    def collects(self, path: str) -> bool:
        """:func:`python_accessor_patches._tests_in` for a file of this checkout, asked of git once."""
        if self._globs is None:
            files, _ = patches._collection(str(Path(self.context.repo_dir) / "conftest.py"))
            self._globs = [f for f in files if any(c in f for c in "*?[")]
        if path not in self._collected:
            self._collected[path] = patches._matches(path.rpartition("/")[2], self._globs)
        return self._collected[path]

    def _build(self, path: str, root: Node) -> _File:
        relative = path.removeprefix(self._root)
        imports: list[Node] = []
        assigning: list[Node] = []
        for node in mock_stubs._walk(root):
            if node.type in ("import_statement", "import_from_statement"):
                imports.append(node)
            elif node.type in ("assignment", "as_pattern"):
                assigning.append(node)
        dotted = patches._bindings(root, imports)
        followed = (
            _TEST_FILE.search(relative) is not None
            or any(_SUPPORT.search(d) or _TESTING.search(d.rpartition(".")[0]) for d in dotted.values())
            or re.search(r"\b(?:return_value|side_effect)\b", _text(root)) is not None
        )
        top = patches._top_level(root)
        result = _File(path, root, patches._imported_names(root, path, self.context.modules, imports), dotted, top, followed)
        if followed:
            result.fixtures = {name: s for s in top.values() if (name := _fixture(s)) is not None}
            for statement in root.named_children:
                if statement.type == "import_from_statement" and any(c.type == "wildcard_import" for c in statement.children):
                    result.stars += sorted(patches._module_files(statement, path, self.context.modules))
        for node in assigning:
            left = value = None
            if node.type == "assignment":
                left, value = node.child_by_field_name("left"), node.child_by_field_name("right")
            elif node.type == "as_pattern" and node.named_children:
                left, value = node.child_by_field_name("alias"), node.named_children[0]
            if left is None or value is None:
                continue
            # A test reads what `setUpClass` stores on `cls`, or a fixture on `request.cls`, off `self`.
            name = re.sub(r"^(?:cls|request\.(?:cls|instance))\.", "self.", _text(left))
            around = _function_around(node)
            result.given.setdefault(name, []).append((around.start_byte if around is not None else None, value))
        return result

    def file(self, path: str) -> _File | None:
        if path not in self._parsed:
            text = self.text_of(path)
            # Judged before the run and after it, most files are the same.
            known = self.context.reach.file(path) if self.before and text is not None else None
            if known is None or known.root.text != text.encode():  # root-text-ok: compared whole, no offsets
                known = None if text is None else self._build(path, syntax._parse(text, "python"))
            self._parsed[path] = known
        return self._parsed[path]

    def _is_unrelated(self, path: str, text: str) -> bool:
        relative = path.removeprefix(self._root)
        return _TEST_FILE.search(relative) is None and not (
            any(h in text for h in _MAY_SUPPORT_HINTS) and _MAY_SUPPORT.search(text)
        )

    def _support_file(self, path: str) -> _File | None:
        """The file at ``path`` when it is test support. Most are the application's, which
        their text tells, so those are not parsed."""
        if path not in self._parsed:
            if path not in self._unrelated:
                self._unrelated[path] = self._is_unrelated(path, self.text_of(path) or "")
            if self._unrelated[path]:
                return None
        found = self.file(path)
        return found if found is not None and found.followed else None

    def lends(self, path: str) -> bool:
        """Whether a test of another file may run something of the test support at ``path``. What
        a test file defines, only those get that import it."""
        if path not in self._lent:
            self._lent[path] = self._support_file(path) is not None and (
                not self.collects(path) or Path(path).name == "conftest.py" or self._is_brought_in(path)
            )
        return self._lent[path]

    def _is_brought_in(self, path: str) -> bool:
        others = [
            (other, texts.text(other)) for texts in self._apart() for other in texts.spelling({_stem(path)}) if other != path
        ]
        if not others:
            return False
        stem = re.escape(_stem(path))
        spelled = re.compile(rf"\bfrom\b[^\n]*\b{stem}\b|\bimport\b\s*(?:\([^)]*?|[^\n(]*?)\b{stem}\b")
        plugin = re.compile(rf"\bpytest_plugins\b[^\]]*\b{stem}\b")
        for other, text in others:
            if plugin.search(text):
                return True
            file = self._support_file(other) if spelled.search(text) else None
            if file is not None and (
                path in file.stars or any(path == f for found in file.imported.values() for f, _ in found)
            ):
                return True
        return False

    def text_of(self, path: str) -> str | None:
        if self.before:
            return self.context.before(path)
        try:
            return Path(path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None

    def _adopted(self, path: str, node: Node) -> _File:
        """The file at ``path`` as the tree of ``node`` has it."""
        while node.parent is not None:
            node = node.parent
        known = self._parsed.get(path)
        if known is not None and path in self._same and self._same[path].id == node.id:
            return known
        self._same[path] = node
        if known is None or known.root.text != node.text:  # root-text-ok: compared whole, no offsets
            self._parsed[path] = known = self._build(path, node)
            self._tables.clear()
            self._directories.clear()
            self._edges.clear()
            self._support.clear()
            self._again.clear()
            self._telling.clear()
        return known

    # --- names --------------------------------------------------------------------

    def _definitions(self, file: _File, name: str, depth: int = 4) -> Iterator[tuple[_File, Node]]:
        """What ``name`` can be in ``file``: its own definition, or that of a followed file it
        is imported from."""
        if name in file.top:
            yield file, file.top[name]
        elif depth:
            taken = [(path, name) for path in file.stars]
            for path, member in file.imported.get(name, taken):
                other = self._support_file(path) if member is not None else None
                if other is not None:
                    yield from self._definitions(other, member, depth - 1)

    def _named(self, file: _File, node: Node) -> Iterator[tuple[_File, Node]]:
        """What the expression ``node`` can name: ``helper``, or ``helpers.helper``."""
        if node.type == "identifier":
            yield from self._definitions(file, _text(node))
        elif node.type == "attribute":
            holder, member = node.child_by_field_name("object"), _text(node.child_by_field_name("attribute"))
            for path, inside in file.imported.get(_text(holder).split(".", 1)[0], ()):
                other = self._support_file(path) if inside is None else None
                if other is not None:
                    yield from self._definitions(other, member)

    def _origins(self, file: _File, name: str, depth: int = 4) -> Iterator[tuple[_File, Node] | str]:
        """What ``name`` is, in whichever file of the checkout: its definition, or the dotted
        name of something no file of the checkout defines."""
        head, _, rest = name.partition(".")
        if not rest and head in file.top:
            yield file, file.top[head]
            return
        dotted = file.dotted.get(head)
        found = False
        for path, member in file.imported.get(head, ()) if depth else ():
            wanted = member if not rest else rest.rpartition(".")[2] if member is None else None
            other = self.file(path) if wanted is not None else None
            if other is not None and (wanted in other.top or wanted in other.imported):
                found = True
                yield from self._origins(other, wanted, depth - 1)
        if not found and dotted is not None:
            yield f"{dotted}.{rest}" if rest else dotted

    def lineage(self, file: _File, owner: Node, depth: int = 8) -> list[tuple[_File, Node]]:
        """``owner`` and the classes of the checkout it is built on, nearest first."""
        found = [(file, owner)]
        bases = _inner(owner).child_by_field_name("superclasses")
        for base in bases.named_children if bases is not None and depth else ():
            for where, statement in self._named(file, base):
                if _inner(statement).type == "class_definition" and _inner(statement).id != _inner(owner).id:
                    found += self.lineage(where, statement, depth - 1)
        return found

    def _is_client_class(self, file: _File, name: str, depth: int = 6) -> bool | None:
        """Whether the class ``name`` is a test client: by its import, or by its base class."""
        answers = set()
        for origin in self._origins(file, name) if depth else ():
            spelled = file.dotted.get(name.split(".", 1)[0], "")
            if isinstance(origin, str) or _LIBRARIES.search(spelled) and _TESTING.search(spelled):
                spelled = origin if isinstance(origin, str) else spelled + name[len(name.split(".", 1)[0]):]
                module, _, last = spelled.rpartition(".")
                if last in _CLIENTS and _TESTING.search(module):
                    return True
                answers.add(False if last[:1].isupper() else None)
                continue
            where, statement = origin
            if _inner(statement).type == "class_definition":
                if _VENDORED.search(where.path) and _name(statement) in _CLIENTS:
                    return True
                bases = _inner(statement).child_by_field_name("superclasses")
                if any(self._is_client_class(where, _text(b), depth - 1) for b in (bases.named_children if bases is not None else ())):
                    return True
                answers.add(False)
            elif (value := _assigned(statement)) is not None and value.type in ("identifier", "attribute"):
                answers.add(self._is_client_class(where, _text(value), depth - 1))
            else:
                answers.add(None)
        return True if True in answers else False if answers == {False} else None

    # --- fixtures -------------------------------------------------------------------

    def _conftests(self, path: str) -> list[_File]:
        """The ``conftest.py`` files whose fixtures a test at ``path`` sees, nearest first."""
        directory = str(Path(path).parent)
        if directory not in self._directories:
            root = Path(self.context.repo_dir).resolve()
            found = []
            for parent in Path(path).parents:
                if parent != root and root not in parent.parents:
                    break
                if (parent / "conftest.py").is_file() and (known := self.file(str(parent / "conftest.py"))) is not None:
                    found.append(known)
            self._directories[directory] = found
        return self._directories[directory]

    def _brought(self, file: _File) -> Iterator[tuple[str, _Unit]]:
        """The fixtures at the top of ``file``: its own, the imported ones and its plugins'."""
        for name, statement in file.fixtures.items():
            yield name, _Unit(file, statement)
        for local, targets in file.imported.items():
            for path, member in targets:
                other = self._support_file(path) if member is not None else None
                for inner, statement in self._definitions(other, member) if other is not None else ():
                    if (called := _fixture(statement)) is not None:
                        yield local if called == member else called, _Unit(inner, statement)
        for node in file.root.named_children:
            if node.type == "import_from_statement" and any(c.type == "wildcard_import" for c in node.children):
                yield from self._plugin(_text(node.child_by_field_name("module_name")))
        if "pytest_plugins" in file.top:
            for dotted in _strings(file.top["pytest_plugins"]):
                yield from self._plugin(dotted)

    def _plugin(self, dotted: str) -> Iterator[tuple[str, _Unit]]:
        for path in self.context.modules.find(dotted):
            other = self._support_file(path)
            for name, statement in other.fixtures.items() if other is not None else ():
                yield name, _Unit(other, statement)

    def _table(self, file: _File, owner: tuple[_File, Node] | None) -> _Table:
        """The fixtures a test of ``file`` on the class ``owner`` sees."""
        key = (file.path, owner and owner[1].start_byte)
        if key in self._tables:
            return self._tables[key]
        levels: list[list[tuple[str, _Unit]]] = []  # nearest first
        around = owner[1] if owner is not None else None
        while around is not None:  # the classes it is nested in too
            level = [
                (called, _Unit(where, statement, owner))
                for where, cls in self.lineage(owner[0], around)
                for statement in _statements(cls)
                if (called := _fixture(statement)) is not None
            ]
            levels.append(level)
            around = around.parent
            while around is not None and around.type != "class_definition":
                around = around.parent
        for where in [file, *(c for c in self._conftests(file.path) if c.path != file.path)]:
            levels.append(list(self._brought(where)))
        table = _Table()
        for level in levels:
            for called, unit in level:
                table.named.setdefault(called, []).append(unit)
        table.unasked = [*self._asked()]
        for level in reversed(levels):  # the outermost first, each in the order of its names
            table.unasked += sorted({called for called, unit in level if _autouse(unit.node)})
        self._tables[key] = table
        return table

    def _asked(self) -> tuple[str, ...]:
        """The fixtures the pytest configuration names for every test."""
        if self._configured is None:
            import tomllib

            root, words = Path(self.context.repo_dir), []
            try:
                data = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
                options = data.get("tool", {}).get("pytest", {}).get("ini_options", {}).get("usefixtures", [])
                words += options.split() if isinstance(options, str) else [str(o) for o in options]
            except (OSError, ValueError, AttributeError):
                pass
            for name, section in (("pytest.ini", "pytest"), ("tox.ini", "pytest"), ("setup.cfg", "tool:pytest")):
                parser = configparser.ConfigParser(interpolation=None)
                try:
                    parser.read(root / name, encoding="utf-8")
                except (configparser.Error, UnicodeDecodeError):
                    continue
                words += parser.get(section, "usefixtures", fallback="").split()
            self._configured = tuple(words)
        return self._configured

    # --- the order of a test ----------------------------------------------------------

    def _marked(self, test: _Test, lineage: list[tuple[_File, Node]]) -> tuple[list[str], set[str]]:
        """The fixtures the marks of ``test``, its classes and its module ask for, and the
        parameters they give values to."""
        file = self._parsed[test.path]
        marks = [*reversed(_decorators(test.unit.node))]  # the nearest is applied first
        for _, cls in lineage:
            marks += reversed(_decorators(cls if cls.type == "decorated_definition" or cls.parent is None else cls.parent))
            marks += [s for s in _statements(cls) if _text(s).startswith("pytestmark")]
        marks += [file.top["pytestmark"]] if "pytestmark" in file.top else []
        asked: list[str] = []
        valued: set[str] = set()
        for mark in list(marks):  # `@off`, a mark another file made
            for name in mock_stubs._walk(mark):
                if name.type == "identifier":
                    marks += [s for _, s in self._definitions(file, _text(name)) if _assigned(s) is not None]
        for mark in marks:
            for call in mock_stubs._walk(mark):
                if call.type != "call":
                    continue
                callee = _text(call.child_by_field_name("function"))
                if callee.endswith("usefixtures"):
                    asked += _strings(call.child_by_field_name("arguments"))
                elif callee.endswith("parametrize"):
                    positional, keywords = python_patches._arguments(call)
                    names = positional[0] if positional else keywords.get("argnames")
                    if names is not None and "indirect" not in keywords:
                        valued |= {w for text in _strings(names) for w in re.findall(r"\w+", text)}
        return asked, valued

    def _plan(self, test: _Test) -> tuple[list[tuple[str | None, _Unit]], _Table]:
        """What a runner runs for ``test``, in order: ``(the fixture's name, or None, unit)``."""
        unit = test.unit
        file = self._parsed[test.path]
        table = self._table(file, unit.owner)
        lineage = self.lineage(*unit.owner) if unit.owner is not None else []
        asked, valued = self._marked(test, lineage)
        own: dict[int, list[_Unit]] = {2: [], 3: [], 4: [], 5: []}
        for name, statement in file.top.items():
            if _inner(statement).type == "function_definition":
                level = {"setUpModule": 2, "setup_module": 2, "setup_function": 4}.get(name)
                if level is not None and not (level == 4 and unit.owner is not None):
                    own[level].append(_Unit(file, statement))
        taken = set()
        for where, cls in lineage:
            for name, statement in _methods(cls):
                level = {"setUpClass": 3, "setup_class": 3, "setUpTestData": 3, "setup_method": 4, "setUp": 5, "asyncSetUp": 5}.get(name)
                if level is not None and name not in taken:
                    taken.add(name)
                    own[level].append(_Unit(where, statement, unit.owner))
        wanted = [n for n in dict.fromkeys([*table.unasked, *asked, *_parameters(unit.node)]) if n in table.named and n not in valued]
        for name in wanted:  # grows: what they ask for in turn
            wanted += [p for p in _parameters(table.named[name][0].node) if p in table.named and p not in wanted and p not in valued]

        def scope_of(name: str) -> int:
            return _SCOPES.get(_scope(table.named[name][0].node), 4)

        plan: list[tuple[str | None, _Unit]] = []
        done: set[tuple[str, int]] = set()

        def take(name: str, at: int = 0) -> None:
            if (name, at) in done or at >= len(table.named[name]):
                return
            done.add((name, at))
            for parameter in _parameters(table.named[name][at].node):
                if parameter == name:
                    take(name, at + 1)
                elif parameter in table.named and parameter not in valued:
                    take(parameter)
            plan.append((name, table.named[name][at]))

        def comes_first(name: str, setup: _Unit) -> bool:
            """Whether fixture ``name`` runs before a set-up of its scope: one from further out does."""
            fixture = table.named[name][0]
            return name in table.unasked and fixture.owner is None and (setup.owner is not None or fixture.file.path != file.path)

        for level in range(6):
            if level < 5 and own.get(level):
                for name in table.unasked:
                    if name in wanted and scope_of(name) == level and comes_first(name, own[level][0]):
                        take(name)
            plan += [(None, u) for u in own.get(level, ())]
            for name in wanted:
                if scope_of(name) == level:
                    take(name)
        plan.append((None, unit))
        return plan, table

    # --- what a unit can run, whatever the order ------------------------------------------

    def _next(self, unit: _Unit) -> tuple[list[_Unit], frozenset[str]]:
        """What ``unit`` names of the test support, and the fixtures it asks for by a string."""
        if unit.key in self._edges:
            return self._edges[unit.key]
        found: list[_Unit] = []
        words: set[str] = set()
        lineage = self.lineage(*unit.owner) if unit.owner is not None else []
        if _inner(unit.node).type == "class_definition":
            found += [_Unit(f, c, (f, c)) for f, c in self.lineage(unit.file, unit.node)[1:]]
        for node in mock_stubs._walk(unit.node):
            if node.type == "attribute":
                head, member = _text(node.child_by_field_name("object")), _text(node.child_by_field_name("attribute"))
                if head in ("self", "cls", "super()"):
                    found += [_Unit(f, s, unit.owner) for f, c in lineage for s in f.members(c).get(member, ())]
                else:
                    found += [self._as_unit(f, s) for f, s in self._named(unit.file, node)]
                if member == "getfixturevalue" and node.parent.type == "call":
                    words.update(_strings(node.parent))
        for node in patches._references(unit.node, only=unit.file.may_name):
            if not (node.parent is not None and node.parent.type == "attribute"):
                found += [self._as_unit(f, s) for f, s in self._named(unit.file, node) if s.id != unit.node.id]
            elif node.parent.child_by_field_name("object") == node:
                found += [
                    self._as_unit(f, s) for f, s in self._definitions(unit.file, _text(node))
                    if s.id != unit.node.id and _inner(s).type != "function_definition"
                ]
        self._edges[unit.key] = found, frozenset(words)
        return self._edges[unit.key]

    @staticmethod
    def _as_unit(file: _File, statement: Node) -> _Unit:
        return _Unit(file, statement, (file, statement) if _inner(statement).type == "class_definition" else None)

    def _all(self, unit: _Unit) -> tuple[list[_Unit], frozenset[str]]:
        """``unit`` and everything it can run of the test support (:meth:`_next`)."""
        if unit.key not in self._support:
            seen, pending, words = {unit.key: unit}, [unit], set()
            while pending and len(seen) <= _LIMIT:
                following, asked = self._next(pending.pop())
                words |= asked
                for other in following:
                    if other.key not in seen:
                        seen[other.key] = other
                        pending.append(other)
            self._support[unit.key] = list(seen.values()), frozenset(words)
        return self._support[unit.key]

    def _may_run(self, test: _Test) -> list[_Unit]:
        """All that ``test`` can run outside the application, in no order."""
        plan, table = self._plan(test)
        found: dict[tuple, _Unit] = {}
        pending = [u for _, u in plan]
        written = _class_of(test.unit.node)
        if written is not None and written.parent is not None:
            pending += [_Unit(test.unit.file, d, test.unit.owner) for d in _decorators(written.parent)]
        started = set()
        while pending:
            unit = pending.pop()
            if unit.key in started:
                continue
            started.add(unit.key)
            units, words = self._all(unit)
            found.update((u.key, u) for u in units)
            for word in words:
                for other in table.named.get(word, ()):
                    pending += [other, *(u for p in _parameters(other.node) for u in table.named.get(p, ()))]
        return list(found.values())

    # --- the questions ------------------------------------------------------------------

    def _test(self, path: str, test: python_patches._Test) -> _Test:
        file = self._adopted(path, test.outer)
        outer = test.outer
        node = file.root.descendant_for_byte_range(outer.start_byte, outer.end_byte)
        while node is not None and node.type != outer.type:
            node = node.parent
        outer = node if node is not None else outer
        owner = _class_of(outer)
        return _Test(_Unit(file, outer, None if owner is None else (file, owner)), test, path)

    def set_again(self, path: str, test: python_patches._Test, among: Iterable[str]) -> list[tuple[Node, str, Node, Node | str]]:
        """Where a helper of one of the files ``among`` that ``test`` can run sets what an
        accessor answers (:func:`python_accessor_patches._resets`): ``(its file's root, …)``."""
        among = set(among) - {path}
        found = []
        for unit in self._may_run(self._test(path, test)):
            if unit.file.path not in among:
                continue
            if unit.key not in self._again:
                self._again[unit.key] = [(unit.file.root, *r) for r in patches._resets(unit.node, self.context.names)]
            found += self._again[unit.key]
        return found

    def covered(self, path: str, patch: patches.Patch) -> list[_Test]:
        """The tests that run ``patch`` of the file at ``path``, of this file or another."""
        at = (path, patch.call.start_byte)
        tests = [self._test(path, patch.test)] if patch.test is not None else self._with(self._adopted(path, patch.call), at)
        return [t for t in tests if any(u.holds(at) for u in self._may_run(t))]

    def left(self, path: str, test: python_patches._Test, patch: patches.Patch, folded: frozenset[str]) -> str | None:
        """Why what ``test`` runs with its own ``patch`` in place cannot be told, if so."""
        own = self._test(path, test)
        units = self._may_run(own)
        if len(units) > _LIMIT:
            return TOO_MUCH
        if not any(self._interesting(u, folded)[0] for u in units):
            return None
        run = _Run(self, own, (path, patch.call.start_byte), folded, reads=False)
        run.go()
        if not run.hit:  # held in a way the walk does not follow
            run = _Run(self, own, (path, patch.call.start_byte), folded, reads=False)
            run.go(started=True)
        return run.why

    def left_by_any(
        self, path: str, patch: patches.Patch, folded: frozenset[str]
    ) -> tuple[str, python_patches._Test, str] | None:
        """``(file, test, why)`` of the first test that runs with ``patch``, made outside a
        test of the file at ``path``, and then runs, or may run, a read of the flag."""
        for test, why in self._run_all(path, patch, folded):
            if why is not None:
                return test.path, test.test, why
        return None

    def running(self, path: str, patch: patches.Patch, folded: frozenset[str]) -> Iterator[tuple[_Test, str | None]]:
        """The tests that run with ``patch``, of the file at ``path``, in place and may then get
        to a read, and why it cannot be told or that they do (:data:`READS`)."""
        if patch.test is None or patch.leaks:
            yield from self._run_all(path, patch, folded)
            return
        own = self._test(path, patch.test)
        if any(any(self._interesting(u, folded)) for u in self._may_run(own)):
            run = _Run(self, own, (path, patch.call.start_byte), folded, reads=True, ends=patch.ends)
            run.go()
            yield own, run.why

    def _run_all(self, path: str, patch: patches.Patch, folded: frozenset[str]) -> Iterator[tuple[_Test, str | None]]:
        file = self._adopted(path, patch.call)
        at = (path, patch.call.start_byte)
        # Once a fixture of a wider scope has run, its patch stays for the tests after it, and so
        # does one that is never taken out.
        stays = {"session"} if patch.leaks else {_scope(u.node) for u in self._making(file, at)} - {"function"}
        after: set[object] = set()
        for test in self._with(file, at):
            units = self._may_run(test)
            here = test.unit.owner[1].start_byte if test.unit.owner is not None and stays == {"class"} else None
            started = self._always(file, at) or (test.path, here) in after
            if not started and not any(u.holds(at) for u in units):
                continue
            if stays:
                after.add((test.path, here))
            if not any(any(self._interesting(u, folded)) for u in units):
                continue
            run = _Run(self, test, at, folded, reads=True, ends=patch.ends | patch.others)
            run.go(started=started)
            if started or run.hit:
                yield test, run.why

    def _making(self, file: _File, at: tuple[str, int]) -> list[_Unit]:
        """The fixtures of the file at ``at`` that the patch is written in."""
        units = [_Unit(file, s) for s in file.fixtures.values()]
        units += [
            _Unit(file, s) for c in file.top.values() if _inner(c).type == "class_definition"
            for s in _statements(_inner(c)) if _fixture(s) is not None
        ]
        return [u for u in units if u.holds(at)]

    @staticmethod
    def _always(file: _File, at: tuple[str, int]) -> bool:
        """Whether importing ``file`` makes the patch: a statement of the module starts it."""
        for statement in file.root.named_children:
            if statement.start_byte <= at[1] < statement.end_byte:
                if statement.start_byte == at[1]:
                    return statement.type == "expression_statement"  # `features.has = fake`
                if statement.type != "expression_statement":
                    return _stored_on_import(file.root, statement, at[1])
                return statement.type == "expression_statement" and _assigned(statement) is None
        return False

    def _interesting(self, unit: _Unit, folded: frozenset[str]) -> tuple[bool, bool]:
        """Whether ``unit`` spells anything that could be a request or a look-up, and a read."""
        key = (unit.key, folded)
        if key not in self._telling:
            self._telling[key] = self._tells(unit, folded)
        return self._telling[key]

    def _tells(self, unit: _Unit, folded: frozenset[str]) -> tuple[bool, bool]:
        leaves = reads = False
        for node in mock_stubs._walk(unit.node):
            if node.type == "attribute" and _text(node.child_by_field_name("attribute")) in _CLIENT_REQUESTS:
                leaves = True
            if node.type == "identifier":
                name = _text(node)
                called = unit.file.dotted.get(name, name).rpartition(".")[2]
                leaves = leaves or called in _LOOKUPS or called == "resolve"
                reads = reads or any(p in folded for p, _ in unit.file.imported.get(name, ()))
        return leaves, reads

    def _with(self, file: _File, at: tuple[str, int], among: set[str] | None = None) -> Iterator[_Test]:
        """The tests that may run the patch at ``at``: of ``file``, and of the files that spell
        a name leading to it. Only those ``among`` some files, when it is given."""
        if among is None or file.path in among:
            yield from self._tests_of(file)
        if among is not None and among <= {file.path} or not self.lends(file.path):
            return
        words: set[str] = set()
        below: list[Path] = []
        if self._always(file, at) and Path(file.path).name == "conftest.py":
            below.append(Path(file.path).parent)
        elif self._always(file, at):
            words.add(_stem(file.path))
        for path in self.leading([file], lambda unit: unit.holds(at), words, below):
            if path != file.path and (among is None or path in among):
                other = self.file(path)
                if other is not None:
                    yield from self._tests_of(other)

    def leading(
        self, starts: list[_File], holds: Callable[[_Unit], bool], words: set[str], below: list[Path]
    ) -> Iterator[str]:
        """The test files that spell a name leading to a unit that ``holds``, in the files
        ``starts``, or run it unasked. ``words`` are names known to lead there, and every test
        under the directories, or bringing in the files, ``below`` runs it unasked."""
        helpers, collected = self._apart()
        carriers = {file.path for file in starts}

        def carry(other: _File) -> None:
            """Takes in the names of ``other`` that lead there."""
            for name, statement in other.top.items():
                if name in words and other.path not in carriers:
                    continue
                units, asked = self._all(self._as_unit(other, statement))
                asks = {w for u in units for w in _asks(u.node)} | asked
                if any(holds(u) for u in units) or asks & words:
                    called = _fixture(statement) or name
                    words.update((name, called))
                    if _fixture(statement) is not None and (_autouse(statement) or called in self._asked()):
                        # One in a helper file covers whoever brings it in.
                        place = Path(other.path).parent if Path(other.path).name == "conftest.py" else Path(other.path)
                        if place not in below:
                            below.append(place)

        for file in starts:
            carry(file)
        asked: set[str] = set()
        while True:
            # A file is looked at again only for a name that is new.
            unasked = {_stem(str(b)) for b in below if b.suffix == ".py"}
            new = {*words, *unasked} - asked
            if not new:
                break
            asked |= new
            for path in helpers.spelling(new):
                other = self._support_file(path) if path not in carriers else None
                if other is None:
                    continue
                if other.path.endswith("/conftest.py") and any(
                    _autouse(u.node) and (holds(u) or name in words) for name, u in self._brought(other)
                ):
                    directory = Path(path).parent
                    if directory not in below:
                        below.append(directory)
                carry(other)
        found = set(collected.spelling({*words, *unasked}))
        for directory in below:
            if directory.suffix != ".py":
                found.update(collected.under(str(directory)))
        yield from sorted(found, key=collected.at.__getitem__)

    def _apart(self) -> tuple[_Texts, _Texts]:
        """The checkout's helper files, ``conftest.py`` among them, and its test files, with their texts."""
        if self._sorted is None:
            sources = self.context.sources()
            self._sorted = (
                _Texts([(p, t) for p, t in sources if (p.endswith("/conftest.py") or not self.collects(p)) and not self._is_unrelated(p, t)]),
                _Texts([(p, t) for p, t in sources if self.collects(p)]),
            )
        return self._sorted

    def _tests_of(self, file: _File) -> Iterator[_Test]:
        """The tests a runner collects from ``file``, those its classes inherit included."""
        for test in patches._tests(file.root, file.path, file.dotted):
            owner = _class_of(test.outer)
            yield _Test(_Unit(file, test.outer, None if owner is None else (file, owner)), test, file.path)
        if not self.collects(file.path):
            return
        _, functions = patches._collection(file.path)
        for statement in file.top.values():
            cls = _inner(statement)
            if cls.type != "class_definition" or cls.child_by_field_name("superclasses") is None:
                continue
            own = {name for name, _ in _methods(cls)}
            for where, base in self.lineage(file, cls)[1:]:
                for name, method in _methods(base):
                    if name not in own and patches._matches(name, functions):
                        own.add(name)
                        yield _Test(_Unit(where, method, (file, cls)), python_patches._test_of(_inner(method), name), file.path)

    # --- reads --------------------------------------------------------------------------

    def reads(self, module: str, member: str | None) -> bool:
        """Whether ``member`` of the module reads the flag, as far as its names go."""
        if (module, member) not in self._reads:
            context = self.context
            found = context.definitions(module, member) if member is not None else None
            self._reads[(module, member)] = found is None or any(
                patches._spells_key(_text(d), context.flag_key)
                or any(re.search(rf"(?<![\w.]){re.escape(t)}(?![\w])", _text(d)) for t in context.texts(m))
                for m, d in found
            )
        return self._reads[(module, member)]

    def runs_no_read(self, path: str, test: python_patches._Test, held: Iterable[patches.Patch]) -> bool:
        """Whether ``test``, with its patches ``held`` in place, provably runs nothing that reads
        the flag: it calls only plain functions of the checkout that call nothing else, and
        builtins, on values those give."""
        own = self._test(path, test).unit
        body = _inner(own.node).child_by_field_name("body")
        unknown = {_text(n) for n in mock_stubs._walk(_inner(own.node).child_by_field_name("parameters")) if n.type == "identifier"}
        for patch in held:
            covered = [body]
            if patch.node.type in ("with_item", "expression_statement"):
                at = body.descendant_for_byte_range(patch.node.start_byte, patch.node.end_byte)
                while at is not None and at.type not in ("with_statement", "block", "function_definition"):
                    before, at = at, at.parent
                if at is not None and at.type == "with_statement" and at.child_by_field_name("body") is not None:
                    covered = [at.child_by_field_name("body")]
                elif at is not None and at == body:
                    covered = [s for s in body.named_children if s.start_byte > before.start_byte]
            outside = {
                _text(n) for n in mock_stubs._walk(body)
                if n.type == "identifier" and not any(c.start_byte <= n.start_byte < c.end_byte for c in covered)
            }
            bound = patches._scope_names(_inner(own.node))
            if not all(self._harmless(own.file, part, (unknown - {"self"}) | outside & bound, True, bound) for part in covered):
                return False
        return True

    def _harmless(self, file: _File, body: Node, unknown: set[str], test: bool, bound: set[str]) -> bool:
        context = self.context
        called: set[int] = set()
        for node in mock_stubs._walk(body):
            if node.type in ("function_definition", "lambda", "class_definition", "await", "yield", "import_statement",
                             "import_from_statement", "global_statement", "nonlocal_statement", "exec_statement", "with_statement", "decorator"):
                if node.type != "with_statement" or not test or not all(
                    _text(c).startswith(("patch", "mock.patch")) for c in node.named_children[0].named_children
                ):
                    return False
            if node.type == "string" and python_patches._string(node) == context.flag_key:
                return False
            if node.type == "call":
                function = node.child_by_field_name("function")
                name = _text(function)
                called |= {n.id for n in mock_stubs._walk(function)} if function.type == "identifier" else {function.id}
                if name.split(".", 1)[0] in ("patch", "mock", "mocker", "monkeypatch") and test:
                    called |= {n.id for n in mock_stubs._walk(node)}
                    continue
                if test and re.fullmatch(r"self\.(?:assert\w+|fail)", name):
                    called |= {n.id for n in mock_stubs._walk(function)}
                    continue
                if name in _PLAIN and name not in bound | set(file.top) | set(file.imported):
                    continue
                if name.rpartition(".")[2] in context.names:
                    keys = [python_patches._string(a) for a in python_patches._arguments(node)[0][:1]]
                    if not keys or keys[0] in (None, context.flag_key):
                        return False
                    called |= {n.id for n in mock_stubs._walk(function)}
                    continue
                if function.type == "attribute" and function.child_by_field_name("object").type in ("string", "call"):
                    continue
                if name.split(".", 1)[0] in bound | unknown:
                    if function.type == "attribute" and name.split(".", 1)[0] not in unknown:
                        continue
                    return False
                targets = [o for o in self._origins(file, name) if not isinstance(o, str)] if "." not in name or name.count(".") == 1 else []
                if len(targets) != 1 or not self._is_closed(*targets[0]):
                    return False
                called |= {n.id for n in mock_stubs._walk(function)}
        for node in patches._references(body):
            if node.id in called:
                continue
            name = _text(node)
            if name in unknown:
                return False
            if name in bound or name in ("True", "False", "None", "self"):
                continue
            value = _assigned(file.top[name]) if name in file.top else None
            if value is None or value.type not in _LITERAL:
                return False
        return True

    def _is_closed(self, file: _File, statement: Node) -> bool:
        key = (file.path, statement.start_byte)
        if key not in self._closed:
            self._closed[key] = False  # one that calls itself is not proven
            if statement.type == "function_definition" and not _text(statement).startswith("async"):
                self._closed[key] = self._harmless(
                    file, statement.child_by_field_name("body"), set(), False, patches._scope_names(statement)
                )
        return self._closed[key]


def _stem(path: str) -> str:
    return Path(path).parent.name if Path(path).name == "__init__.py" else Path(path).stem


def _asks(node: Node) -> list[str]:
    return _parameters(node) if _fixture(node) is not None else []


def _assigned(statement: Node) -> Node | None:
    """The value of a statement ``NAME = value``."""
    inner = statement.named_children[0] if statement.type == "expression_statement" and statement.named_children else None
    return inner.child_by_field_name("right") if inner is not None and inner.type == "assignment" else None


def _bound(statement: Node) -> str | None:
    inner = statement.named_children[0] if statement.type == "expression_statement" and statement.named_children else None
    return _text(inner.child_by_field_name("left")) if inner is not None and inner.type == "assignment" else None


def _stored_on_import(root: Node, statement: Node, at: int) -> bool:
    """Whether importing the file may run the ``features.has = fake`` at ``at``, inside the
    compound ``statement`` of its module: in an ``if`` or a ``try``, or in a function that a
    line of the module calls."""
    node = root.descendant_for_byte_range(at, at + 1)
    while node is not None and not (node.start_byte == at and (
        node.type == "assignment" or node.type == "call" and _text(node.child_by_field_name("function")) == "setattr"
    )):
        if node.start_byte < at:
            return False
        node = node.parent
    while node is not None and node.type not in ("function_definition", "lambda"):
        if node.parent == root:
            return True
        node = node.parent
    if node is None or node.type == "lambda" or _inner(statement) != node:
        return False
    called = f"{_text(node.child_by_field_name('name'))}("
    return any(
        _text(n).startswith(called) for s in root.named_children
        if _inner(s).type not in ("function_definition", "class_definition") and called.encode() in s.text
        for n in mock_stubs._walk(s) if n.type == "call"
    )


def _straight(call: Node) -> bool:
    """Whether the function ``call`` is in surely makes it."""
    at = call.parent
    while at is not None and at.type not in ("function_definition", "lambda", "module"):
        if at.type in ("if_statement", "elif_clause", "else_clause", "for_statement", "while_statement", "except_clause",
                       "match_statement", "conditional_expression", "boolean_operator"):
            return False
        at = at.parent
    return at is not None and at.type != "lambda"


def _scope(statement: Node) -> str:
    """The scope a fixture is declared with."""
    found = re.search(r"""\bscope\s*=\s*["'](\w+)""", " ".join(map(_text, _decorators(statement))))
    return found[1] if found else "function"


@dataclass
class _Later:
    """A function that is handed on: it runs where what holds it is used."""

    node: Node
    frame: _Frame


@dataclass
class _Frame:
    unit: _Unit
    #: The fixture it is, if it is one.
    fixture: str | None = None
    above: _Frame | None = None
    #: Name -> the functions it holds.
    held: dict[str, list[_Later]] = field(default_factory=dict)
    #: What it hands to whoever asked for it.
    out: list[_Later] = field(default_factory=list)
    #: Whether the patch was in place where it yields.
    yielded: bool | None = None


class _Run:
    """One test, walked in order until something it runs with the patch in place says :attr:`why`."""

    def __init__(self, reach: Reach, test: _Test, at: tuple[str, int], folded: frozenset[str], reads: bool,
                 ends: frozenset[int] = frozenset()) -> None:
        #: Where the file of the patch puts the real accessor back.
        self.ends = ends
        self.reach, self.test, self.at, self.folded, self.reads = reach, test, at, folded, reads
        self.on = self.hit = False
        self.why: str | None = None
        #: What ends the patch: ``patcher.stop``.
        self.stopped: str | None = None
        self.plan, self.table = reach._plan(test)
        self.values: dict[str, list[_Later]] = {}
        #: Attribute -> the functions an object made so far answers it with.
        self.members: dict[str, dict[tuple, _Later]] = {}
        self.done: dict[tuple, tuple[bool, list[_Later]]] = {}
        #: ``(file, function, parameter)`` -> what the calls so far handed it.
        self.handed: dict[tuple[str, int, str], set[str | None]] = {}

    def go(self, started: bool = False) -> None:
        for name, unit in self.plan:
            if started and unit is self.test.unit or started and self.reads:  # identity: units
                self.on = True
            if name is not None:
                self.fixture(name, unit)
            else:
                self.unit(unit, test=unit is self.test.unit)  # identity: units
            if self.why is not None:
                return

    def ask(self, name: str) -> None:
        """Runs a fixture and those it asks for, but one that has run."""
        if name in self.values or name not in self.table.named:
            return
        unit = self.table.named[name][0]
        self.values[name] = []
        for parameter in _parameters(unit.node):
            self.ask(parameter)
        self.fixture(name, unit)

    def fixture(self, name: str, unit: _Unit) -> None:
        self.values[name] = [*self.values.get(name, ()), *self.unit(unit, fixture=name)]

    # --- definitions ----------------------------------------------------------------------

    def unit(self, unit: _Unit, fixture: str | None = None, test: bool = False) -> list[_Later]:
        """Runs a function of the test support; the functions it hands back."""
        key = (unit.key, self.on)
        if key in self.done:
            self.on, out = self.done[key]
            return out
        self.done[key] = self.on, []
        frame = _Frame(unit, fixture)
        before = self.on
        decorators = _decorators(unit.node)
        if test and unit.owner is not None:  # a patch on the class wraps the tests written in it
            written = _class_of(unit.node)
            decorators += _decorators(written.parent) if written is not None and written.parent is not None else []
        for decorator in decorators:
            for child in decorator.named_children:
                if child.type == "call":
                    self.walk(child, frame)
                else:
                    self.reference(child, frame, True)
        wrapped = self.on and not before
        self.body(_inner(unit.node), frame)
        if wrapped:
            self.on = before
        self.done[key] = self.on, frame.out
        return frame.out

    def body(self, function: Node, frame: _Frame) -> None:
        body = function.child_by_field_name("body")
        frame.yielded = None
        if body is not None:
            self.walk(body, frame)
        if frame.yielded is not None:
            self.on = frame.yielded

    def later(self, later: _Later) -> None:
        key = (later.frame.unit.file.path, later.node.start_byte, later.frame.unit.key, self.on)
        if key in self.done:
            self.on = self.done[key][0]
            return
        self.done[key] = self.on, []
        if later.node == later.frame.unit.node:
            self.unit(later.frame.unit)
        elif _inner(later.node).type == "function_definition":
            self.body(_inner(later.node), _Frame(later.frame.unit, None, later.frame))
        else:
            self.walk(later.node.child_by_field_name("body"), _Frame(later.frame.unit, None, later.frame))
        self.done[key] = self.on, []

    def use(self, functions: Iterable[_Later], frame: _Frame, called: bool) -> None:
        """Runs them when they are called, or may be: anything handed on with the patch in place."""
        for function in functions:
            if called or self.on:
                self.later(function)
            else:
                frame.out.append(function)

    def construct(self, file: _File, statement: Node) -> None:
        if self.reach._is_client_class(file, _name(statement)):
            return  # a request on it is seen where it is made
        owner = (file, _inner(statement))
        for where, cls in reversed(self.reach.lineage(*owner)):
            for name, method in _methods(cls):
                unit = _Unit(where, method, owner)
                self.members.setdefault(name, {})[(owner[0].path, owner[1].start_byte)] = _Later(method, _Frame(unit))
        for name in ("__init__", "__enter__"):
            found = self.members.get(name, {}).get((owner[0].path, owner[1].start_byte))
            if found is not None:
                self.later(found)

    # --- expressions ----------------------------------------------------------------------

    def walk(self, node: Node, frame: _Frame) -> None:
        if self.why is not None:
            return
        kind = node.type
        if kind in ("function_definition", "decorated_definition") and _inner(node).type == "function_definition":
            frame.held[_name(node)] = [_Later(node, frame)]
        elif kind == "lambda":
            self.use([_Later(node, frame)], frame, False)
        elif kind in ("class_definition", "decorated_definition"):
            for name, method in _methods(node):
                self.members.setdefault(name, {})[(frame.unit.file.path, node.start_byte)] = _Later(method, frame)
        elif kind == "with_statement":
            before = self.on
            body = node.child_by_field_name("body")
            for child in node.named_children:
                if child != body:
                    self.walk(child, frame)
            made = self.on
            self.walk(body, frame)
            if made and not before:
                self.on = before
        elif kind == "yield":
            self.children(node, frame)
            frame.yielded = self.on
        elif kind == "assignment":
            value, left = node.child_by_field_name("right"), node.child_by_field_name("left")
            if value is None:
                return
            handed = len(frame.out)
            self.walk(value, frame)
            if (frame.unit.file.path, node.start_byte) == self.at:
                self.on = self.hit = True
                return
            if self.on and self._ends(node, frame):
                self.on = False
                return
            new = frame.out[handed:]
            if left.type == "identifier" and new:
                del frame.out[handed:]
                frame.held[_text(left)] = new
            elif left.type == "attribute" and new:
                held = self.members.setdefault(_text(left.child_by_field_name("attribute")), {})
                held.update(((f.frame.unit.key, f.node.start_byte), f) for f in new)
        elif kind == "call":
            self.call(node, frame)
        elif kind in ("identifier", "attribute"):
            self.reference(node, frame, False)
        elif kind == "keyword_argument":
            self.walk(node.child_by_field_name("value"), frame)
        elif kind == "delete_statement" and self.on and self._ends(node, frame):
            self.on = False
        elif kind not in ("comment", "type", "import_statement", "import_from_statement"):
            self.children(node, frame)

    def _ends(self, node: Node, frame: _Frame) -> bool:
        return node.start_byte in self.ends and frame.unit.file.path == self.at[0] and _straight(node)

    def children(self, node: Node, frame: _Frame) -> None:
        for child in node.named_children:
            self.walk(child, frame)

    def call(self, node: Node, frame: _Frame) -> None:
        if (frame.unit.file.path, node.start_byte) == self.at:
            self.on = self.hit = True
            holder = node.parent
            if holder is not None and holder.type == "assignment":
                self.stopped = f"{_text(holder.child_by_field_name('left'))}.stop"
            return
        if self.on and self._ends(node, frame):
            self.on = False
            return
        function, arguments = node.child_by_field_name("function"), node.child_by_field_name("arguments")
        if patches._canonical(node, frame.unit.file.dotted) in patches._PATCHING:
            return  # another patch names a module, and runs nothing of it
        if arguments is not None:
            self.children(arguments, frame)
        if self.why is not None:
            return
        self.hand(node, function, frame)
        spelled = _text(function)
        if spelled in (self.stopped, "mock.patch.stopall", "patch.stopall") and _straight(node):
            self.on = False
            return
        if self.on:
            self.why = self.leaves(node, function, spelled, frame)
        if function.type in ("identifier", "attribute"):
            self.reference(function, frame, True)
        else:
            self.walk(function, frame)
            for later in list(self.members.get("__call__", {}).values()) if self.on else ():
                self.later(later)
        if spelled.endswith(".getfixturevalue"):
            for word in _strings(node):
                self.ask(word)
                frame.out += self.values.get(word, ())

    def reference(self, node: Node, frame: _Frame, called: bool) -> None:
        """What naming ``node`` runs: at once when it is called, or with the patch in place."""
        if self.why is not None:
            return
        file, name = frame.unit.file, _text(node)
        if node.type == "attribute":
            head, member = node.child_by_field_name("object"), _text(node.child_by_field_name("attribute"))
            if _text(head) in ("self", "cls", "super()") and frame.unit.owner is not None and self.method(node, member, frame, called):
                return
            found = list(self.reach._named(file, node))
            if not found:
                if head.type not in ("identifier",) or _text(head) not in ("self", "cls"):
                    self.reference(head, frame, False) if head.type in ("identifier", "attribute") else self.walk(head, frame)
                if (called or self.on) and member in self.members and self.kind(head, frame) != _OTHER:
                    for later in list(self.members[member].values()):
                        self.later(later)
                if self.on and self.why is None and member in _CLIENT_REQUESTS and not called and self.kind(head, frame) == _CLIENT:
                    self.why = REQUEST  # `get = client.get`, handed on
                return
        elif node.type == "identifier":
            above: _Frame | None = frame
            while above is not None:
                if name in above.held:
                    self.use(above.held[name], frame, called)
                    return
                above = above.above
            if name in self.values and name in self._asked_by(frame):
                self.use(self.values[name], frame, called)
                return
            found = list(self.reach._definitions(file, name))
            if found and name in patches._scope_names(_inner(frame.unit.node)):
                found = []
        else:
            self.walk(node, frame)
            return
        for where, statement in found:
            unit = self.reach._as_unit(where, statement)
            kind = _inner(statement).type
            if kind == "class_definition":
                self.construct(where, statement)
            elif kind == "function_definition":
                if called:
                    frame.out += self.unit(unit)
                else:
                    self.use([_Later(statement, _Frame(unit))], frame, called)
            elif unit.holds(self.at):
                self.on = self.hit = True  # `pinned = patch(...)`, used here
        if self.on and self.reads and self.why is None:
            targets = file.imported.get(name.split(".", 1)[0], ())
            member = name.rpartition(".")[2] if "." in name else None
            if node.type == "identifier" and node.parent.type == "attribute" and node.parent.child_by_field_name("object") == node:
                member = _text(node.parent.child_by_field_name("attribute"))
            for module, inside in targets:
                if module in self.folded and self.reach.reads(module, inside if inside is not None else member):
                    self.why = READS

    def _asked_by(self, frame: _Frame) -> list[str]:
        while frame.above is not None:
            frame = frame.above
        return _parameters(frame.unit.node)

    def method(self, node: Node, member: str, frame: _Frame, called: bool) -> bool:
        """Runs ``self.<member>``, when a class of the test support has it."""
        above = _text(node.child_by_field_name("object")) == "super()"
        for where, cls in self.reach.lineage(*frame.unit.owner):
            for statement in where.members(cls).get(member, ()):
                unit = _Unit(where, statement, frame.unit.owner)
                if _inner(statement).type == "function_definition":
                    if above and unit.key == frame.unit.key:
                        break
                    if called or _decorators(statement):
                        frame.out += self.unit(unit)
                    else:
                        self.use([_Later(statement, _Frame(unit))], frame, called)
                    return True
                if unit.holds(self.at):
                    self.on = self.hit = True
                    return True
        return False

    # --- requests and look-ups --------------------------------------------------------------

    def leaves(self, call: Node, function: Node, spelled: str, frame: _Frame) -> str | None:
        file = frame.unit.file
        head, _, rest = spelled.partition(".")
        origin = file.dotted.get(head, head) + (f".{rest}" if rest else "")
        last = origin.rpartition(".")[2]
        if last in _LOOKUPS:
            return LOOKUP if self.found_reads(call, last, frame) else None
        if re.search(r"(?:^|\.)urls(?:\.base)?\.resolve$", origin):
            return LOOKUP
        if function.type != "attribute":
            return None
        member = _text(function.child_by_field_name("attribute"))
        if member not in _CLIENT_REQUESTS:
            return None
        kind = self.kind(function.child_by_field_name("object"), frame)
        if kind == _CLIENT or kind == _NAMED and member in _REQUESTS and self.may_name_a_page(call, member, frame):
            return REQUEST
        return None

    def string(self, node: Node | None, frame: _Frame) -> str | None:
        if node is None or node.type not in ("string", "identifier", "attribute", "concatenated_string"):
            return None
        return python_patches._string(node) or self.reach.context.string(node, _text(frame.unit.file.root), frame.unit.file.path)

    def found_reads(self, call: Node, function: str, frame: _Frame) -> bool:
        """Whether what a look-up by a string finds may read the flag."""
        positional, keywords = python_patches._arguments(call)
        text = self.string(next(iter([*positional, *keywords.values()]), None), frame)
        if text is None:
            return True
        find = self.reach.context.modules.find
        if function == "import_string":
            module, _, member = text.rpartition(".")
            return any(m in self.folded and self.reach.reads(m, member) for m in find(module))
        modules = find(text) & self.folded
        if not modules:
            return False
        # The members the function asks the module for, when it says them all.
        members: set[str] = set()
        holder = call.parent.parent if call.parent is not None and call.parent.type == "argument_list" else None
        asks = holder is not None and _text(holder.child_by_field_name("function")) == "getattr"
        for node in [holder] if asks else mock_stubs._walk(frame.unit.node):
            if node.type != "call" or _text(node.child_by_field_name("function")) != "getattr":
                continue
            given = python_patches._arguments(node)[0]
            name = self.string(given[1], frame) if len(given) > 1 else None
            if name is None:
                return True
            members.add(name)
        around = call.parent
        if around is not None and around.type == "attribute":
            members.add(_text(around.child_by_field_name("attribute")))
        elif around is not None and around.type == "assignment":
            held = _text(around.child_by_field_name("left"))
            members |= set(re.findall(rf"(?<![\w.]){re.escape(held)}\.(\w+)", _text(frame.unit.node)))
        return not members or any(self.reach.reads(m, name) for m in modules for name in members)

    def may_name_a_page(self, call: Node, member: str, frame: _Frame) -> bool:
        """Whether ``call``, on something only its name says is a client, is handed what can be
        a path: not ``redis_client.get("key")``, nor ``client.get("https://…")``."""
        positional, keywords = python_patches._arguments(call)
        for value in [*positional, *keywords.values()][: 2 if member == "request" else 1]:
            text = self.string(value, frame)
            if text is None and value.type != "string" or text is not None and "/" in text and "://" not in text:
                return True
            if text is None and "/" in _text(value) and "://" not in _text(value):
                return True
        return False

    def hand(self, call: Node, function: Node, frame: _Frame) -> None:
        """Notes what ``call`` hands a function of the test support, by parameter."""
        if function.type == "attribute" and _text(function.child_by_field_name("object")) in ("self", "cls"):
            targets = [
                (f, s) for f, c in (self.reach.lineage(*frame.unit.owner) if frame.unit.owner is not None else ())
                for n, s in _methods(c) if n == _text(function.child_by_field_name("attribute"))
            ][:1]
        else:
            targets = list(self.reach._named(frame.unit.file, function)) if function.type in ("identifier", "attribute") else []
        for file, statement in targets:
            if _inner(statement).type == "class_definition":
                statement = next((s for f, c in self.reach.lineage(file, statement) for n, s in _methods(c) if n == "__init__"), None)
            if statement is None or _inner(statement).type != "function_definition":
                continue
            names = [
                re.match(r"\w*", _text(p))[0] for p in _inner(statement).child_by_field_name("parameters").named_children if p.type != "comment"
            ]
            names = names[1:] if names[:1] in (["self"], ["cls"]) else names
            positional, keywords = python_patches._arguments(call)
            for name, value in [*zip(names, positional), *keywords.items()]:
                kinds = self.handed.setdefault((file.path, _inner(statement).start_byte, name), set())
                kinds.add(self.kind(value, frame))

    def kind(self, node: Node | None, frame: _Frame, depth: int = 8) -> str | None:
        """What the expression ``node`` is, as far as a request on it goes."""
        if node is None or depth == 0:
            return None
        if node.type in ("await", "parenthesized_expression", "as_pattern"):
            return self.kind(node.named_children[0], frame, depth) if node.named_children else None
        if node.type == "conditional_expression" or node.type == "boolean_operator":
            return _any([self.kind(c, frame, depth - 1) for c in node.named_children])
        if node.type in _LITERAL:
            return _OTHER
        if node.type == "identifier":
            return self.kind_of_name(node, frame, depth)
        if node.type == "attribute":
            return self.kind_of_attribute(node, frame, depth)
        return self.kind_of_call(node, frame, depth) if node.type == "call" else None

    def by_name(self, name: str) -> str | None:
        return _NAMED if _CLIENT_NAME.search(name) else None

    def values_of(self, values: Iterable[Node], frame: _Frame, depth: int, name: str) -> str | None:
        kinds = [self.kind(v, frame, depth - 1) for v in values]
        return _any(kinds) or self.by_name(name)

    def kind_of_name(self, node: Node, frame: _Frame, depth: int) -> str | None:
        name, file = _text(node), frame.unit.file
        given = file.given.get(name, [])
        around = _function_around(node)
        while around is not None:
            here = [v for at, v in given if at == around.start_byte and v.id != node.id]
            if here:
                return self.values_of(here, frame, depth, name)
            parameters = around.child_by_field_name("parameters")
            for parameter in parameters.named_children if parameters is not None else ():
                if re.match(r"\w*", _text(parameter))[0] != name:
                    continue
                handed = self.handed.get((file.path, around.start_byte, name))
                if handed:
                    return _any(handed) or self.by_name(name)
                if name in self.table.named and name in _parameters(around):
                    return self.kind_of_fixture(name, depth)
                annotation = parameter.child_by_field_name("type")
                if annotation is not None and (client := self.reach._is_client_class(file, _text(annotation))) is not None:
                    return _CLIENT if client else _OTHER
                return self.by_name(name)
            around = _function_around(around)
        here = [v for at, v in given if at is None]
        if here:
            return self.values_of(here, frame, depth, name)
        for path, member in file.imported.get(name, ()):
            other = self.reach.file(path) if member is not None else None
            values = [v for at, v in other.given.get(member, ()) if at is None] if other is not None else []
            if values:
                return self.values_of(values, _Frame(_Unit(other, other.root)), depth, name)
        return self.by_name(name)

    def kind_of_fixture(self, name: str, depth: int) -> str | None:
        unit = self.table.named[name][0]
        return self.returned(unit, depth) or self.by_name(name)

    def returned(self, unit: _Unit, depth: int) -> str | None:
        frame = _Frame(unit)
        values = [
            n.named_children[0] for n in mock_stubs._walk(unit.node)
            if n.type in ("return_statement", "yield") and n.named_children and _function_around(n) == _inner(unit.node)
        ]
        return _any([self.kind(v, frame, depth - 1) for v in values]) if values else _OTHER

    def kind_of_attribute(self, node: Node, frame: _Frame, depth: int) -> str | None:
        name = re.sub(r"^cls\.", "self.", _text(node))
        if name.startswith("self.") and frame.unit.owner is not None:
            kinds = []
            for where in {f.path: f for f, _ in [(frame.unit.file, None), *self.reach.lineage(*frame.unit.owner)]}.values():
                kinds += [self.kind(v, _Frame(_Unit(where, v, frame.unit.owner)), depth - 1) for _, v in where.given.get(name, ())]
            for units in self.table.named.values():  # `request.cls.browser = …`
                other = units[0].file
                if other.path != frame.unit.file.path:
                    kinds += [self.kind(v, _Frame(units[0]), depth - 1) for _, v in other.given.get(name, ())]
            for where, cls in self.reach.lineage(*frame.unit.owner):
                attribute = name.partition(".")[2]
                kinds += [self.kind(_assigned(s), _Frame(_Unit(where, s)), depth - 1) for s in _statements(cls) if _bound(s) == attribute]
                kinds += [self.returned(_Unit(where, s, frame.unit.owner), depth - 1) for n, s in _methods(cls) if n == attribute]
            if kinds:
                return _any(kinds) or self.by_name(name)
        return self.by_name(name)

    def kind_of_call(self, node: Node, frame: _Frame, depth: int) -> str | None:
        file, function = frame.unit.file, node.child_by_field_name("function")
        name = _text(function)
        if name.endswith(".test_client"):
            return _CLIENT
        if name.startswith(("self.", "cls.")) and frame.unit.owner is not None:
            for where, cls in self.reach.lineage(*frame.unit.owner):
                for method, statement in _methods(cls):
                    if method == name.partition(".")[2]:
                        return self.returned(_Unit(where, statement, frame.unit.owner), depth - 1)
            return self.by_name(name)
        local = _function_around(node)
        while local is not None:  # a function written inside this one
            for inner in mock_stubs._walk(local):
                if inner.type == "function_definition" and inner.id != local.id and _name(inner) == name:
                    return self.returned(_Unit(file, inner, frame.unit.owner), depth - 1)
            local = _function_around(local)
        if (module := self.looked_up(function, frame)) is not None:
            member = _text(function.child_by_field_name("attribute"))
            files = self.reach.context.modules.find(module)
            if not files and member in _CLIENTS and _TESTING.search(module):
                return _CLIENT
            found = self.reach.file(next(iter(files))) if len(files) == 1 else None
            if found is not None and member in found.top:
                file, name = found, member
        origins = list(self.reach._origins(file, name))
        if re.search(r"\bhttpx\.AsyncClient$|\bhttpx\.Client$", " ".join(o for o in origins if isinstance(o, str))):
            return _CLIENT if {"app", "transport"} & set(python_patches._arguments(node)[1]) else _OTHER
        client = self.reach._is_client_class(file, name)
        if client is not None:
            return _CLIENT if client else _OTHER
        kinds = [
            self.returned(self.reach._as_unit(*o), depth - 1) for o in origins
            if not isinstance(o, str) and _inner(o[1]).type == "function_definition"
        ]
        if kinds:
            return _any(kinds)
        if function.type == "attribute":  # `Client.objects.first()`, `redis.from_url(...)`
            return self.by_name(name)
        return None

    def looked_up(self, function: Node, frame: _Frame) -> str | None:
        """``app.crm`` of ``import_module("app.crm").Client``."""
        made = function.child_by_field_name("object") if function.type == "attribute" else None
        if made is None or made.type != "call" or _text(made.child_by_field_name("function")).rpartition(".")[2] != "import_module":
            return None
        positional, keywords = python_patches._arguments(made)
        return self.string(positional[0], frame) if len(positional) == 1 and not keywords else None


def _any(kinds: Iterable[str | None]) -> str | None:
    kinds = list(kinds)
    return next((k for k in (_CLIENT, _NAMED) if k in kinds), _OTHER if kinds and all(k == _OTHER for k in kinds) else None)
