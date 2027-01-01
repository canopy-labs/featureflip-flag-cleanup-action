"""Keep a Python attribute the flag read is stored in, now a literal, and list its uses.

A read stored on an object stops at the assignment::

    self._is_enabled = flag_is_active("k", user)    # -> self._is_enabled = True

:mod:`flag_cleanup.python_attribute_fold` folds the attribute's reads where it proves
that nothing outside the class sees them. Everywhere else this module lets the one edit
stand: the read becomes the literal, every use of the attribute stays as written, the
removal is partial, and each use is listed.

That is right without knowing who reads the attribute. Wherever the store ran, the read
would have given the kept value, and whatever else sets or replaces the attribute (a
second assignment, ``setattr``, a property, a subclass, a patch) does so as before.

**Refused:** a test that may expect the removed value. The attribute is looked up by its
name alone, over every Python file of the checkout, and each use of the name in a test
must be one of:

* an assertion the kept value satisfies (``assert s.on is True``, ``assertTrue(s.on)``),
  in a file that names no expected failure (``xfail``, ``AssertionError``, ``raises``
  around it);
* the condition of an ``if`` right after such an assertion on the same object, with no
  call in between: the test already runs with the kept value there;
* a store to the attribute, a class declaring its own, or a patch or ``setattr`` naming it;
* a keyword or a dictionary entry of that name holding the kept value.

Any other use refuses and names the test, whether it asserts the removed value or this
cannot tell. So does test code that assigns to the accessor, and a Python file that spells the name and cannot be read or parsed.

**Listed as tests that may now fail:** each line of a test file that names the flag's key
(``feature_flags.new_checkout = DISABLED``), but where an assertion only compares it or the
accessor is handed it, then each line that reads a constant which certainly holds it: a
``NAME = "key"`` of a module or a class, imported from there. The other test files that name
the module the flag is read through, or import one that spells the key, are listed too: they
may rely on the flag. Nothing is traced further: a list of shapes that hold a key never ends,
so the pull request says to run the whole test suite instead.

Not seen: a name built at run time, a test that reaches the flag through a fixture, a helper
or another module's constant, and an expected value in a data file.

Placement: Action (R1: which test expects the removed value is test-double policy).
"""

from __future__ import annotations

import ast
import os
import re
import subprocess
import sys
from bisect import bisect_left
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from flag_cleanup import python_attribute_fold, python_view, source_index, trusted_accessors

#: ``bindings`` kinds: the stored attribute, one file's uses of it, one file's tests
#: that name the flag.
STORED_KIND = "stored attribute"
USE_KIND = "stored attribute use"
TEST_KIND = "test naming the flag"
#: One more file of tests, naming only a module the flag is read through or named in.
REACH_KIND = "test using the accessor's module"
#: A test file :func:`own_tests` names, left as written.
OWN_TESTS_KIND = "accessor's own tests"
KINDS = frozenset({STORED_KIND, USE_KIND, TEST_KIND, REACH_KIND, OWN_TESTS_KIND})

_TEMPLATES = frozenset({".html", ".htm", ".djhtml", ".jinja", ".jinja2", ".j2", ".mako", ".xhtml", ".txt", ".xml"})
#: Documents ``python -m doctest`` runs, beside ``.txt``.
_DOCUMENTS = frozenset({".rst", ".txt"})
_DOCTEST_LINE = re.compile(r"^[ \t]*(?:>>>|\.\.\.)[ \t].*$", re.M)
#: What a call that sets a flag is named, in code that is no test by its path.
_SETS = re.compile(r"(?i)set|override|patch|enable|disable|activate|toggle|put|force|stub|mock")
_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
_TEST_PATH = re.compile(
    r"(?:^|/)(?:tests?|testing)/|(?:^|/)(?:tests?|tests?_[^/]*|[^/]*_tests?|conftest)\.py$"
)
#: A file that says a test in it is expected to fail: what its assertions want is unknown.
_EXPECTED_FAILURE = re.compile(r"xfail|expectedFailure|AssertionError|PropertyMock")
_RAISES = re.compile(r"(?i)raises|suppress")
_SETTERS = frozenset({"setattr", "delattr", "patch", "object"})
#: What code outside a test file needs to say anything of an expected value.
_MAY_TEST = re.compile(r"(?i)assert|\bdef test|>>>")
_WORD = re.compile(r"[A-Za-z0-9_]*")
_IMPORTS_TEST_TOOL = re.compile(r"(?m)^\s*(?:import|from)\s+(?:pytest|unittest)\b")


@dataclass(frozen=True)
class Store:
    """One store the fold made a literal: where it is in the result, what it stores to."""

    line: int
    column: int
    names: tuple[str, ...]
    text: str
    value: bool


@dataclass(frozen=True)
class Settled:
    """What a pull request says of the stored attributes, and why each file that refuses does."""

    rows: tuple[tuple[str, str, str], ...]
    #: ``(path, lines spelling the key, lines reading a constant that holds it)`` per file of tests.
    settings: tuple[tuple[str, tuple[int, ...], tuple[int, ...]], ...]
    reaches: tuple[tuple[str, tuple[int, ...]], ...]
    reasons: dict[str, str]

    def listing(self, told: Mapping[str, tuple[frozenset[int], bool]]) -> tuple[tuple[str, str, str], ...]:
        """The rows, but for the tests listed by name already: ``told`` has the lines of each by
        file, and whether the file has other tests. Those may rely on the flag without naming it."""
        rows, reaches = list(self.rows), dict(self.reaches)
        for path, keyed, constants in self.settings:
            known, others = told.get(path, (frozenset(), False))
            left = [n for n in keyed if n not in known], [n for n in constants if n not in known]
            if any(left):
                rows.append((path, TEST_KIND, _lines(*left)))
            elif others:
                reaches.setdefault(path, ())
        for path, lines in sorted(reaches.items()):
            known, others = told.get(path, (frozenset(), True))
            if others:
                rows.append((path, REACH_KIND, _lines(n for n in lines if n not in known)))
        return tuple(rows)


@dataclass
class Uses:
    """What the checkout does with the stored attributes."""

    #: ``path -> [(line, name)]``
    places: dict[str, list[tuple[int, str]]] = field(default_factory=dict)
    #: ``path -> why`` for each file that refuses.
    reasons: dict[str, str] = field(default_factory=dict)
    #: ``path -> (lines spelling the flag's key, lines reading a constant that holds it)``.
    settings: dict[str, list[int]] = field(default_factory=dict)
    #: Those of them that store to the flag's setting: read these first.
    sets: set[str] = field(default_factory=set)
    #: ``path -> lines`` naming the module the flag is read through, in the other test files.
    reaches: dict[str, list[int]] = field(default_factory=dict)


def _stores(tree: ast.Module):
    """``(key, statement, value)`` of each assignment to attributes alone, ``key`` being
    the definitions around it and its targets as written."""
    stack: list[tuple[ast.AST, tuple[str, ...]]] = [(tree, ())]
    while stack:
        node, path = stack.pop()
        for child in ast.iter_child_nodes(node):
            inside = (*path, child.name) if isinstance(child, (*_FUNCTIONS, ast.ClassDef)) else path
            stack.append((child, inside))
            targets = child.targets if isinstance(child, ast.Assign) else [child.target] if isinstance(child, ast.AnnAssign) else []
            if targets and child.value is not None and all(isinstance(t, ast.Attribute) for t in targets):
                yield (path, tuple(ast.unparse(t) for t in targets)), child, targets


def _in_order(tree: ast.Module):
    return sorted(_stores(tree), key=lambda s: (s[1].lineno, s[1].col_offset))


def stored(before: str, after: str) -> tuple[Store, ...]:
    """The stores of ``after`` whose value the fold turned into a literal."""
    try:
        old, new = python_view.parse(before), python_view.parse(after)
    except (SyntaxError, ValueError, RecursionError):
        return ()
    was: dict[tuple, list[bool | None]] = {}
    for key, statement, _ in _in_order(old):
        was.setdefault(key, []).append(_literal(statement.value))
    now: dict[tuple, list] = {}
    for key, statement, targets in _in_order(new):
        now.setdefault(key, []).append((statement, targets))
    found = []
    for key, stores in now.items():
        before_it = was.get(key, [])
        # One that is no more computed is the run's; the others were literals already. With as
        # many stores as before each is the one it was, else the first of the value are the old ones.
        same = len(before_it) == len(stores)
        literals = [v for v in before_it if v is not None]
        for index, (statement, targets) in enumerate(stores):
            value = _literal(statement.value)
            if value is None or None not in before_it:
                continue
            if same:
                if before_it[index] is not None:
                    continue
            elif value in literals:
                literals.remove(value)
                continue
            last = targets[-1]
            found.append(Store(last.lineno, last.col_offset, tuple(t.attr for t in targets), ast.unparse(statement), value))
    found.sort(key=lambda s: (s.line, s.column))
    return tuple(found)


def positions(stores: tuple[Store, ...]) -> frozenset[tuple[int, int]]:
    """``(line, column)`` of each store, for the residue gates."""
    return frozenset((s.line, s.column) for s in stores)


def _literal(node: ast.AST | None) -> bool | None:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, bool) else None


def _spelling(name: str) -> re.Pattern[str]:
    # `__on` is `_Service__on` outside its class.
    left = "" if name.startswith("__") else r"(?<![A-Za-z0-9_])"
    return re.compile(left + re.escape(name) + r"(?![A-Za-z0-9_])")


def _spells(text: str, name: str) -> bool:
    return _spelling(name).search(text) is not None


def _string_names(text: str, name: str) -> bool:
    """Whether a string may name the attribute: a dotted path with it as a part
    (``"app.Service.on"``), or text spelling a member, a field or an entry of that name
    (``".on"``, ``"on=True"``, ``'{"on": true}'``). The bare word in a sentence does not."""
    if not _spells(text, name):
        return False
    word = (r"\w*" if name.startswith("__") else "") + re.escape(name)
    return (
        re.fullmatch(r"\s*(?:[\w.]*\.)?" + word + r"(?:\.[\w.]*)?\s*", text) is not None
        or re.search(r"(?:\.\s*" + word + r"\b)|(?:(?<!\w)" + word + r"['\"]?\s*[=:])", text) is not None
    )


def _template_names(name: str) -> re.Pattern[str]:
    return re.compile(r"(?:\.\s*|attr\(\s*['\"])" + re.escape(name) + r"(?![A-Za-z0-9_])")


def _is(spelled: str, name: str) -> bool:
    return spelled == name or (name.startswith("__") and re.fullmatch(r"_\w+?" + re.escape(name), spelled) is not None)


def _text_of(path: Path, contents: Mapping[str, str]) -> str | None:
    known = contents.get(os.path.realpath(path))
    if known is not None:
        return known
    try:
        return path.read_text(encoding="utf-8", errors="strict" if path.suffix in (".py", ".pyi") else "replace")
    except (OSError, UnicodeDecodeError):
        return None


def _is_test(path: str, root: str, patterns: tuple[str, ...]) -> bool:
    from flag_cleanup import python_accessor_patches

    relative = os.path.relpath(path, root).replace(os.sep, "/")
    return _TEST_PATH.search(relative) is not None or python_accessor_patches._matches(os.path.basename(path), patterns)


def _test_patterns(root: str) -> tuple[str, ...]:
    """The file patterns the checkout's test configuration collects."""
    from flag_cleanup import python_accessor_patches

    return python_accessor_patches._collection(os.path.join(root, "conftest.py"))[0]


def uses(
    repo_dir: str,
    values: Mapping[str, bool],
    contents: Mapping[str, str],
    stores: Mapping[str, frozenset[tuple[int, int]]],
    keys: frozenset[str] = frozenset(),
    modules: frozenset[str] = frozenset(),
    accessors: frozenset[str] = frozenset(),
) -> Uses:
    """Every use of the attributes ``values`` names (with the value each now holds) in the
    checkout, the test code that names one of ``keys``, and the other test files that name one
    of ``modules`` or import a module that spells a key. A key handed to one of
    ``accessors`` is no setting. ``contents`` are the results of the files the run changed, and ``stores``
    where the run's own stores are in them, both by resolved path.

    Each file is searched as text first. Only one that names an attribute or the key, and can
    hold a test, is parsed, once, and only the parts of its tree around those names are read."""
    result = Uses()
    root = source_index.checkout_root(repo_dir)
    patterns = _test_patterns(root)
    spelled, spelling, tests = _KeySpelling(keys), _KeyModules(root, keys), []
    imported = _module_pattern(modules)
    for path in _files(Path(root)):
        python = path.suffix in (".py", ".pyi")
        text = _text_of(path, contents)
        if text is None:
            named = _named_in_bytes(path, values)
            if named is not None and python:
                result.reasons[str(path)] = (
                    f"the flag read is stored in the attribute `{named}`, and this file cannot be read, so a test of "
                    "the removed value in it would not be seen"
                )
            continue
        names = {n for n in values if n in text and _spells(text, n)}
        if not python:
            if path.suffix in _DOCUMENTS and (reason := _doctest_naming(text, sorted(names), values)) is not None:
                result.reasons[str(path)] = reason
            rows = [(line, n) for n in sorted(names) for line in _lines_of(_template_names(n), text)]
            if rows and path.suffix in _TEMPLATES:
                result.places[str(path)] = sorted(rows)
            continue
        test = _is_test(str(path), root, patterns) or (
            ("pytest" in text or "unittest" in text) and _IMPORTS_TEST_TOOL.search(text) is not None
        )
        own = stores.get(os.path.realpath(path), frozenset()) if names else frozenset()
        if names and not test and _MAY_TEST.search(text) is None:
            # No assertion and no test: its uses are listed, as text shows them.
            mine = {line for line, _ in own}
            rows = [(line, n) for n in sorted(names) for line in _lines_of(_spelling(n), text) if line not in mine]
            if rows:
                result.places[str(path)] = sorted(rows)
            names = set()
        keyed = spelled.lines(text)
        if keyed:
            spelling.add(path, text)
        if test:
            tests.append((path, text, names, keyed, own))
        elif names or (keyed and _SETS.search(text) is not None):
            # Code outside the tests that sets the flag may be a helper of theirs.
            _judged(result, path, text, names, values, own, keyed, spelled, accessors, test=False)
    # Which modules spell the key is known only now.
    for path, text, names, keyed, own in tests:
        reached, constants = spelling.imported(path, text)
        if names or keyed or constants:
            _judged(result, path, text, names, values, own, keyed, spelled, accessors, test=True, constants=constants)
        if str(path) not in result.reasons and (reason := _replaced_accessor(text, accessors)) is not None:
            result.reasons[str(path)] = reason
        if str(path) not in result.settings:
            # The key's own lines last: there it is only compared, or handed to the accessor.
            mine = {line for line, _ in own}
            rows = (
                (_lines_of(imported, text) if imported is not None else [])
                or sorted(reached)
                or [line for line in keyed if line not in mine]
            )
            if rows:
                result.reaches[str(path)] = rows
    return result


def _replaced_accessor(text: str, accessors: frozenset[str]) -> str | None:
    """Why test code that assigns to the accessor (``service.is_enabled = lambda *a: False``)
    refuses: the literal is no longer read through it, so the test gets the kept value."""
    if not any(a in text for a in accessors):
        return None
    either = "|".join(re.escape(a) for a in sorted(accessors))
    # Named without a call: most test files only call it.
    if re.search(rf"\b(?:{either})\b(?!\s*\()", text) is None:
        return None
    try:
        tree = python_view.parse(text)
    except (SyntaxError, ValueError, RecursionError):
        return None
    named = [n for n in ast.walk(tree) if isinstance(n, (ast.Attribute, ast.Name))]
    for node in sorted(named, key=lambda n: (n.lineno, n.col_offset)):
        name = node.attr if isinstance(node, ast.Attribute) else node.id
        if name not in accessors or not isinstance(node.ctx, ast.Store):
            continue
        # The outermost function comes first.
        test = next(
            (f"`{f.name}`" for f in ast.walk(tree) if isinstance(f, _FUNCTIONS) and f.lineno <= node.lineno <= (f.end_lineno or 0)),
            "the test code",
        )
        return (
            f"the flag read is stored in an attribute, which now holds the kept value, and {test} (line {node.lineno}, "
            f"`{text.split(chr(10))[node.lineno - 1].strip()[:80]}`) replaces the accessor `{name}`, which the "
            "attribute no longer comes from: change or delete it first"
        )
    return None


def _judged(result, path, text, names, values, own, keyed, spelled, accessors, *, test, constants=frozenset()) -> None:
    """One file that names an attribute, the key or one of ``constants``, parsed, into ``result``."""
    try:
        tree = python_view.parse(text)
    except (SyntaxError, ValueError, RecursionError):
        if names:
            result.reasons[str(path)] = (
                f"the flag read is stored in the attribute `{sorted(names)[0]}`, and this file names it and "
                "cannot be parsed, so a test of the removed value in it would not be seen"
            )
        elif test and keyed:
            result.settings[str(path)] = (keyed, [])
        return
    either = "|".join(re.escape(c) for c in sorted(constants)) or r"(?!)"
    lines = {*keyed, *_lines_of(re.compile(rf"(?<![\w.])(?:{either})(?!\w)"), text)}
    lines.update(line for n in names for line in _lines_of(_spelling(n), text))
    judge = _File(tree, text, names, values, test, own, sorted(lines))
    if judge.places:
        result.places[str(path)] = sorted(set(judge.places))
    if judge.reason is not None:
        result.reasons[str(path)] = judge.reason
    named = judge.naming(spelled, constants, accessors, settings_only=not test)
    if any(named):
        result.settings[str(path)] = named
        if judge.sets_the_flag:
            result.sets.add(str(path))


def _lines_of(pattern: re.Pattern[str], text: str) -> list[int]:
    """The line each match of ``pattern`` ends on, counted as the parser counts lines."""
    found: list[int] = []
    line, seen = 1, 0
    for match in pattern.finditer(text):
        line += text.count("\n", seen, match.end())
        seen = match.end()
        if not found or found[-1] != line:
            found.append(line)
    return found


def _doctest_naming(text: str, names: list[str], values: Mapping[str, bool]) -> str | None:
    """Why a document whose examples name an attribute refuses: what they print may be the
    removed value."""
    for match in _DOCTEST_LINE.finditer(text) if ">>>" in text else ():
        for name in names:
            if _spells(match.group(0), name):
                line = text.count("\n", 0, match.start()) + 1
                return (
                    f"the flag read is stored in the attribute `{name}`, which is now always {values[name]}, and the doctest "
                    f"on line {line} (`{match.group(0).strip()[:80]}`) names it: change or delete it first"
                )
    return None


_FROM_IMPORT = re.compile(r"^[ \t]*from[ \t]+(\.*)([\w.]*)[ \t]+import[ \t]*(\([^)]*\)|[^\n]*)", re.M)
_IMPORT = re.compile(r"^[ \t]*import[ \t]+([^\n]+)", re.M)


class _KeyModules:
    """The modules of the checkout that spell the key, and what of them a file imports. By
    their text alone: a name that passes on through another module is not traced."""

    def __init__(self, root: str, keys: frozenset[str]) -> None:
        self._root = Path(root)
        #: Each dotted name a module may be imported by, with its constants holding the key.
        self._modules: dict[str, set[str]] = {}
        either = "|".join(re.escape(k) for k in sorted(keys)) or r"(?!)"
        self._keys, self._assigned = keys, re.compile(rf"=\s*[\"'](?:{either})[\"']")

    def add(self, path: Path, text: str) -> None:
        parts = Path(os.path.relpath(path, self._root)).with_suffix("").parts
        if parts[-1] == "__init__":
            parts = parts[:-1]
        constants = self._constants(text) if self._assigned.search(text) is not None else set()
        for start in range(len(parts)):
            # `import json` is not a package's own `json.py`.
            if start and start == len(parts) - 1 and (path.parent / "__init__.py").exists() and path.name != "__init__.py":
                continue
            self._modules.setdefault(".".join(parts[start:]), set()).update(constants)

    def _constants(self, text: str) -> set[str]:
        """``NAME`` of a module's ``NAME = "<key>"``, and ``Class.NAME`` of a class's."""
        try:
            tree = python_view.parse(text)
        except (SyntaxError, ValueError, RecursionError):
            return set()
        found = set()
        bodies = [("", tree.body), *((f"{n.name}.", n.body) for n in tree.body if isinstance(n, ast.ClassDef))]
        for prefix, body in bodies:
            for node in body:
                targets = node.targets if isinstance(node, ast.Assign) else [node.target] if isinstance(node, ast.AnnAssign) else []
                if len(targets) == 1 and isinstance(targets[0], ast.Name) and isinstance(node.value, ast.Constant):
                    if node.value.value in self._keys:
                        found.add(prefix + targets[0].id)
        return found

    def imported(self, path: Path, text: str) -> tuple[set[int], frozenset[str]]:
        """The lines of ``text`` that import a module spelling the key, and how the file spells
        the constants of such a module (``CHECKOUT``, ``keys.CHECKOUT``, ``Keys.PAY``)."""
        lines: set[int] = set()
        constants: set[str] = set()
        if not self._modules:
            return lines, frozenset()

        def take(match: re.Match[str], module: str, bound: str) -> None:
            held = self._modules.get(module)
            if held is not None:
                lines.add(text.count("\n", 0, match.end()) + 1)
                constants.update(f"{bound}.{c}" for c in held if bound)

        for match in _FROM_IMPORT.finditer(text):
            dots, module, names = match.groups()
            if dots:
                here = Path(os.path.relpath(path, self._root)).parts[: -len(dots)]
                module = ".".join((*here, *filter(None, [module])))
            take(match, module, "")
            for name, bound in _imported_names(names):
                take(match, f"{module}.{name}" if module else name, bound)
                for constant in self._modules.get(module, ()):
                    first, _, rest = constant.partition(".")
                    if name in (first, "*"):
                        constants.add(".".join(filter(None, (first if name == "*" else bound, rest))))
        for match in _IMPORT.finditer(text):
            for name, bound in _imported_names(match.group(1)):
                take(match, name, bound)
        return lines, frozenset(constants)


def _imported_names(names: str) -> list[tuple[str, str]]:
    """``(name, what it is bound to)`` for each name of an import."""
    found = []
    for item in re.sub(r"#[^\n]*", "", names).strip().strip("()").split(","):
        words = item.split()
        if words:
            found.append((words[0], words[2] if len(words) == 3 and words[1] == "as" else words[0]))
    return found


class _KeySpelling:
    """What spells one of the flag's keys: as it is, with ``-``, ``.`` and ``_`` for one
    another, in any case, and in capitals inside a longer constant
    (``FEATURE_NEW_CHECKOUT``)."""

    def __init__(self, keys: frozenset[str]) -> None:
        split = [re.split(r"[-_.]", k) for k in sorted(keys) if k]
        self._first = tuple({parts[0].lower() for parts in split})
        self._pattern = re.compile("|".join("[-_.]".join(map(re.escape, parts)) for parts in split) or r"(?!)", re.I)

    def _matches(self, text: str):
        if not any(first in text.lower() for first in self._first):
            return
        for match in self._pattern.finditer(text):
            start = match.start()
            while start and _WORD.fullmatch(text, start - 1, start):
                start -= 1
            before, after = text[start:match.start()], _WORD.match(text, match.end()).group(0)
            if not before and not after:
                yield match
            elif (before + match.group(0) + after).isupper():
                yield match

    def spells(self, text: str) -> bool:
        return next(self._matches(text), None) is not None

    def lines(self, text: str) -> list[int]:
        return sorted({text.count("\n", 0, m.start()) + 1 for m in self._matches(text)})


def _module_pattern(modules: frozenset[str]) -> re.Pattern[str] | None:
    """A mention of one of ``modules``: its dotted name, or an import of it from its package."""
    spelled = []
    for module in sorted(modules):
        package, _, last = module.rpartition(".")
        spelled.append(rf"\b{re.escape(module)}\b")
        if package:
            spelled.append(
                rf"^[ \t]*from[ \t]+(?:\w+\.)*{re.escape(package)}[ \t]+import[ \t]*(?:\([^)]*|[^\n]*)\b{re.escape(last)}\b"
            )
    return re.compile("|".join(spelled), re.M) if spelled else None


def accessor_modules(path: str, source: str, accessors: frozenset[str]) -> frozenset[str]:
    """The modules the file at ``path`` takes one of ``accessors`` from, by its imports. A
    relative one is spelled from the directory it is in."""
    try:
        tree = python_view.parse(source)
    except (SyntaxError, ValueError, RecursionError):
        return frozenset()
    bound: dict[str, str] = {}
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            bound.update({(a.asname or a.name): a.name for a in node.names})
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if node.level:
                here = Path(path).resolve().parents[node.level - 1].name
                module = f"{here}.{module}" if module else here
            for alias in node.names:
                if alias.name in accessors or alias.asname in accessors:
                    found.add(module)
                bound[alias.asname or alias.name] = f"{module}.{alias.name}"
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr in accessors:
            module = bound.get(ast.unparse(node.value))
            if module is not None:
                found.add(module)
    return frozenset(m for m in found if m)


def _files(root: Path):
    """The Python files and templates of the checkout that git does not ignore."""
    seen: set[str] = set()
    try:
        names = {*source_index._ls_files(str(root), "--cached"), *source_index._ls_files(str(root), "--others", "--exclude-standard")}
        entries = [root / n for n in sorted(names)]
    except (OSError, subprocess.CalledProcessError):
        entries = [root]
    walked: set[str] = set()
    for entry in entries:
        for path in python_attribute_fold._walk(entry, walked) if entry.is_dir() else (entry,):
            if path.suffix in (".py", ".pyi") or path.suffix in _TEMPLATES | _DOCUMENTS:
                real = os.path.realpath(path)
                if real not in seen:
                    seen.add(real)
                    yield path


def _named_in_bytes(path: Path, values: Mapping[str, bool]) -> str | None:
    """The attribute an unreadable file spells; any of them for one that cannot be opened."""
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return None
    except OSError:
        return sorted(values)[0]
    return next((n for n in sorted(values) if n.encode() in data), None)


class _File:
    """The uses of the attributes in one Python file, and why one of them refuses."""

    def __init__(self, tree, text, names, values, test, own, lines):
        self.names, self.values, self._own = sorted(names), values, own
        self.parents: dict[ast.AST, ast.AST] = {}
        #: The nodes around ``lines``, in the order they are written.
        self.nodes = self._around(tree, lines)
        self.expected_failure = _EXPECTED_FAILURE.search(text) is not None
        self.places: list[tuple[int, str]] = []
        self.reason: str | None = None
        self.sets_the_flag = False
        lines = text.split("\n")
        for node in self.nodes if names else ():
            named = self._named(node)
            if named is None or (isinstance(node, ast.Attribute) and (node.lineno, node.col_offset) in own):
                continue
            line = getattr(node, "end_lineno", None) or getattr(self.parents.get(node), "lineno", 1)
            asserted = self._in_assertion(node)
            if isinstance(node, ast.Constant) and self._is_prose(node):
                if ">>>" not in node.value:
                    continue
                verdict: str | None = "holds a doctest that names"
            elif test or asserted or self._defined_as_test(node):
                verdict = self._judge(node, named)
            else:
                verdict = None
            self.places.append((line, named))
            if verdict is not None and self.reason is None:
                shown = lines[line - 1].strip()[:80] if line <= len(lines) else ""
                self.reason = (
                    f"the flag read is stored in the attribute `{named}`, which is now always {values[named]}, and "
                    f"{self._where(node)} (line {line}, `{shown}`) {verdict} it: change or delete it first"
                )

    def _around(self, tree: ast.Module, lines: list[int]) -> list[ast.AST]:
        found: list[ast.AST] = []
        stack: list[ast.AST] = [tree]
        while stack:
            node = stack.pop()
            found.append(node)
            for name in node._fields:
                value = getattr(node, name, None)
                for child in value if type(value) is list else (value,):  # identity: a class
                    if not isinstance(child, ast.AST) or isinstance(child, ast.expr_context):
                        continue
                    self.parents[child] = node
                    start = getattr(child, "lineno", None)
                    if start is not None:
                        for decorator in getattr(child, "decorator_list", ()):
                            start = min(start, decorator.lineno)
                        at = bisect_left(lines, start)
                        if at == len(lines) or lines[at] > child.end_lineno:
                            continue
                    stack.append(child)
        return sorted(found, key=lambda n: (getattr(n, "lineno", 0), getattr(n, "col_offset", 0)))

    # -- which nodes name an attribute

    def _named(self, node: ast.AST) -> str | None:
        spelled: tuple[str, ...] = ()
        if isinstance(node, ast.Attribute):
            spelled = (node.attr,)
        elif isinstance(node, ast.keyword) and node.arg is not None:
            spelled = (node.arg,)
        elif isinstance(node, ast.MatchClass):
            spelled = tuple(node.kwd_attrs)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            return next((n for n in self.names if _string_names(node.value, n)), None)
        elif isinstance(node, _FUNCTIONS) and isinstance(self.parents.get(node), ast.ClassDef):
            spelled = (node.name,)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store) and self._in_class_body(node):
            spelled = (node.id,)
        else:
            return None
        return next((n for n in self.names for s in spelled if _is(s, n)), None)

    def _in_class_body(self, node: ast.AST) -> bool:
        holder = next((p for p in self._above(node) if isinstance(p, (*_FUNCTIONS, ast.ClassDef, ast.Lambda))), None)
        return isinstance(holder, ast.ClassDef)

    def _is_prose(self, node: ast.Constant) -> bool:
        return isinstance(self.parents.get(node), ast.Expr)

    def _above(self, node: ast.AST):
        parent = self.parents.get(node)
        while parent is not None:
            yield parent
            parent = self.parents.get(parent)

    def _defined_as_test(self, node: ast.AST) -> bool:
        return any(isinstance(p, _FUNCTIONS) and p.name.startswith("test") for p in self._above(node))

    def _where(self, node: ast.AST) -> str:
        function = next((p for p in reversed([*self._above(node)]) if isinstance(p, _FUNCTIONS)), None)
        return "the test code" if function is None else f"`{function.name}`"

    # -- what a test does with it

    def _in_assertion(self, node: ast.AST) -> bool:
        return any(
            isinstance(p, ast.Assert) or (isinstance(p, ast.Call) and _callee(p).lower().startswith("assert"))
            for p in self._above(node)
        )

    def _in_own_store(self, node: ast.AST | None) -> bool:
        """Whether ``node`` is part of a statement the run rewrote: an attribute is often named
        after its flag, and ``self.new_checkout = True`` is then no setting of it."""
        if not self._own:
            return False
        while node is not None and not isinstance(node, ast.stmt):
            node = self.parents.get(node)
        targets = node.targets if isinstance(node, ast.Assign) else [node.target] if isinstance(node, ast.AnnAssign) else []
        return bool(targets) and (targets[-1].lineno, targets[-1].col_offset) in self._own

    def naming(
        self, spelled: _KeySpelling, constants: frozenset[str], accessors: frozenset[str], settings_only: bool = False
    ) -> tuple[list[int], list[int]]:
        """The lines that spell the key, and those that read one of ``constants``, but where an assertion only compares
        it or an accessor is handed it. ``settings_only`` keeps those that set the flag."""
        literal: set[int] = set()
        through: set[int] = set()
        for node in self.nodes:
            text = _names_of(node)
            if text is None or (isinstance(node, ast.Constant) and self._is_prose(node)):
                continue
            if spelled.spells(text):
                found = literal
            elif constants and isinstance(getattr(node, "ctx", None), ast.Load) and ast.unparse(node) in constants:
                found = through
            else:
                continue
            parent = self.parents.get(node)
            holder = self.parents.get(parent) if isinstance(parent, ast.keyword) else parent
            if self._in_own_store(node):
                continue
            stores = isinstance(getattr(node, "ctx", None), ast.Store) and isinstance(node, ast.Attribute)
            if isinstance(parent, ast.Compare) and self._in_assertion(parent):
                continue
            if isinstance(holder, ast.Call) and node is not holder.func and _callee(holder) in accessors:  # identity: Python ast nodes
                continue
            if settings_only and not (
                stores
                or (isinstance(parent, ast.Subscript) and isinstance(parent.ctx, ast.Store))
                or any(isinstance(p, ast.Call) and _SETS.search(_callee(p)) for p in self._above(node))
            ):
                continue
            self.sets_the_flag |= stores
            found.add(getattr(node, "end_lineno", None) or getattr(parent, "lineno", 1))
        return sorted(literal), sorted(through - literal)

    def _judge(self, node: ast.AST, name: str) -> str | None:
        """``None`` when this use expects nothing but the kept value, else how it refuses."""
        value = self.values[name]
        if isinstance(node, ast.keyword):
            call = self.parents.get(node)
            if isinstance(call, ast.Call) and _callee(call) == "multiple":
                return None
            if isinstance(call, ast.Call) and _callee(call)[:1].isupper() and not self._in_assertion(call) and not self.expected_failure:
                return None  # an object built with the value: set, as an assignment does
            return None if _literal(node.value) is value and not self.expected_failure else "may expect the removed value of"  # identity: booleans
        if isinstance(node, ast.Constant):
            return self._judge_string(node, value)
        if isinstance(node, ast.Attribute):
            if not isinstance(node.ctx, ast.Load):
                return None if not isinstance(self.parents.get(node), ast.AugAssign) else "may expect the removed value of"
            return self._judge_read(node, value)
        if isinstance(node, (ast.Name, *_FUNCTIONS)):
            return None  # a class declaring its own: it sets the value
        return "may expect the removed value of"

    def _judge_string(self, node: ast.Constant, value: bool) -> str | None:
        parent = self.parents.get(node)
        if isinstance(parent, ast.Call) and node in parent.args and not self.expected_failure:
            callee = _callee(parent)
            if callee in _SETTERS and parent.args.index(node) <= 1 and not any(k.arg == "new_callable" for k in parent.keywords):
                return None
            if callee == "hasattr" and parent.args.index(node) == 1:
                return None  # stored whichever value it has
            if callee == "getattr" and parent.args.index(node) == 1:
                return self._judge_read(parent, value)
        if isinstance(parent, ast.Dict) and node in parent.keys and not self.expected_failure:
            if _literal(parent.values[parent.keys.index(node)]) is value:  # identity: booleans
                return None
        return "may expect the removed value of"

    def _judge_read(self, read: ast.expr, value: bool) -> str | None:
        parent = self.parents.get(read)
        if isinstance(parent, ast.Call) and _callee(parent) == "isinstance" and parent.args[0] is read:  # identity: ast nodes
            if len(parent.args) == 2 and isinstance(parent.args[1], ast.Name) and parent.args[1].id == "bool":
                return None  # either value is one
        answer = self._asserted(read, value)
        if answer is False:
            return "expects the removed value of"
        if answer is True and not self.expected_failure and not self._guarded(read):
            return None
        if answer is None and not self.expected_failure and self._follows_the_kept_value(read, value):
            return None
        return "may expect the removed value of"

    def is_whole_assertion(self, call: ast.Call) -> bool:
        """Whether an ``assert`` statement checks ``call`` and nothing else."""
        return (
            isinstance(self._statement(call), ast.Assert)
            and not any(isinstance(p, ast.BoolOp) for p in self._above(call))
            and self._asserted(call, True) is not None
        )

    def _statement(self, node: ast.AST) -> ast.AST:
        while not isinstance(node, ast.stmt):
            node = self.parents[node]
        return node

    def _guarded(self, node: ast.AST) -> bool:
        """Whether something around ``node`` may want the assertion to fail."""
        for parent in self._above(node):
            if isinstance(parent, (ast.With, ast.AsyncWith)) and any(_RAISES.search(ast.unparse(i.context_expr)) for i in parent.items):
                return True
            if isinstance(parent, (ast.Try, ast.TryStar)) and parent.handlers:
                return True
        return False

    def _asserted(self, read: ast.expr, value: bool) -> bool | None:
        """What an assertion of nothing but ``read`` makes of the kept value: ``True`` when it
        passes, ``False`` when it fails, ``None`` when there is no such assertion."""
        node: ast.AST = read
        truth: bool | None = value
        parent = self.parents.get(node)
        while True:
            if isinstance(parent, ast.UnaryOp) and isinstance(parent.op, ast.Not):
                truth = not truth
            elif isinstance(parent, ast.Compare) and len(parent.ops) == 1:
                other = parent.comparators[0] if parent.left is node else parent.left  # identity: Python ast nodes
                literal = _literal(other)
                if literal is None:
                    return None
                if isinstance(parent.ops[0], (ast.Is, ast.Eq)):
                    truth = truth is literal  # identity: booleans
                elif isinstance(parent.ops[0], (ast.IsNot, ast.NotEq)):
                    truth = truth is not literal  # identity: booleans
                else:
                    return None
            elif isinstance(parent, ast.BoolOp) and isinstance(parent.op, ast.And):
                # Every operand of an asserted `and` must hold.
                if not self._only_and(parent):
                    return None
            else:
                break
            node, parent = parent, self.parents.get(parent)
        if isinstance(parent, ast.Assert):
            return truth if parent.test is node else None  # identity: Python ast nodes
        if isinstance(parent, ast.Call) and node in parent.args and isinstance(self.parents.get(parent), ast.Expr):
            name, at = _callee(parent), parent.args.index(node)
            if name in ("assertTrue", "assertFalse") and at == 0:
                return truth is (name == "assertTrue")  # identity: booleans
            if name in ("assertIs", "assertEqual", "assertIsNot", "assertNotEqual") and at <= 1 and len(parent.args) >= 2:
                literal = _literal(parent.args[1 - at])
                if literal is not None:
                    return (truth is literal) is (name in ("assertIs", "assertEqual"))  # identity: booleans
        return None

    def _only_and(self, node: ast.AST) -> bool:
        parent = self.parents.get(node)
        while isinstance(parent, ast.BoolOp) and isinstance(parent.op, ast.And):
            parent = self.parents.get(parent)
        return isinstance(parent, ast.Assert)

    def _follows_the_kept_value(self, read: ast.expr, value: bool) -> bool:
        """Whether ``read`` is in the condition of an ``if``, itself free of calls, and an
        assertion of the kept value on the same object stands before it in the same statement
        list, with nothing but call-free assertions in between."""
        statement = self._statement(read)
        if not isinstance(statement, ast.If) or _runs_code(statement.test) or not _inside(read, statement.test):
            return False
        holder = self.parents.get(statement)
        for block in ("body", "orelse", "finalbody"):
            statements = getattr(holder, block, None)
            if isinstance(statements, list) and statement in statements:
                break
        else:
            return False
        wanted = ast.dump(read)
        for earlier in reversed(statements[: statements.index(statement)]):
            if isinstance(earlier, ast.Assert):
                same = [n for n in ast.walk(earlier.test) if isinstance(n, ast.expr) and ast.dump(n) == wanted]
                if any(self._asserted(n, value) is True and not self._guarded(n) for n in same):
                    return True
            if not isinstance(earlier, ast.Assert) or _runs_code(earlier):
                return False
        return False


def _names_of(node: ast.AST) -> str | None:
    """The name or text ``node`` itself spells."""
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, (ast.keyword, ast.arg)):
        return node.arg
    if isinstance(node, ast.Constant):
        return node.value if isinstance(node.value, str) else None
    if isinstance(node, _FUNCTIONS):
        return node.name
    if isinstance(node, ast.alias):
        return f"{node.name} {node.asname or ''}"
    return None


def _inside(node: ast.AST, tree: ast.AST) -> bool:
    return any(n is node for n in ast.walk(tree))  # identity: Python ast nodes


def _runs_code(node: ast.AST) -> bool:
    return any(isinstance(n, (ast.Call, ast.Await, ast.Yield, ast.YieldFrom, ast.NamedExpr)) for n in ast.walk(node))


def _callee(call: ast.Call) -> str:
    function = call.func
    return function.attr if isinstance(function, ast.Attribute) else function.id if isinstance(function, ast.Name) else ""


def settle(
    repo_dir: str, stored_in: Mapping[str, tuple[Store, ...]], changed, keys: frozenset[str], accessors: frozenset[str]
) -> Settled:
    """What to say of the stores ``stored_in`` lists by file. ``changed`` are the run's
    rewrites, ``accessors`` the names the flag is read through."""
    values = {name: store.value for stores in stored_in.values() for store in stores for name in store.names}
    contents = {os.path.realpath(s.path): s.content for s in changed}
    modules = frozenset(
        m for s in changed if s.path in stored_in for m in accessor_modules(s.path, s.original_content, accessors)
    )
    found = uses(
        repo_dir, values, contents, {os.path.realpath(p): positions(s) for p, s in stored_in.items()}, keys, modules,
        accessors,
    )
    base = os.path.realpath(repo_dir)

    reasons = found.reasons
    for path, stores in stored_in.items():
        for store in stores:
            if any(values[name] is not store.value for name in store.names):  # identity: booleans
                reasons.setdefault(path, (
                    f"the flag read and its negation are stored in attributes of one name (`{store.text}`, line "
                    f"{store.line}), so what a use of it expects cannot be told"
                ))

    def shown(path: str) -> str:
        return os.path.relpath(os.path.realpath(path), base)

    rows = [
        (shown(path), STORED_KIND, f"{store.line}\n{store.text}") for path, stores in sorted(stored_in.items()) for store in stores
    ]
    for path, places in found.places.items():
        for name in sorted({n for _, n in places}):
            rows.append((shown(path), USE_KIND, f"{name}\n{_lines(line for line, n in places if n == name)}"))
    # The files that spell the key before those that only read a constant, setters first.
    settings = tuple(
        (shown(path), *(tuple(lines) for lines in found.settings[path]))
        for path in sorted(found.settings, key=lambda p: (not found.settings[p][0], p not in found.sets, p))
    )
    reaches = tuple((shown(path), tuple(lines)) for path, lines in sorted(found.reaches.items()))
    return Settled(tuple(rows), settings, reaches, reasons)


def _lines(numbers, then=()) -> str:
    """The first ten of ``numbers``, ``then`` after them, and how many more: a long test file
    names a flag thousands of times."""
    lines = [*sorted(set(numbers)), *sorted(set(then) - set(numbers))]
    return ", ".join(map(str, lines[:10])) + (f" and {len(lines) - 10} more" if len(lines) > 10 else "")


# -- a trusted accessor's own tests


def key_lines(text: str, key: str) -> str:
    """The lines of ``text`` that name ``key``, as a row spells them."""
    return _lines(_KeySpelling(frozenset({key})).lines(text) or [1])


#: Third-party packages whose calls a test of the accessor may make: none runs the project's code.
_TEST_PACKAGES = frozenset({"pytest", "mock", "pytest_mock", "responses", "freezegun"})
#: Of the standard library, what can run code this does not see.
_RUNS_ANYTHING = frozenset({"importlib", "runpy", "subprocess", "multiprocessing", "os", "code", "pkgutil", "sys", "builtins", "threading"})
#: Every fixture pytest itself brings.
_BUILT_IN_FIXTURES = frozenset(
    {"cache", "capfd", "capfdbinary", "caplog", "capsys", "capsysbinary", "capteesys", "doctest_namespace", "monkeypatch", "pytestconfig",
     "record_property", "record_testsuite_property", "record_xml_attribute", "recwarn", "request", "subtests", "testdir", "pytester",
     "tmp_path", "tmp_path_factory", "tmpdir", "tmpdir_factory"}
)
_FIXTURES = frozenset({"monkeypatch", "caplog", "capsys", "capfd", "mocker", "tmp_path", "recwarn"})
_BUILTINS = frozenset(
    {"len", "str", "int", "float", "bool", "isinstance", "list", "dict", "set", "tuple", "sorted", "repr", "range", "any", "all", "min", "max", "sum"}
)
_PLAIN_METHODS = frozenset(
    {"get", "keys", "items", "values", "split", "strip", "replace", "format", "join", "lower", "upper", "startswith", "endswith", "append"}
)
_REPLACERS = frozenset({"setattr", "delattr", "setitem", "delitem", "patch", "object", "dict", "multiple"})


def own_tests(path: str, repo_dir: str, key: str, trusted: frozenset[str]) -> frozenset[str] | None:
    """The other files the rule below relies on, where the test file at ``path`` tests a trusted
    accessor and not the flag; else None. Folding a read in it tests nothing, or asserts
    ``True is False``. The rule holds only while the run changes none of the returned files: one
    it does change reads the flag, and a test of it may expect the removed value.

    An allow list, over this file alone. Every statement, test, fixture and helper in it may only

    * set the flag: store to an attribute or an entry, or hand ``setattr``, ``patch`` or
      ``patch.object`` a target; a dotted target is in the accessor's own module, and never
      the accessor;
    * assert a direct call of the accessor, whole or compared with a boolean, which at least
      one test does;
    * call the standard library, a test tool, a plain method, and what it defines itself;
    * call a function of the accessor's own module;
    * build an argument for the accessor, ``user = UserFactory()``, and use it for nothing
      else, but for its ``pk`` or ``id`` in an assertion.

    It uses nothing else of the checkout, imported or through a fixture. Any other shape is no
    test of the accessor alone, and the refusal it caused stands."""
    from flag_cleanup.wrapper_python import parse

    checkout = source_index.checkout_root(repo_dir)
    if not trusted or not _is_test(path, checkout, _test_patterns(checkout)):
        return None
    try:
        text = Path(path).read_text(encoding="utf-8")
        tree = python_view.parse(text)
    except (OSError, UnicodeDecodeError, SyntaxError, ValueError, RecursionError):
        return None
    root = parse(text)
    if root.has_error:
        return None
    keys = frozenset({key})
    spelled = _KeySpelling(keys)
    if not spelled.spells(text):
        return None
    calls = {
        (n.start_point[0] + 1, n.start_point[1], n.end_point[0] + 1, n.end_point[1])
        for n in _syntax_nodes(root)
        if n.type == "call" and trusted_accessors.python_qualified(n, root, path) in trusted
    }
    rule = _OwnTests(tree, text, spelled, calls, trusted, _own_packages(checkout), os.path.realpath(repo_dir))
    return frozenset(rule.relied) if rule.hold() else None


def _span(node: ast.expr) -> tuple[int, int, int | None, int | None]:
    # The end too: `f(x).g()` starts where `f(x)` does.
    return node.lineno, node.col_offset, node.end_lineno, node.end_col_offset


def _own_packages(root: str) -> frozenset[str]:
    """Each name a module or a package of the checkout may be imported by."""
    found: set[str] = set()
    for path in _files(Path(root)):
        if path.suffix == ".py":
            found.add(path.stem)
            found.update(Path(os.path.relpath(path, root)).parts[:-1])
    return frozenset(found)


class _OwnTests:
    """:func:`own_tests` of one parsed file."""

    def __init__(self, tree, text, spelled, calls, trusted, packages, directory):
        self.tree, self.spelled, self.calls, self.packages = tree, spelled, calls, packages
        self.modules = {t.rpartition(".")[0] for t in trusted}
        self.trusted, self.directory = trusted, directory
        #: The files that define what is called of the checkout.
        self.relied: set[str] = set()
        self._defined: dict[str, tuple[str, type] | None] = {}
        self.file = _File(tree, text, set(), {}, True, frozenset(), list(range(1, text.count("\n") + 2)))
        self.imports: dict[str, str] = {}
        self.known = True
        #: What is imported under each name, in full: ``import a.b`` binds only ``a``.
        self.whole: list[tuple[str, str]] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                self.whole += [(a.asname or a.name.split(".")[0], a.name) for a in node.names]
                self.imports.update({(a.asname or a.name.split(".")[0]): a.name if a.asname else a.name.split(".")[0] for a in node.names})
            elif isinstance(node, ast.ImportFrom):
                base = "." * node.level + (node.module or "")
                self.known &= all(a.name != "*" for a in node.names)
                self.whole += [(a.asname or a.name, f"{base}.{a.name}") for a in node.names]
                self.imports.update({(a.asname or a.name): f"{base}.{a.name}" for a in node.names})
        #: Each function of a module or a class by name, with its class.
        self.units: list[tuple[ast.AST, ast.ClassDef | None]] = []
        self.loose: list[ast.stmt] = []
        self._collect(tree.body, None)

    def _collect(self, body, klass) -> None:
        for statement in body:
            if isinstance(statement, _FUNCTIONS):
                self.units.append((statement, klass))
            elif isinstance(statement, ast.ClassDef) and klass is None:
                self._collect(statement.body, statement)
                self.loose += [ast.Expr(d) for d in (*statement.decorator_list, *statement.bases)]
            elif not isinstance(statement, (ast.Import, ast.ImportFrom)):
                self.loose.append(statement)

    def hold(self) -> bool:
        if not self.known:
            return False
        # A fixture that acts by being imported is used nowhere.
        used = {n.id for n in ast.walk(self.tree) if isinstance(n, ast.Name)}
        if any(
            self._of_the_checkout(name) and name not in used
            and not any(f"{dotted}.".startswith(f"{m}.") or f"{m}.".startswith(f"{dotted}.") for m in self.modules)
            for name, dotted in self.whole
        ):
            return False
        defined = {u.name for u, _ in self.units} | _BUILT_IN_FIXTURES
        for node in ast.walk(self.tree):
            if isinstance(node, ast.Call) and _callee(node) == "usefixtures":
                if not all(isinstance(a, ast.Constant) and a.value in defined for a in node.args) or node.keywords:
                    return False
        # All of the file, so a test that relies on what another one or a fixture sets is seen.
        return all(self._allowed(u, klass) for u, klass in (*self.units, *((s, None) for s in self.loose))) and any(
            isinstance(n, ast.Call) and _span(n) in self.calls and self._handed_the_key(n)
            for u, _ in self.units for n in ast.walk(u)
        )

    def _names_the_flag(self, tree: ast.AST) -> bool:
        return any(
            (text := _names_of(n)) is not None and self.spelled.spells(text)
            and not (isinstance(n, ast.Constant) and self.file._is_prose(n))
            for n in ast.walk(tree)
        )

    def _handed_the_key(self, call: ast.Call) -> bool:
        return any(
            (text := _names_of(a)) is not None and self.spelled.spells(text)
            for a in (*call.args, *(k.value for k in call.keywords))
        )

    def _of_the_checkout(self, name: str) -> bool:
        dotted = self.imports.get(name)
        if dotted is None:
            return False
        top = dotted.split(".")[0]
        return not top or (top not in sys.stdlib_module_names and top in self.packages)

    def _allowed(self, unit, klass) -> bool:
        if klass is not None and any(self._of_the_checkout(_root_name(b) or "") for b in klass.bases):
            return False
        # A helper is handed what this file hands it; a test and a fixture, what pytest does.
        decorators = getattr(unit, "decorator_list", ())
        helper = not getattr(unit, "name", "").startswith("test") and not any("fixture" in ast.unparse(d) for d in decorators)
        arguments = [] if helper else [a.arg for a in ast.walk(unit.args) if isinstance(a, ast.arg)]
        local = {u.name for u, _ in self.units}
        rows = {
            name.strip() for d in decorators if isinstance(d, ast.Call) and ast.unparse(d.func).endswith("mark.parametrize")
            for value in ast.walk(d.args[0]) if d.args and isinstance(value, ast.Constant) and isinstance(value.value, str)
            for name in value.value.split(",")
        }
        #: What a fixture defined elsewhere hands in.
        foreign = {a for a in arguments if a not in _FIXTURES | local | rows | {"self", "cls"}}
        permitted = {
            id(n): n for n in ast.walk(unit)
            if isinstance(n, ast.Call) and (self._of_the_accessors_module(n) or self._builds_an_argument(n, unit))
        }
        callees = {id(n) for call in permitted.values() for n in ast.walk(call.func)}
        for node in ast.walk(unit):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                return False
            if id(node) in callees or id(node) in permitted:
                continue
            if isinstance(node, ast.Name) and (node.id in foreign or self._of_the_checkout(node.id)):
                if not self._sets_or_reads_the_accessor(node):
                    return False
            if isinstance(node, ast.Call) and not self._call_allowed(node, foreign, local, klass):
                return False
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and not self._target_allowed(node):
                return False
        return True

    def _dotted(self, function: ast.expr) -> str | None:
        """The imported name a callee ``a.b.c`` spells, in full."""
        rest: list[str] = []
        while isinstance(function, ast.Attribute):
            rest.insert(0, function.attr)
            function = function.value
        if not isinstance(function, ast.Name) or not self._of_the_checkout(function.id):
            return None
        return ".".join([self.imports[function.id], *rest])

    def _definition(self, dotted: str) -> tuple[str, type] | None:
        """The one file of the directory that defines ``dotted`` at its top level, and as what."""
        if dotted not in self._defined:
            module, _, name = dotted.rpartition(".")
            parts = tuple(module.split("."))
            files = [
                p for p in _files(Path(self.directory)) if p.suffix == ".py"
                and (p.parts[:-1] if p.name == "__init__.py" else (*p.parts[:-1], p.stem))[-len(parts):] == parts
            ]
            found = None
            if len(files) == 1:
                try:
                    body = python_view.parse(files[0].read_text(encoding="utf-8")).body
                except (OSError, UnicodeDecodeError, SyntaxError, ValueError, RecursionError):
                    body = []
                kinds = [type(n) for n in body if isinstance(n, (*_FUNCTIONS, ast.ClassDef)) and n.name == name]
                found = (str(files[0]), kinds[0]) if len(kinds) == 1 else None
            self._defined[dotted] = found
        return self._defined[dotted]

    def _of_the_accessors_module(self, call: ast.Call) -> bool:
        dotted = self._dotted(call.func)
        if dotted is None or dotted in self.trusted or dotted.rpartition(".")[0] not in self.modules:
            return False
        defined = self._definition(dotted)
        if defined is None or defined[1] is ast.ClassDef:  # identity: a class
            return False
        self.relied.add(defined[0])
        return True

    def _builds_an_argument(self, call: ast.Call, unit: ast.AST) -> bool:
        """Whether ``call`` is ``x = Name(...)`` and every other use of ``x`` is an argument of
        the accessor, or its ``pk`` or ``id`` in an assertion."""
        assign = self.file.parents.get(call)
        if not isinstance(assign, ast.Assign) or len(assign.targets) != 1 or not isinstance(assign.targets[0], ast.Name):
            return False
        dotted, target = self._dotted(call.func), assign.targets[0]
        if dotted is None or any(self._names_the_flag(a) for a in (*call.args, *call.keywords)):
            return False
        for node in ast.walk(unit):
            if isinstance(node, (ast.Global, ast.Nonlocal)) and target.id in node.names:
                return False
            if isinstance(node, ast.Name) and node.id == target.id and node is not target and not self._only_an_argument(node):  # identity: Python ast nodes
                return False
        defined = self._definition(dotted)
        if defined is None:
            return False
        self.relied.add(defined[0])
        return True

    def _only_an_argument(self, name: ast.Name) -> bool:
        parents = self.file.parents
        parent = parents.get(name)
        holder = parents.get(parent) if isinstance(parent, ast.keyword) else parent
        if isinstance(holder, ast.Call):
            return holder.func is not name and _span(holder) in self.calls  # identity: Python ast nodes
        if not isinstance(parent, ast.Attribute) or parent.attr not in ("pk", "id") or not isinstance(parent.ctx, ast.Load):
            return False
        node, above = parent, parents.get(parent)
        if isinstance(above, ast.Call) and isinstance(above.func, ast.Name) and above.func.id == "str" and above.args == [node]:
            above = parents.get(above)
        return isinstance(above, (ast.Compare, ast.Assert)) and self.file._in_assertion(parent)

    def _target_allowed(self, node: ast.Constant) -> bool:
        """Whether a string is no dotted name of the checkout, or one in the accessor's module."""
        if re.fullmatch(r"\w+(?:\.\w+)+", node.value) is None or node.value.split(".")[0] not in self.packages:
            return True
        return any(node.value.startswith(m + ".") for m in self.modules) and not any(
            node.value == t or node.value.startswith(t + ".") for t in self.trusted
        )

    def _call_allowed(self, call: ast.Call, foreign: set[str], local: set[str], klass) -> bool:
        if _span(call) in self.calls:
            return not self._handed_the_key(call) or self.file.is_whole_assertion(call)
        name, method = _root_name(call.func), isinstance(call.func, ast.Attribute)
        if name is None:
            return method and call.func.attr in _PLAIN_METHODS | _REPLACERS
        if name in self.imports:
            top = self.imports[name].split(".")[0]
            return not self._of_the_checkout(name) and (
                top in _TEST_PACKAGES or (top in sys.stdlib_module_names and top not in _RUNS_ANYTHING)
            )
        if name in foreign:
            return method and call.func.attr.startswith("assert_")
        if name in _FIXTURES or (name in local and not method):
            return True
        if name in ("self", "cls"):
            return method and (call.func.attr in local or call.func.attr.startswith("assert") or call.func.attr == "subTest")
        return call.func.attr in _PLAIN_METHODS if method else name in _BUILTINS

    def _sets_or_reads_the_accessor(self, name: ast.Name) -> bool:
        """Whether a name of the checkout, or of a fixture from elsewhere, stands where the
        flag is set or the accessor is called."""
        node, parent = name, self.file.parents.get(name)
        while parent is not None:
            if isinstance(parent, ast.Call):
                if _span(parent) in self.calls:
                    return True
                return node is not parent.func and _callee(parent) in _REPLACERS  # identity: ast nodes
            if isinstance(parent, (ast.Assign, ast.AnnAssign, ast.AugAssign, ast.Delete)):
                targets = getattr(parent, "targets", None) or [parent.target]
                return all(isinstance(t, (ast.Attribute, ast.Subscript)) for t in targets)
            if isinstance(parent, ast.Expr) and isinstance(node, ast.Call):
                return False
            if isinstance(parent, ast.stmt):
                return False
            node, parent = parent, self.file.parents.get(parent)
        return False


def _root_name(node: ast.AST) -> str | None:
    """The name an expression starts from: ``a`` of ``a.b[0].c()``."""
    while isinstance(node, (ast.Attribute, ast.Subscript, ast.Call)):
        node = node.func if isinstance(node, ast.Call) else node.value
    return node.id if isinstance(node, ast.Name) else None


def _syntax_nodes(root):
    stack = [root]
    while stack:
        node = stack.pop()
        yield node
        stack.extend(node.children)
