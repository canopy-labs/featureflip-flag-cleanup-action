"""Whether a Python call of an accessor may be handed the flag's key in any form.

The key proof judges the calls it can see handed the key: a literal, a constant, or a name
bound to one (:meth:`flag_cleanup.wrapper_python.KeyProfile.key_calls`). The key also
travels inside other values: an entry of a dictionary, the arguments of ``partial(m.has,
KEY)``, a splatted list. This module answers for those with one rule instead of a list of
shapes. An EXPRESSION may hold the key when anything in it does, and a NAME may hold it
when anything any binding of it hands it does:

* **The expression** is walked whole. A string spelling the key, a name or attribute that
  may hold it, and a name spelled in ``getattr(x, "NAME")`` count; ``locals()``,
  ``globals()``, ``vars()``, ``eval`` and ``__dict__`` may be any of the file's names.
  Only four parts are left out, because their value cannot be the key: a comparison and a
  ``not`` (booleans), the answer of the accessor itself, a subscript's index
  (``names[KEY]`` is an entry of ``names``) and the condition of a conditional.
* **The name** is asked through Python's own scoping where
  :class:`flag_cleanup.python_locals.Locals` can judge it, and through every binding of
  the name in the file otherwise. Beside plain bindings, ``:=``, a ``match`` capture, a
  ``parametrize`` list, an item store or a call adding to a collection (``append``) and a
  function's returned values bind. What a module holds is followed into the files that
  import it from there, and what an attribute holds to the calls handed an attribute of
  that name (what a test file holds, only to test files). On the way through other
  bindings a call's value holds its arguments only when it keeps them (a builtin, a
  class, a copy), and another file's instance attribute is not followed on.
* **The call** is one of the accessor, under its own name or another it is bound to
  (``h = m.has``, ``import has as h``), or one handed the accessor itself
  (``partial(m.has, KEY)``, ``map(m.has, KEYS)``, ``getattr(m, "has")(KEY)``).

What this gives up, as :mod:`flag_cleanup.python_locals` does: a parameter holds its
default, never what a caller hands it, so ``check(KEY)`` calling ``def check(k): return
m.has(k)`` is not followed. That read stays in the code with the constant it spells.
"""

from __future__ import annotations

import ast
import builtins
import functools
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import PurePath

from flag_cleanup import python_locals, source_index

#: The nodes :meth:`_File._collect` reads something from; the rest are only walked through.
_BINDS = frozenset(
    {
        *(ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.Return, ast.Yield, ast.YieldFrom, ast.ClassDef),
        *(ast.NamedExpr, ast.Match, ast.Assign, ast.AnnAssign, ast.AugAssign, ast.For, ast.AsyncFor, ast.comprehension),
        *(ast.withitem, ast.ImportFrom, ast.Import, ast.Call),
    }
)
#: Calls whose value may be any name of the file, or anything a string spells.
_NAMESPACES = frozenset({"locals", "globals", "vars", "eval", "exec"})
#: Calls that read an attribute a string names.
_BY_NAME = frozenset({"getattr", "attrgetter", "methodcaller"})
#: Methods that put an argument into the collection they are called on.
_ADDS = frozenset({"append", "appendleft", "add", "insert", "extend", "extendleft", "update", "setdefault", "put", "put_nowait"})
#: Functions beside the builtins and the classes whose value holds what they are handed.
_KEEPERS = frozenset({"copy", "deepcopy", "replace", "cast", "chain", "from_iterable", "partial", "namedtuple", "cycle", "repeat", "param"})


@dataclass(frozen=True)
class HandOff:
    """A call that may hand the key on: where it is, and how it reads."""

    line: int
    snippet: str
    #: ``((line, column), (line, column))`` spans (0-based lines, byte columns) of the
    #: accessor as each reference to it is written; empty when none is written as code.
    accessors: tuple[tuple[tuple[int, int], tuple[int, int]], ...]
    #: The call itself, as Python parses it.
    call: ast.Call | None = field(default=None, compare=False)


@dataclass
class _Parts:
    """What an expression is built from: names (of the file), attributes, strings."""

    names: set[str] = field(default_factory=set)
    #: (attribute, the last name of what it is read from; "" when that is no name)
    attributes: set[tuple[str, str]] = field(default_factory=set)
    strings: list[str] = field(default_factory=list)
    #: attributes a string names, of an object this does not know
    spelled: set[str] = field(default_factory=set)
    any_name: bool = False


class _File:
    """One module: what its names are bound to, and its calls."""

    def __init__(self, text: str, scopes: python_locals.Locals, accessors: frozenset[str]) -> None:
        self.text = text
        self._lines = text.split("\n")
        self._scopes = scopes
        self._accessors = accessors
        #: name -> the values it is bound to at module or class level, or anywhere when
        #: scoping cannot judge it, and what a function of the name returns.
        self.shared: dict[str, list[ast.expr]] = {k: list(v) for k, v in scopes.shared_bindings().items()}
        #: name -> values bound in ways the scoping does not model, by name in this file.
        self.extra: dict[str, list[ast.expr]] = {}
        #: attribute -> the values stored to it, or bound to it in a class body.
        self.stored: dict[str, list[ast.expr]] = {}
        #: (class, name) -> the values its body binds the name to
        self.members: dict[tuple[str, str], list[ast.expr]] = {}
        #: local name -> (the last name of the module it is imported from, the name there)
        self.imports: dict[str, tuple[str, str]] = {}
        #: local name -> the last name of the module, or the class, it is
        self.modules: dict[str, str] = {}
        #: the last name of each module star-imported
        self.stars: set[str] = set()
        self.calls: list[ast.Call] = []
        self._parts: dict[tuple[int, bool], _Parts] = {}
        self._collect(scopes.tree)

    def _collect(self, tree: ast.AST) -> None:
        # (node, the function whose `return` it would be)
        work: list[tuple[ast.AST, str | None]] = [(tree, None)]
        while work:
            node, function = work.pop()
            if type(node) not in _BINDS:
                work.extend([(child, function) for child in python_locals.children(node)])
                continue
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                function = node.name
            elif isinstance(node, ast.Lambda):
                function = None
            elif isinstance(node, (ast.Return, ast.Yield, ast.YieldFrom)):
                if function is not None and node.value is not None:
                    self.shared.setdefault(function, []).append(node.value)
                    self.stored.setdefault(function, []).append(node.value)
            elif isinstance(node, ast.ClassDef):
                function = None
                self.modules[node.name] = node.name
                for statement in node.body:
                    if isinstance(statement, (ast.Assign, ast.AnnAssign)) and statement.value is not None:
                        for target in statement.targets if isinstance(statement, ast.Assign) else [statement.target]:
                            for name in (n.id for n in ast.walk(target) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)):
                                self.stored.setdefault(name, []).append(statement.value)
                                self.members.setdefault((node.name, name), []).append(statement.value)
            elif isinstance(node, ast.NamedExpr):
                self._extra(node.target.id, node.value)
            elif isinstance(node, ast.Match):
                for part in (p for case in node.cases for p in ast.walk(case.pattern)):
                    name = part.rest if isinstance(part, ast.MatchMapping) else getattr(part, "name", None)
                    if name:
                        self._extra(name, node.subject)
            elif isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
                if node.value is not None:
                    for target in node.targets if isinstance(node, ast.Assign) else [node.target]:
                        self._store(target, node.value)
            elif isinstance(node, (ast.For, ast.AsyncFor, ast.comprehension)):
                self._store(node.target, node.iter)
            elif isinstance(node, ast.withitem):
                if node.optional_vars is not None:
                    self._store(node.optional_vars, node.context_expr)
            elif isinstance(node, ast.ImportFrom):
                module = (node.module or "").rsplit(".", 1)[-1]
                for alias in node.names:
                    if alias.name == "*":
                        self.stars.add(module)
                    else:
                        self.imports[alias.asname or alias.name] = (module, alias.name)
                        self.modules[alias.asname or alias.name] = alias.name
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    self.modules[alias.asname or alias.name.split(".")[0]] = (
                        alias.name.rsplit(".", 1)[-1] if alias.asname else alias.name.split(".")[0]
                    )
            elif isinstance(node, ast.Call):
                self.calls.append(node)
                self._call(node)
            work.extend([(child, function) for child in python_locals.children(node)])

    def _extra(self, name: str, value: ast.expr) -> None:
        self.extra.setdefault(name, []).append(value)

    def _store(self, target: ast.expr, value: ast.expr) -> None:
        """``x.a = value`` and ``x[i] = value``, however nested in the target."""
        for part in ast.walk(target):
            if isinstance(part, ast.Attribute) and isinstance(part.ctx, ast.Store):
                self.stored.setdefault(part.attr, []).append(value)
            elif isinstance(part, ast.Subscript) and isinstance(part.ctx, ast.Store):
                self._into(part.value, value)

    def _into(self, holder: ast.expr, value: ast.expr) -> None:
        """``value`` put into the collection ``holder`` names."""
        while isinstance(holder, ast.Subscript):
            holder = holder.value
        if isinstance(holder, ast.Name):
            if holder.id in self.shared:
                self.shared[holder.id].append(value)
            else:
                self._extra(holder.id, value)
        elif isinstance(holder, ast.Attribute):
            self.stored.setdefault(holder.attr, []).append(value)

    def _call(self, call: ast.Call) -> None:
        name = _called(call)
        values = [*call.args, *(k.value for k in call.keywords)]
        if name == "parametrize" and values:
            for part in ast.walk(values[0]):
                if isinstance(part, ast.Constant) and isinstance(part.value, str):
                    for parameter in re.findall(r"\w+", part.value):
                        for value in values[1:]:
                            self._extra(parameter, value)
        elif name == "setattr" and len(values) == 3:
            if isinstance(values[1], ast.Constant) and isinstance(values[1].value, str):
                self.stored.setdefault(values[1].value, []).append(values[2])
        elif name in _ADDS and isinstance(call.func, ast.Attribute):
            for value in values:
                self._into(call.func.value, value)

    # What an expression is built from.

    def parts(self, expression: ast.expr, whole: bool = True) -> _Parts:
        """``whole``: a call's value may be any of its arguments, as far as is known here;
        otherwise only a call that keeps them (:func:`_keeps`)."""
        found = self._parts.get((id(expression), whole))
        if found is None:
            found = self._parts[(id(expression), whole)] = _Parts()
            self._walk(expression, found, whole)
        return found

    def _walk(self, expression: ast.expr, into: _Parts, whole: bool) -> None:
        # A worklist: a chain of locals is as deep as its function is long.
        work: list[ast.AST] = [expression]
        seen: set[int] = set()
        while work:
            node = work.pop()
            if id(node) in seen:
                continue
            seen.add(id(node))
            if isinstance(node, ast.Name):
                if not isinstance(node.ctx, ast.Load):
                    continue  # a target inside the expression, bound by what it is a target of
                values = self._scopes.values_of(node)
                if values is None:
                    into.names.add(node.id)
                else:
                    work.extend(values)
                work.extend(self.extra.get(node.id, ()))
            elif isinstance(node, ast.Attribute):
                base = node.value
                into.attributes.add(
                    (node.attr, self.modules.get(base.id, "") if isinstance(base, ast.Name) else base.attr if isinstance(base, ast.Attribute) else "")
                )
                into.any_name = into.any_name or node.attr == "__dict__"
                work.append(node.value)
            elif isinstance(node, ast.Constant):
                if isinstance(node.value, str):
                    into.strings.append(node.value)
            elif isinstance(node, ast.Compare) or (isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not)):
                continue
            elif isinstance(node, ast.Subscript):
                work.append(node.value)
            elif isinstance(node, ast.IfExp):
                work.extend((node.body, node.orelse))
            elif isinstance(node, ast.Call):
                name = _called(node)
                if name in self._accessors:
                    continue
                into.any_name = into.any_name or (isinstance(node.func, ast.Name) and name in _NAMESPACES)
                if name in _BY_NAME:
                    for argument in node.args:
                        if isinstance(argument, ast.Constant) and isinstance(argument.value, str):
                            into.spelled.update(argument.value.split("."))
                work.append(node.func)
                if whole or _keeps(node):
                    work.extend(node.args)
                    work.extend(k.value for k in node.keywords)
            else:
                work.extend(ast.iter_child_nodes(node))

    # The accessor, written other than as what a call calls.

    def references(self, expression: ast.AST, names: frozenset[str] | set[str]) -> list[ast.expr]:
        """The accessor (one of ``names``) in ``expression`` as a value: never where a call
        calls it, nor inside a lambda, whose parameters its own calls are handed."""
        found: list[ast.expr] = []
        work: list[ast.AST] = [expression]
        while work:
            node = work.pop()
            if isinstance(node, ast.Lambda):
                continue
            if isinstance(node, ast.Call):
                if _called(node) in names:
                    work.extend(node.args)
                    work.extend(k.value for k in node.keywords)
                    continue
                if _called(node) in _BY_NAME and any(
                    isinstance(a, ast.Constant) and isinstance(a.value, str) and a.value.split(".")[-1] in names for a in node.args
                ):
                    found.append(node)
            elif (isinstance(node, ast.Name) and node.id in names) or (isinstance(node, ast.Attribute) and node.attr in names):
                found.append(node)  # type: ignore[arg-type]
                continue
            work.extend(python_locals.children(node))
        return found

    def aliases(self, accessor: str) -> set[str]:
        """The names this file binds to the accessor, or to a value built from it."""
        names = {accessor} | {local for local, (_module, name) in self.imports.items() if name == accessor}
        if accessor not in self.text:
            return names
        bindings = [*self._scopes.every_binding(), *((n, v) for table in (self.extra, self.stored) for n, vs in table.items() for v in vs)]
        while True:
            more = {name for name, value in bindings if name not in names and self.references(value, names)}
            if not more:
                return names
            names |= more

    def snippet(self, node: ast.expr) -> str:
        return " ".join((ast.get_source_segment(self.text, node) or self._lines[node.lineno - 1]).split())[:80]


def _called(call: ast.Call) -> str:
    function = call.func
    return function.id if isinstance(function, ast.Name) else function.attr if isinstance(function, ast.Attribute) else ""


def _keeps(call: ast.Call) -> bool:
    """Whether a call's value holds what it is handed: a builtin (``dict(k=KEY)``), a class
    (``Names(KEY)``) or a copy. Asked of what other files read; a function of the
    repository's holds what its own ``return`` does."""
    name = _called(call)
    return hasattr(builtins, name) or name[:1].isupper() or name in _KEEPERS


def _file(path: str, text: str, accessors: frozenset[str], keep: bool = True) -> _File | None:
    """The file, indexed. ``keep`` it for the run when it will be asked for again: hundreds
    of kept syntax trees cost the garbage collector more than reading the files does."""
    memo = source_index.run_memo("python_key_reach.file")
    cached = memo.get((path, accessors)) if memo is not None else None
    if cached is not None and cached[0] == text:
        return cached[1]
    scopes = python_locals.locals_of(path, text, keep)
    found = _File(text, scopes, accessors) if scopes is not None else None
    if memo is not None and keep:
        memo[(path, accessors)] = (text, found)
    return found


def span(node: ast.expr) -> tuple[int, int, int, int]:
    return node.lineno - 1, node.col_offset, node.end_lineno - 1, node.end_col_offset


def forget(accessors: frozenset[str]) -> None:
    """Drop the files kept for ``accessors``, which nothing will ask for again."""
    memo = source_index.run_memo("python_key_reach.file")
    for key in [k for k in memo or () if k[1] == accessors]:
        del memo[key]


class Reach:
    """Where one flag's key may be, over the Python files of a checkout."""

    def __init__(
        self,
        sources: list[tuple[str, str]],
        key: str,
        accessors: frozenset[str],
        is_test: Callable[[str], bool] = lambda path: False,
        spellings: frozenset[str] = frozenset(),
    ) -> None:
        """``spellings``: the key's other ones, where ``key-aliases`` gives it any."""
        self._spellings = spellings | {key}
        self._sources = [(p, t) for p, t in sources if p.endswith(".py")]
        self._key = key
        self._accessors = accessors
        self._is_test = functools.cache(is_test)
        self._patterns: dict[tuple[frozenset[str], frozenset[str]], re.Pattern[str]] = {}
        self._spells = re.compile(rf"(?<![\w-]){re.escape(key)}(?![\w-])")
        #: name -> {the module or class (by last name) that holds the key under it: whether
        #: only test files do}. Files outside the tests load no test file.
        self._owners: dict[str, dict[str, bool]] = {}
        #: attribute -> {file storing the key to it, or returning it from a method}
        self._attributes: dict[str, set[str]] = {}
        #: attribute -> whether only test files are among those
        self._tests_only: dict[str, bool] = {}
        #: path -> names of that file that hold it
        self._own: dict[str, set[str]] = {}
        self._spread()

    def _spread(self) -> None:
        work = [(p, t) for p, t in self._sources if self._key in t]
        while work:
            new: set[str] = set()
            for path, text in work:
                new |= self._bind(path, text)
            word = re.compile(r"(?<!\w)(?:" + "|".join(map(re.escape, sorted(new))) + r")(?!\w)") if new else None
            work = [(p, t) for p, t in self._sources if any(n in t for n in new) and word.search(t)] if word else []

    def _bind(self, path: str, text: str) -> set[str]:
        """Find what ``path`` holds the key under; the names other files may read it by
        that were not known before."""
        file = _file(path, text, self._accessors)
        if file is None:
            return set()
        own = self._own.setdefault(path, set())
        test = self._is_test(path)
        new: set[str] = set()

        def publish(owner: str, name: str) -> None:
            owners = self._owners.setdefault(name, {})
            if owner not in owners or (owners[owner] and not test):
                owners[owner] = test
                new.add(name)

        changed = True
        while changed:
            changed = False
            for name, values in file.shared.items():
                if name not in own and any(self._holds(path, file, v, spreading=True) for v in values):
                    own.add(name)
                    changed = True
            for name, values in file.stored.items():
                holders = self._attributes.setdefault(name, set())
                if path not in holders and any(self._holds(path, file, v, spreading=True) for v in values):
                    holders.add(path)
                    self._tests_only[name] = test and self._tests_only.get(name, True)
                    changed = True
            for name in [*file.imports, *(n for n in self._owners if file.stars)]:  # held by a name imported here in turn
                if name not in own and self._imported(path, file, name):
                    own.add(name)
                    changed = True
        for name in own:
            publish(_module(path), name)
        for (owner, name), values in file.members.items():
            if path in self._attributes.get(name, ()) and any(self._holds(path, file, v, spreading=True) for v in values):
                publish(owner, name)
        return new

    def _owned(self, path: str, name: str, owners: Iterable[str]) -> bool:
        """Whether one of ``owners`` (every one, for ``""``) holds the key under ``name``
        for ``path`` to read."""
        held = self._owners.get(name)
        if not held:
            return False
        test = self._is_test(path)
        return any((test or not only) and ("" in owners or owner in owners) for owner, only in held.items())

    def _imported(self, path: str, file: _File, name: str) -> bool:
        if name in file.imports:
            module, original = file.imports[name]
            return self._owned(path, original, (module,))
        return bool(file.stars) and self._owned(path, name, file.stars)

    def _attribute(self, path: str, name: str, spreading: bool) -> bool:
        """Whether an attribute read off a value of no known class may hold the key. While
        ``spreading`` only this file's own stores count: across files a common name
        (``features``, ``title``) would hand it to every value built from one."""
        holders = self._attributes.get(name)
        if not holders:
            return False
        return path in holders or (not spreading and (not self._tests_only[name] or self._is_test(path)))

    def _holds(self, path: str, file: _File, expression: ast.expr, spreading: bool = False, near: bool = False) -> bool:
        """``near``: what an attribute of the same name holds in another file says nothing."""
        parts = file.parts(expression, whole=not spreading)
        spreading = spreading or near
        if any(self._spells.search(s) for s in parts.strings):
            return True
        for name, base in parts.attributes:
            if (base and self._owned(path, name, (base,))) or self._attribute(path, name, spreading):
                return True
        if any(self._owned(path, name, ("",)) or self._attribute(path, name, spreading) for name in parts.spelled):
            return True
        if parts.any_name and self.mentions(path, file.text):
            return True
        own = self._own.get(path, set())
        return any(name in own or self._imported(path, file, name) for name in parts.names)

    def mentions(self, path: str, text: str) -> bool:
        """Whether ``text`` spells the key or a name ``path`` may read it by: a file that
        does not is never parsed."""
        if self._key in text and self._spells.search(text):
            return True
        test = self._is_test(path)
        names = frozenset(n for n, owners in self._owners.items() if test or not all(owners.values()))
        attributes = frozenset(n for n, holders in self._attributes.items() if holders and (test or not self._tests_only[n])) - names
        if not names and not attributes:
            return False
        pattern = self._patterns.get((names, attributes))
        if pattern is None:
            # An attribute is read after a dot or, by `getattr`, in a string.
            spelled = [rf"(?<!\w)(?:{'|'.join(sorted(names))})(?!\w)"] if names else []
            if attributes:
                spelled.append(rf"[.\"'][\s\\]*(?:{'|'.join(sorted(attributes))})(?!\w)")
            pattern = self._patterns[(names, attributes)] = re.compile("|".join(spelled))
        return pattern.search(text) is not None

    def _hands(self, path: str, file: _File, argument: ast.expr) -> bool:
        """Whether an argument handed AS the key may be it: a plain string only when it is."""
        if isinstance(argument, ast.Constant):
            return argument.value == self._key
        return self._holds(path, file, argument)

    def holds(self, path: str, text: str, argument: ast.expr) -> bool:
        """Whether ``argument`` (of ``path``, from any parse of ``text``), handed as the
        key, may be it."""
        if isinstance(argument, ast.Constant):
            return argument.value == self._key
        if not self.mentions(path, text):
            return False
        file = _file(path, text, self._accessors)
        if file is None:
            return False
        # Kept per node, by identity: a node of another parse may not outlive this call.
        file._parts.pop((id(argument), True), None)
        try:
            return self._hands(path, file, argument)
        finally:
            file._parts.pop((id(argument), True), None)

    def calls(self, path: str, text: str) -> dict[tuple[int, int, int, int], ast.Call] | None:
        """The calls of ``path`` by where they are; ``None`` when it does not parse."""
        file = _file(path, text, self._accessors)
        return None if file is None else {span(c): c for c in file.calls}

    def hand_offs(self, path: str, text: str, accessor: str, positions: frozenset[int], declared: bool = False) -> list[HandOff]:
        """The calls of ``path`` that may hand the key to ``accessor``, in the file's order.
        ``declared``: ``positions`` is the customer's word (:mod:`flag_cleanup.python_declared_key`)."""
        if not self.mentions(path, text):
            return []
        file = _file(path, text, self._accessors, keep=len(self._accessors) > 1)
        if file is None:
            return []
        names = file.aliases(accessor)
        imported = {local for local, (_module, name) in file.imports.items() if name == accessor}
        found: list[HandOff] = []
        for call in file.calls:
            name = _called(call)
            every = [*call.args, *(k.value for k in call.keywords)]
            written: list[ast.expr] = []
            if name == accessor or (name in imported and isinstance(call.func, ast.Name)):
                handed, written = _at(call, positions), [call.func]
            elif name in names:
                handed = every  # `h = partial(m.has, user)`: any position may be the key's
            elif name in ("exec", "eval") and isinstance(call.func, ast.Name):
                # The code run is a string: one calling the accessor in a file that spells
                # the key, or a name holding it, may hand it on.
                run = re.compile(rf"(?<!\w){re.escape(accessor)}\s*\(")
                if any(run.search(s) for a in every for s in file.parts(a).strings):
                    found.append(HandOff(call.lineno, file.snippet(call), (), call))
                continue
            elif name.startswith("assert"):
                continue  # `m.has.assert_called_with(KEY)`: a test double's, never a call
            else:
                called = file.references(call.func, names)
                if called:
                    handed, written = every, called
                else:
                    written = [r for a in every for r in file.references(a, names)]
                    handed = every if written else []
            if declared and written == [call.func] and _another_flag(call, positions, self._spellings):
                kept = any(self._holds(path, file, k.value, near=True) for k in call.keywords)
            else:
                kept = any(self._hands(path, file, a) for a in handed)
            if kept:
                found.append(HandOff(call.lineno, file.snippet(call), tuple(_span(w) for w in written), call))
        return sorted(found, key=lambda h: h.line)


def _module(path: str) -> str:
    """The last name an import spells ``path``'s module with."""
    pure = PurePath(path)
    return pure.parent.name if pure.stem == "__init__" else pure.stem


def _at(call: ast.Call, positions: frozenset[int]) -> list[ast.expr]:
    """The arguments a call may hand at one of ``positions``: the one written there, every
    one from a splat that may fill one on, and any keyword's value."""
    handed: list[ast.expr] = [k.value for k in call.keywords]
    splat = False
    for index, argument in enumerate(call.args):
        splat = splat or (isinstance(argument, ast.Starred) and index <= max(positions))
        if index in positions or splat:
            handed.append(argument)
    return handed


def _another_flag(call: ast.Call, positions: frozenset[int], spellings: frozenset[str]) -> bool:
    """Whether a plain string that is none of ``spellings`` fills every one of ``positions``, and nothing is splatted."""
    if any(isinstance(a, ast.Starred) for a in call.args) or any(k.arg is None for k in call.keywords):
        return False
    held = [call.args[p] if p < len(call.args) else None for p in positions]
    return all(isinstance(a, ast.Constant) and isinstance(a.value, str) and a.value not in spellings for a in held)


def _span(node: ast.expr) -> tuple[tuple[int, int], tuple[int, int]]:
    return (node.lineno - 1, node.col_offset), ((node.end_lineno or node.lineno) - 1, node.end_col_offset or node.col_offset)
