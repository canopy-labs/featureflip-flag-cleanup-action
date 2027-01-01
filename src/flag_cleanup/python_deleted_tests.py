"""What still uses the name of a Python test the run deleted.

A test goes with the branch it is about, and its name can have another use in the same
scope: ``test_b = test_a`` in the class body, a call, a list of tests. Python looks the name
up when that line runs, so one left behind raises ``NameError``, and at class or module level
the whole file stops importing.

:func:`settle` compares the file the run started from with the one it wrote, so it covers
every pass that deletes a test. A statement that only gives the deleted test another name is
the same test again: it goes too, when nothing uses the new name. Any other use is reported,
and the flag is refused with its line named.

A use is counted only when the name leads to the deleted test: a bare name by Python's scope
rules, ``self.test_a`` or ``HomeTest.test_a`` through the classes of the file, and a string
only where it is known to name a test (``getattr``, ``__all__``, ``HomeTest("test_a")``,
``depends=[...]``).
"""

from __future__ import annotations

import ast
import os
import re
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from flag_cleanup import python_view
from flag_cleanup.read_once import ReadOnce

_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
_COMPREHENSIONS = (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)
_NAMED_ATTRIBUTE = frozenset({"getattr", "delattr", "hasattr"})
_NAMESPACES = frozenset({"locals", "globals", "vars"})

#: A class by the names of the classes around it and its own; ``()`` is the module.
Scope = tuple[str, ...]
Position = tuple[int, int]


@dataclass(frozen=True)
class Settled:
    content: str
    #: Each other name of a deleted test that went with it, as the report spells it.
    aliases: tuple[str, ...] = ()
    #: Why the flag is refused, or ``None``.
    reason: str | None = None


@dataclass(frozen=True)
class _Use:
    node: ast.AST
    name: str


def checkout(repo_dir: str) -> ReadOnce[list[ast.ImportFrom]]:
    """The files :func:`settle` looks in for a use elsewhere, one for all the files of a run."""
    return ReadOnce(repo_dir, ".py", _from_imports)


def settle(before: str, after: str, path: str, files: ReadOnce[list[ast.ImportFrom]]) -> Settled | None:
    """``after`` without the other names of the tests that went from ``before``; ``None``
    when nothing uses the name of one."""
    if before == after:
        return None
    try:
        old, new = _File(python_view.parse(before)), _File(python_view.parse(after))
    except (SyntaxError, ValueError, RecursionError):
        return None
    gone = {
        (scope, name)
        for scope, names in old.tests.items()
        if scope in new.scopes
        for name, count in names.items()
        if new.tests.get(scope, {}).get(name, 0) < count
    }
    if not gone:
        return None
    named = {name: name for _, name in gone}
    dropped: dict[int, ast.stmt] = {}
    aliases: list[tuple[Position, str]] = []
    while True:
        uses = list(new.uses(gone, dropped))
        found = False
        for use in uses:
            held = new.aliases.get(id(use.node))
            if held is None or id(held[1]) in dropped:
                continue
            scope, statement, targets = held
            dropped[id(statement)] = statement
            found = True
            for target in targets:
                gone.add((scope, target))
                named[target] = named[use.name]
                aliases.append((_at(statement), f"{'.'.join((*scope, target))}, another name for {named[use.name]}"))
        if not found:
            break
    if uses:
        use = min(uses, key=lambda u: _at(u.node))
        line = _original_line(before, after, use.node.lineno)
        return Settled(after, reason=_reason(f"line {line}", use.name, named[use.name]))
    lost = {(scope, name) for scope, name in gone if not scope or new.led_to(scope, name, gone, dropped)}
    outside = _imported(lost, path, files)
    if outside is not None:
        where, name = outside
        return Settled(after, reason=_reason(where, name, named[name]))
    if not dropped:
        return None
    content = _without(after, new, dropped)
    try:
        python_view.parse(content)
    except (SyntaxError, ValueError):
        statement = min(dropped.values(), key=_at)
        name = next(iter(named))
        return Settled(after, reason=_reason(f"line {_original_line(before, after, statement.lineno)}", name, named[name]))
    return Settled(content, tuple(text for _, text in sorted(aliases)))


def _reason(where: str, name: str, test: str) -> str:
    called = f"`{name}`" if name == test else f"`{name}`, another name for `{test}`"
    return (
        f"{where} uses {called}, a test of the branch this removal deletes, and would fail "
        "once it is gone, so rewrite that line or delete the test first"
    )


def _at(node: ast.AST) -> Position:
    return node.lineno, node.col_offset


def _original_line(before: str, after: str, line: int) -> int:
    """``line`` of ``after`` in the file as the customer has it, by its text when only one line has it."""
    text = after.splitlines()[line - 1]
    held = [n for n, other in enumerate(before.splitlines(), 1) if other == text]
    return held[0] if len(held) == 1 else line


def _own(body: list[ast.stmt]) -> Iterator[tuple[ast.stmt, list[ast.stmt]]]:
    """Each statement that runs in the scope of ``body``, with the list it stands in:
    those under an ``if`` or a ``try`` too, those of a function or a class not."""
    for statement in body:
        yield statement, body
        if isinstance(statement, (*_FUNCTIONS, ast.ClassDef)):
            continue
        for field in ("body", "orelse", "finalbody"):
            yield from _own(getattr(statement, field, None) or [])
        for holder in [*getattr(statement, "handlers", ()), *getattr(statement, "cases", ())]:
            yield from _own(holder.body)


def _stored(node: ast.AST) -> Iterator[tuple[str, Position]]:
    """The names the scope ``node`` runs in is given by it, and where."""
    if isinstance(node, (*_FUNCTIONS, ast.ClassDef)):
        yield node.name, _at(node)
        return
    if isinstance(node, (ast.Lambda, *_COMPREHENSIONS)):
        return
    if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
        yield node.id, _at(node)
    elif isinstance(node, (ast.Import, ast.ImportFrom)):
        for alias in node.names:
            yield (alias.asname or alias.name).split(".")[0], _at(node)
    elif isinstance(node, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)) and node.name:
        yield node.name, _at(node)
    elif isinstance(node, ast.MatchMapping) and node.rest:
        yield node.rest, _at(node)
    for child in ast.iter_child_nodes(node):
        yield from _stored(child)


class _File:
    """The scopes of one parsed file: what each binds, and where a name is used."""

    def __init__(self, tree: ast.Module) -> None:
        self.tree = tree
        self.scopes: dict[Scope, ast.Module | ast.ClassDef] = {}
        self.tests: dict[Scope, dict[str, int]] = {}
        #: scope -> name -> (where it is bound, the statement that does)
        self.bound: dict[Scope, dict[str, list[tuple[Position, int]]]] = {}
        #: id of the value -> (scope, statement, the names it gives it), for each statement
        #: that only gives a function another name
        self.aliases: dict[int, tuple[Scope, ast.stmt, list[str]]] = {}
        self.blocks: dict[int, list[ast.stmt]] = {}
        self._enter((), tree)

    def _enter(self, scope: Scope, node: ast.Module | ast.ClassDef) -> None:
        self.scopes[scope] = node
        bound = self.bound.setdefault(scope, {})
        tests = self.tests.setdefault(scope, {})
        for statement, block in _own(node.body):
            self.blocks[id(statement)] = block
            if isinstance(statement, ast.ClassDef):
                self._enter((*scope, statement.name), statement)
            if isinstance(statement, _FUNCTIONS) and statement.name.startswith("test"):
                tests[statement.name] = tests.get(statement.name, 0) + 1
            nested = isinstance(statement, (ast.If, ast.Try, ast.With, ast.For, ast.While, ast.Match, ast.AsyncFor, ast.AsyncWith))
            for name, at in _stored(statement):
                # What a nested statement binds is recorded for that statement as well.
                bound.setdefault(name, []).append((at, id(statement) if not nested else 0))
            targets = _renames(statement)
            if targets is not None:
                self.aliases[id(statement.value)] = (scope, statement, targets)

    def _binds(self, scope: Scope, name: str, dropped: dict[int, ast.stmt], before: Position | None) -> bool:
        lost = {_at(s) for s in dropped.values()}
        return any(
            statement not in dropped
            and at not in lost
            and not any(_at(s) <= at <= (s.end_lineno, s.end_col_offset) for s in dropped.values())
            and (before is None or at < before)
            for at, statement in self.bound.get(scope, {}).get(name, ())
        )

    def uses(self, gone: set[tuple[Scope, str]], dropped: dict[int, ast.stmt]) -> Iterator[_Use]:
        yield from _Reader(self, gone, dropped).read()

    def led_to(self, cls: Scope, name: str, gone: set[tuple[Scope, str]], dropped: dict[int, ast.stmt], seen: frozenset[Scope] = frozenset()) -> bool | None:
        """Whether ``name`` looked up on class ``cls`` was the deleted test: ``False`` when a
        class of the file still answers it, ``None`` when none ever did."""
        if cls not in self.scopes or cls in seen or not cls:
            return None
        if self._binds(cls, name, dropped, None):
            return False
        answers = [
            self.led_to((base.id,), name, gone, dropped, seen | {cls})
            for base in self.scopes[cls].bases
            if isinstance(base, ast.Name)
        ]
        inherited = next((a for a in answers if a is not None), None)
        if (cls, name) in gone:
            return inherited is not False
        return inherited

    def order(self, cls: Scope) -> list[Scope]:
        """The classes of the file a name is looked up on for ``cls``, in turn."""
        found: list[Scope] = []

        def walk(scope: Scope, below: tuple[Scope, ...]) -> None:
            if scope in below or scope not in self.scopes:
                return
            found.append(scope)
            for base in self.scopes[scope].bases:
                if isinstance(base, ast.Name):
                    walk((base.id,), (*below, scope))

        walk(cls, ())
        # A base two classes share comes after both.
        return [c for i, c in enumerate(found) if c not in found[i + 1 :]]

    def past(self, cls: Scope, owner: Scope, name: str, gone: set[tuple[Scope, str]], dropped: dict[int, ast.stmt]) -> bool:
        """Whether ``super().name`` in a method of ``owner``, run for a ``cls``, was the deleted test."""
        order = self.order(cls)
        found = False
        for scope in order[order.index(owner) + 1 :] if owner in order else ():
            if self._binds(scope, name, dropped, None):
                return False
            found = found or (scope, name) in gone
        return found

    def run_as(self, cls: Scope) -> Iterator[Scope]:
        """``cls`` and the classes of the file built on it: a mixin's ``self`` is one of those."""
        found, todo = {cls}, [cls]
        while todo:
            base = todo.pop()
            yield base
            for scope, node in self.scopes.items():
                if scope and scope not in found and any(isinstance(b, ast.Name) and (b.id,) == base for b in node.bases):
                    found.add(scope)
                    todo.append(scope)


def _renames(statement: ast.stmt) -> list[str] | None:
    """The names ``statement`` gives the function its value is, when that is all it does."""
    if isinstance(statement, ast.Assign):
        targets = statement.targets
    elif isinstance(statement, ast.AnnAssign) and isinstance(statement.annotation, (ast.Name, ast.Constant)):
        targets = [statement.target]
    else:
        return None
    value = statement.value
    if not (isinstance(value, ast.Name) or (isinstance(value, ast.Attribute) and isinstance(value.value, ast.Name))):
        return None
    return [t.id for t in targets] if all(isinstance(t, ast.Name) for t in targets) else None


@dataclass(frozen=True)
class _Where:
    """Where a node runs: the class body or module, or a function in one."""

    scope: Scope
    #: Runs later, when every statement of the module has.
    later: bool = False
    #: The names functions and comprehensions around it bind.
    local: frozenset[str] = frozenset()
    #: The class a method belongs to and what it calls the object it is called on.
    owner: Scope = ()
    receiver: str | None = None


class _Reader:
    def __init__(self, file: _File, gone: set[tuple[Scope, str]], dropped: dict[int, ast.stmt]) -> None:
        self.file, self.gone, self.dropped = file, gone, dropped
        self.names = {name for _, name in gone}
        self.found: list[_Use] = []

    def read(self) -> list[_Use]:
        for statement in self.file.tree.body:
            self._visit(statement, _Where(()))
        return self.found

    def _visit(self, node: ast.AST, where: _Where) -> None:
        if id(node) in self.dropped:
            return
        if isinstance(node, (*_FUNCTIONS, ast.Lambda)):
            self._function(node, where)
            return
        if isinstance(node, ast.ClassDef):
            for part in [*node.decorator_list, *node.bases, *node.keywords]:
                self._visit(part, where)
            inner = (*where.scope, node.name)
            if where.later:  # a class made in a function: its names are looked up as that function's
                local = where.local | {n for s in node.body for n, _ in _stored(s)}
                inside = _Where(where.scope, True, local)
            else:
                inside = _Where(inner)
            for statement in node.body:
                self._visit(statement, inside)
            return
        if isinstance(node, _COMPREHENSIONS):
            targets = {n.id for g in node.generators for n in ast.walk(g.target) if isinstance(n, ast.Name)}
            where = _Where(where.scope, where.later, where.local | targets, where.owner, where.receiver)
        self._judge(node, where)
        for child in ast.iter_child_nodes(node):
            self._visit(child, where)

    def _function(self, node: ast.AST, where: _Where) -> None:
        arguments = node.args
        outside = [*arguments.defaults, *(d for d in arguments.kw_defaults if d is not None)]
        every = [*arguments.posonlyargs, *arguments.args, *arguments.kwonlyargs]
        every += [a for a in (arguments.vararg, arguments.kwarg) if a is not None]
        body = [node.body]
        if not isinstance(node, ast.Lambda):
            outside += [*node.decorator_list, *(a.annotation for a in every if a.annotation), *([node.returns] if node.returns else [])]
            body = node.body
        for part in outside:
            self._visit(part, where)
        shared = {n for s in body for g in ast.walk(s) if isinstance(g, ast.Global) for n in g.names}
        local = ({a.arg for a in every} | {n for s in body for n, _ in _stored(s)}) - shared
        first = next((a.arg for a in [*arguments.posonlyargs, *arguments.args]), None)
        method = not where.later and bool(where.scope) and not isinstance(node, ast.Lambda)
        owner, receiver = (where.scope, first) if method else (where.owner, where.receiver)
        if not method and receiver in {a.arg for a in every}:
            receiver = None
        inside = _Where(where.scope, True, where.local | local, owner, receiver)
        for statement in body:
            self._visit(statement, inside)

    def _judge(self, node: ast.AST, where: _Where) -> None:
        if isinstance(node, ast.Name):
            if node.id in self.names and not isinstance(node.ctx, ast.Store) and self._bare(node.id, _at(node), where):
                self.found.append(_Use(node, node.id))
        elif isinstance(node, ast.Attribute):
            if node.attr in self.names and not isinstance(node.ctx, ast.Store) and self._on(node.value, node.attr, where):
                self.found.append(_Use(node, node.attr))
        elif isinstance(node, ast.Call):
            self._call(node, where)
        elif isinstance(node, ast.Subscript):
            called = node.value.func if isinstance(node.value, ast.Call) else None
            name = _string(node.slice)
            if isinstance(called, ast.Name) and called.id in _NAMESPACES and name in self.names and not isinstance(node.ctx, ast.Store):
                scope = _Where(()) if called.id == "globals" or where.later else where
                if self._bare(name, _at(node), scope):
                    self.found.append(_Use(node, name))
        elif isinstance(node, (ast.Assign, ast.AugAssign)) and not where.scope and not where.later:
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if any(isinstance(t, ast.Name) and t.id == "__all__" for t in targets):
                self._strings(node.value, where)

    def _bare(self, name: str, at: Position, where: _Where) -> bool:
        if name in where.local:
            return False
        if not where.later and where.scope:
            if self.file._binds(where.scope, name, self.dropped, at):
                return False
            if (where.scope, name) in self.gone:
                return True
        return ((), name) in self.gone and not self.file._binds((), name, self.dropped, None if where.later else at)

    def _on(self, receiver: ast.AST, name: str, where: _Where) -> bool:
        """Whether ``receiver.name`` was the deleted test; what cannot be told counts."""
        if _is_super(receiver) and where.owner:
            return any(self.file.past(c, where.owner, name, self.gone, self.dropped) for c in self.file.run_as(where.owner))
        cls = self._class(receiver, where)
        if cls is not None:
            return any(self.file.led_to(c, name, self.gone, self.dropped) for c in self.file.run_as(cls))
        # An object this cannot read could be of the class, never of the module.
        return any(scope for scope, held in self.gone if held == name)

    def _class(self, node: ast.AST, where: _Where) -> Scope | None:
        if isinstance(node, ast.Name):
            if node.id == where.receiver:
                return where.owner
            return (node.id,) if (node.id,) in self.file.scopes and node.id not in where.local else None
        if isinstance(node, ast.Attribute) and node.attr == "__class__":
            return self._class(node.value, where)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            if node.func.id == "type" and len(node.args) == 1:
                return self._class(node.args[0], where)
            return self._class(node.func, where)
        return None

    def _call(self, node: ast.Call, where: _Where) -> None:
        called = node.func
        first = _string(node.args[0]) if node.args else None
        second = _string(node.args[1]) if len(node.args) > 1 else None
        by_name = (isinstance(called, ast.Name) and called.id in _NAMED_ATTRIBUTE) or (
            isinstance(called, ast.Attribute) and called.attr == "object"  # `patch.object(HomeTest, "test_a")`
        )
        if by_name and second in self.names and self._on(node.args[0], second, where):
            self.found.append(_Use(node, second))
        elif first in self.names and isinstance(called, ast.Name) and (called.id,) in self.file.scopes:
            if self.file.led_to((called.id,), first, self.gone, self.dropped):
                self.found.append(_Use(node, first))
        for keyword in node.keywords:
            if keyword.arg == "depends":  # pytest-dependency: a test of a missing one is skipped
                self._strings(keyword.value, where)

    def _strings(self, node: ast.AST, where: _Where) -> None:
        for held in ast.walk(node):
            text = _string(held)
            if text is None:
                continue
            *scope, name = text.split("::")
            if (tuple(scope), name) in self.gone and not self.file._binds(tuple(scope), name, self.dropped, None):
                self.found.append(_Use(held, name))


def _is_super(node: ast.AST) -> bool:
    return isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "super"


def _string(node: ast.AST) -> str | None:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _without(source: str, file: _File, dropped: dict[int, ast.stmt]) -> str:
    """``source`` without ``dropped``; a block they were all of keeps a ``pass``."""
    from flag_cleanup import python_overrides

    starts = [0]
    for line in source.encode("utf-8").split(b"\n"):
        starts.append(starts[-1] + len(line) + 1)
    kept: set[int] = set()
    for key in dropped:
        block = file.blocks[key]
        if all(id(s) in dropped for s in block):
            kept.add(id(block[0]))
    for statement in sorted(dropped.values(), key=_at, reverse=True):
        start = starts[statement.lineno - 1] + statement.col_offset
        end = starts[statement.end_lineno - 1] + statement.end_col_offset
        data = source.encode("utf-8")
        line = data[starts[statement.lineno - 1] : start] + data[end : starts[statement.end_lineno]]
        rest = line.strip()
        if id(statement) in kept:
            source = (data[:start] + b"pass" + data[end:]).decode("utf-8")
        elif rest and not rest.startswith(b"#"):
            # Another statement shares the line: `x = 1; test_b = test_a`.
            source = (data[:start] + b"pass" + data[end:]).decode("utf-8")
        else:
            source = python_overrides._delete_lines(source, start, end)
    return source


def _from_imports(text: str) -> list[ast.ImportFrom]:
    try:
        tree = python_view.parse(text)
    except (SyntaxError, ValueError, RecursionError):
        return []
    return [node for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)]


def _imported(gone: set[tuple[Scope, str]], path: str, files: ReadOnce[list[ast.ImportFrom]]) -> tuple[str, str] | None:
    """``(file and line, name)`` of a use elsewhere of a deleted test: an import of a
    module-level one, or a method read off its class, or off a class right below it."""
    names = {name for scope, name in gone if not scope}
    methods = {(scope[0], name) for scope, name in gone if len(scope) == 1}
    own = Path(path).resolve()
    package = own.name == "__init__.py"
    module = (own.parent if package else own.with_suffix("")).parts
    # Only a file that imports from the module can use the test, and it spells the module's
    # name, unless that is the package it is in itself (`from . import`).
    spelled = re.compile("" if package else rf"(?<!\w){re.escape(module[-1])}(?!\w)")
    for resolved, (file, text) in files.texts().items() if names or methods else ():
        if resolved == str(own) or not any(name in text for _, name in gone) or not spelled.search(text):
            continue
        imports = [node for node in files.made(resolved) if _names_module(node, resolved, module)]
        if not imports:
            continue
        where = os.path.relpath(file, files.repo_dir)
        classes: dict[str, str] = {}
        for node in imports:
            held = next((a.name for a in node.names if a.name in names), None)
            if held is not None:
                return f"line {node.lineno} of {where}", held
            classes |= {a.asname or a.name: a.name for a in node.names}
        for node, name in _methods_read(python_view.parse(text), classes, methods):
            return f"line {node.lineno} of {where}", name
    return None


def _names_module(node: ast.ImportFrom, reader: str, module: tuple[str, ...]) -> bool:
    spelled = tuple(node.module.split(".")) if node.module else ()
    if node.level:
        at = Path(reader).parents
        return node.level <= len(at) and (*at[node.level - 1].parts, *spelled) == module
    return bool(spelled) and module[-len(spelled) :] == spelled


def _methods_read(tree: ast.Module, classes: dict[str, str], methods: set[tuple[str, str]]) -> Iterator[tuple[ast.Attribute, str]]:
    """The reads of ``methods`` off a class ``classes`` imports, or in a class built on it
    off ``self`` or ``super()``."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            if (classes.get(node.value.id), node.attr) in methods:
                yield node, node.attr
        if not isinstance(node, ast.ClassDef):
            continue
        bases = {classes.get(b.id) for b in node.bases if isinstance(b, ast.Name)}
        own = {name for statement in node.body for name, _ in _stored(statement)}
        for method in (s for s in node.body if isinstance(s, _FUNCTIONS)):
            receiver = next((a.arg for a in [*method.args.posonlyargs, *method.args.args]), None)
            for read in ast.walk(method):
                if isinstance(read, ast.Attribute) and any((b, read.attr) in methods for b in bases):
                    itself = isinstance(read.value, ast.Name) and read.value.id == receiver and read.attr not in own
                    if itself or _is_super(read.value):
                        yield read, read.attr
