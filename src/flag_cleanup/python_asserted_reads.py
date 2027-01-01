"""What a Python test's assertions say once the flag has a fixed value.

``assert Service(None).pay() == "old"`` is worked out by reading ``pay`` with the flag's read
replaced by the value: the constants each path can return, through ``if``, early returns, locals and
the plain functions it calls. Anything else (a loop's result, an argument, a library) is unknown, and an
assertion on it says nothing. So a verdict is a proof, and no verdict is no claim.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from flag_cleanup import python_accessor_patches as patches, python_view

if TYPE_CHECKING:
    from flag_cleanup.python_accessor_patches import Context
    from flag_cleanup.python_test_reach import _Test

#: The constants (as ``(type, value)``) or one object something can be; ``None`` when unknown.
_Values = frozenset | None
_LIMIT = 16
_DEPTH = 8
_SKIPS = re.compile(r"\b(?:skip(?:if|unless|test)?|importorskip|xfail|expectedfailure)\b", re.IGNORECASE)

_COMPARED = {
    "assertEqual": ast.Eq, "assertEquals": ast.Eq, "assertNotEqual": ast.NotEq, "assertIs": ast.Is, "assertIsNot": ast.IsNot,
    "assertIn": ast.In, "assertNotIn": ast.NotIn,
}
_AGAINST_NONE = {"assertIsNone": ast.Is, "assertIsNotNone": ast.IsNot}
_FUNCTION = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)


@dataclass(frozen=True)
class _Object:
    """An instance of a class of the checkout, or a module of it."""

    path: str
    #: ``None`` for a module.
    cls: str | None = None


@dataclass
class Expectation:
    #: The first assertion that holds under the removed value and surely fails under the kept one.
    fails: str | None = None
    #: Whether every assertion does, and the test does nothing else.
    only_removed: bool = False
    #: The modules whose reads were given a value.
    modules: set[str] = field(default_factory=set)


def _constant(value: object) -> frozenset:
    return frozenset({(type(value), value)})


def _own(node: ast.AST) -> Iterator[ast.AST]:
    """``node`` and what is under it, but for the insides of functions and classes in it."""
    pending = [node]
    while pending:
        at = pending.pop()
        yield at
        if not isinstance(at, (*_FUNCTION, ast.ClassDef)):
            pending += ast.iter_child_nodes(at)


def _bound_in(node: ast.AST) -> set[str]:
    """The names something under ``node`` gives a value."""
    return {name for n in _own(node) for name in _binds(n)}


class _Reading:
    """One evaluation, with every read of the flag through ``name`` answering ``value``."""

    def __init__(
        self, context: Context, name: str, value: bool, test: tuple[str, ast.Module],
        bound: dict[int, tuple[ast.Module, dict[str, list[ast.AST]], set[str]]],
    ) -> None:
        self.context, self.name, self.value = context, name, value
        #: By the ``id`` of a module's tree, kept with it: what binds each name, and those a ``global`` names.
        self.bound = bound
        #: The test's own file, as it is now.
        self.test = test
        self.modules: set[str] = set()
        #: The functions and classes gone through: one that a test replaces answers otherwise.
        self.used: set[str] = set()
        self.running: list[tuple[str, int]] = []

    # --- names ------------------------------------------------------------------------------

    def tree(self, path: str) -> ast.Module | None:
        return self.test[1] if path == self.test[0] else _tree(self.context, path)

    def member(self, path: str, name: str, hops: int = 2) -> tuple[str, ast.AST] | _Object | None:
        """What ``name`` of the module at ``path`` always is: a definition, or a module."""
        tree = self.tree(path)
        if tree is None:
            return None
        if id(tree) not in self.bound:
            table: dict[str, list[ast.AST]] = {}
            for node in (n for s in tree.body for n in _own(s)):
                for each in _binds(node):
                    table.setdefault(each, []).append(node)
            self.bound[id(tree)] = tree, table, {g for n in ast.walk(tree) if isinstance(n, ast.Global) for g in n.names}
        _, table, anywhere = self.bound[id(tree)]
        bound = table.get(name, [])
        if len(bound) != 1 or name in anywhere:
            return None
        if isinstance(bound[0], (ast.FunctionDef, ast.ClassDef)):
            return (path, bound[0]) if bound[0] in tree.body else None
        parsed = self.context.parsed(path)
        if not isinstance(bound[0], (ast.Import, ast.ImportFrom)) or parsed is None or hops == 0:
            return None
        found = []
        for file, inside in parsed[2].get(name, ()):
            if inside is None:
                found += [_Object(file)] if self.tree(file) is not None else []
            elif self.member(file, inside, hops - 1) is not None:
                found.append(self.member(file, inside, hops - 1))
        if isinstance(bound[0], ast.Import) and any(a.asname is None and "." in a.name for a in bound[0].names):
            return None  # `import a.b` binds `a`
        return found[0] if len(found) == 1 else None

    # --- expressions --------------------------------------------------------------------------

    def of(self, node: ast.AST, names: dict[str, _Values], path: str) -> _Values:
        found = self._of(node, names, path)
        return found if found is not None and len(found) <= _LIMIT else None

    def _of(self, node: ast.AST, names: dict[str, _Values], path: str) -> _Values:
        if isinstance(node, ast.Constant):
            return _constant(node.value)
        if isinstance(node, ast.Name):
            if node.id in names:
                return names[node.id]
            found = self.member(path, node.id)
            return frozenset({found}) if isinstance(found, _Object) else None
        if isinstance(node, ast.IfExp):
            found = frozenset()
            for truth in self.truth(node.test, names, path):
                part = self.of(node.body if truth else node.orelse, names, path)
                if part is None:
                    return None
                found |= part
            return found
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            return frozenset((bool, not t) for t in self.truth(node.operand, names, path))
        if isinstance(node, ast.BoolOp):
            stops = isinstance(node.op, ast.Or)
            found = frozenset()
            for at, part in enumerate(node.values):
                values = self.of(part, names, path)
                if values is None:
                    return None
                last = at == len(node.values) - 1
                found |= {v for v in values if last or stops in self.truths(v)}
                if all(self.truths(v) == {stops} for v in values):
                    break
            return found
        if isinstance(node, ast.Compare):
            return self.compared(node, names, path)
        if isinstance(node, ast.Call):
            return self.called(node, names, path)
        return None

    def knows(self, node: ast.AST, names: dict[str, _Values], path: str) -> bool:
        """Whether it is known what each call in ``node`` gives, so none tests anything else."""
        return all(self.of(n, names, path) is not None for n in ast.walk(node) if isinstance(n, ast.Call))

    def truth(self, node: ast.AST, names: dict[str, _Values], path: str) -> set[bool]:
        """What ``node`` can be as a condition."""
        if isinstance(node, ast.BoolOp):  # `flag and user.is_staff` is false when the flag is
            parts = [self.truth(v, names, path) for v in node.values]
            ending = isinstance(node.op, ast.Or)
            if any(p == {ending} for p in parts):
                return {ending}
            return {not ending} if all(p == {not ending} for p in parts) else {True, False}
        values = self.of(node, names, path)
        return {True, False} if values is None else set().union(*(self.truths(v) for v in values))

    def truths(self, value: object) -> set[bool]:
        """What ``value`` can be as a condition: an object is true unless its class, or one it is
        built on, may say otherwise."""
        if not isinstance(value, _Object):
            return {bool(value[1])}
        if value.cls is None:
            return {True}
        classes, known = self.classes(value.path, value.cls)
        says = any(name in _binds(n) for c in classes for s in c.body for n in _own(s) for name in ("__bool__", "__len__"))
        return {True} if known and not says else {True, False}

    def classes(self, path: str, name: str) -> tuple[list[ast.ClassDef], bool]:
        """The class ``name`` and those it is built on, and whether all of them are known."""
        found, pending, known = {}, [(path, name)], True
        while pending:
            where, called = pending.pop()
            member = self.member(where, called)
            if not isinstance(member, tuple) or not isinstance(member[1], ast.ClassDef):
                known = False
                continue
            if (member[0], member[1].lineno) in found:
                continue
            found[member[0], member[1].lineno] = member[1]
            known = known and not member[1].keywords and not member[1].decorator_list
            for base in member[1].bases:
                if isinstance(base, ast.Name):
                    pending += [] if base.id == "object" else [(member[0], base.id)]
                elif isinstance(base, ast.Attribute) and isinstance(base.value, ast.Name) and isinstance(
                    module := self.member(member[0], base.value.id), _Object
                ):
                    pending.append((module.path, base.attr))
                else:
                    known = False
        return list(found.values()), known

    def compared(self, node: ast.Compare, names: dict[str, _Values], path: str) -> _Values:
        if len(node.ops) != 1:
            return None
        operator, right_node = node.ops[0], node.comparators[0]
        left = self.of(node.left, names, path)
        if isinstance(operator, (ast.In, ast.NotIn)) and isinstance(right_node, (ast.Tuple, ast.List, ast.Set)):
            members = [self.of(e, names, path) for e in right_node.elts]
            if left is None or any(m is None or len(m) != 1 for m in members):
                return None
            held = [next(iter(m)) for m in members]
            if any(isinstance(v, _Object) for v in [*left, *held]):
                return None
            return frozenset((bool, any(v[1] == h[1] for h in held) == isinstance(operator, ast.In)) for v in left)
        right = self.of(right_node, names, path)
        if left is None or right is None or any(isinstance(v, _Object) for v in left | right):
            return None
        found = set()
        for _, a in left:
            for _, b in right:
                if isinstance(operator, (ast.Eq, ast.NotEq)):
                    found.add((a == b) == isinstance(operator, ast.Eq))
                elif isinstance(operator, (ast.Is, ast.IsNot)) and any(v is None or isinstance(v, bool) for v in (a, b)):
                    found.add((a is b) == isinstance(operator, ast.Is))  # identity: constants
                elif isinstance(operator, (ast.In, ast.NotIn)) and isinstance(a, str) and isinstance(b, str):
                    found.add((a in b) == isinstance(operator, ast.In))
                else:
                    return None
        return frozenset((bool, f) for f in found)

    def called(self, node: ast.Call, names: dict[str, _Values], path: str) -> _Values:
        function = node.func
        spelled = function.attr if isinstance(function, ast.Attribute) else function.id if isinstance(function, ast.Name) else None
        if spelled is None:
            return None
        head = function
        while isinstance(head, ast.Attribute):
            head = head.value
        if spelled == self.name and not (isinstance(function, ast.Name) and spelled in names):
            texts = self.context.texts(path)
            given = [*node.args, *(k.value for k in node.keywords)]
            if any(isinstance(g, ast.Constant) and g.value == self.context.flag_key or ast.unparse(g) in texts for g in given):
                self.modules.add(path)
                return _constant(self.value)
            return None
        if isinstance(function, ast.Name):
            found = None if spelled in names else self.member(path, spelled)
        else:
            held = self.of(function.value, names, path)
            holder = next(iter(held)) if held is not None and len(held) == 1 else None
            if not isinstance(holder, _Object):
                return None
            if holder.cls is not None:
                return self.method(holder, spelled)
            found = self.member(holder.path, spelled)
        if not isinstance(found, tuple):
            return None
        where, definition = found
        self.used.add(definition.name)
        if isinstance(definition, ast.ClassDef):
            return frozenset({_Object(where, definition.name)}) if not definition.decorator_list and not definition.keywords else None
        return self.returned(definition, where, {}) if not definition.decorator_list else None

    def method(self, holder: _Object, name: str) -> _Values:
        found = self.member(holder.path, holder.cls)
        if not isinstance(found, tuple) or not isinstance(found[1], ast.ClassDef):
            return None
        bound = [n for s in found[1].body for n in _own(s) if name in _binds(n)]
        if len(bound) != 1 or not isinstance(bound[0], ast.FunctionDef) or bound[0] not in found[1].body:
            return None
        # `self.pay = ...` or `__getattribute__`, of a class it is built on too, answers instead of the method.
        for each in self.classes(holder.path, holder.cls)[0]:
            if any(_puts(n, name) for n in ast.walk(each)) or any(
                isinstance(n, ast.FunctionDef) and n.name in ("__getattribute__", "__new__") for n in each.body
            ):
                return None
        method = bound[0]
        kind = [ast.unparse(d) for d in method.decorator_list]
        if kind not in ([], ["staticmethod"], ["classmethod"]):
            return None
        self.used.add(name)
        first = [a.arg for a in [*method.args.posonlyargs, *method.args.args]][:1] if kind != ["staticmethod"] else []
        return self.returned(method, holder.path, {n: frozenset({holder}) for n in first} if kind == [] else {})

    # --- functions ----------------------------------------------------------------------------

    def returned(self, function: ast.FunctionDef, path: str, given: dict[str, _Values]) -> _Values:
        """What a call of ``function`` can give, whatever it is handed."""
        key = (path, function.lineno)
        inner = [n for s in function.body for n in _own(s)]
        if key in self.running or len(self.running) >= _DEPTH or any(
            isinstance(n, (ast.Yield, ast.YieldFrom, ast.NamedExpr, ast.Global, ast.Nonlocal, ast.Delete)) for n in inner
        ):
            return None
        spec = function.args
        names: dict[str, _Values] = dict.fromkeys(
            [a.arg for a in [*spec.posonlyargs, *spec.args, *spec.kwonlyargs, *filter(None, (spec.vararg, spec.kwarg))]]
        )
        # A local is one throughout the function: unknown until it is given a value.
        names |= dict.fromkeys(name for s in function.body for name in _bound_in(s))
        names |= given
        self.running.append(key)
        try:
            found, after = self.block(function.body, names, path)
        finally:
            self.running.pop()
        if found is None:
            return None
        return found if after is None else found | _constant(None)

    def block(self, body: list[ast.stmt], names: dict[str, _Values], path: str) -> tuple[_Values, dict[str, _Values] | None]:
        """``(what it can return, the names after it)``; no names when nothing gets past it."""
        found: frozenset = frozenset()
        for statement in body:
            if isinstance(statement, ast.Return):
                value = _constant(None) if statement.value is None else self.of(statement.value, names, path)
                return (None if value is None else found | value), None
            if isinstance(statement, ast.Raise):
                return found, None
            if isinstance(statement, ast.If):
                ways = []
                for truth in sorted(self.truth(statement.test, names, path)):
                    returned, after = self.block(statement.body if truth else statement.orelse, dict(names), path)
                    if returned is None:
                        return None, None
                    found |= returned
                    if after is not None:
                        ways.append(after)
                if not ways:
                    return found, None
                names = {
                    n: frozenset().union(*(w[n] for w in ways)) if all(w.get(n) is not None for w in ways) else None
                    for n in {n for w in ways for n in w}
                }
                continue
            if any(isinstance(n, ast.Return) for n in _own(statement)):
                return None, None  # in a loop, a `try`, a `with` or a `match`
            names = self.assigned(statement, names, path)
        return found, names

    def assigned(self, statement: ast.stmt, names: dict[str, _Values], path: str) -> dict[str, _Values]:
        """The names after a statement that is no ``if``."""
        after = {**names, **dict.fromkeys(_bound_in(statement))}
        if isinstance(statement, ast.Assign) and len(statement.targets) == 1 and isinstance(statement.targets[0], ast.Name):
            after[statement.targets[0].id] = self.of(statement.value, names, path)
        elif isinstance(statement, ast.AnnAssign) and isinstance(statement.target, ast.Name) and statement.value is not None:
            after[statement.target.id] = self.of(statement.value, names, path)
        return after


def _binds(node: ast.AST) -> set[str]:
    """The names ``node`` itself binds."""
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return {node.name}
    if isinstance(node, (ast.Import, ast.ImportFrom)):
        return {a.asname or a.name.split(".")[0] for a in node.names}
    if isinstance(node, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)):
        return {node.name} if node.name else set()
    return {node.id} if isinstance(node, ast.Name) and not isinstance(node.ctx, ast.Load) else set()


def _tree(context: Context, path: str) -> ast.Module | None:
    if path not in context.trees:
        text = context.before(path)
        try:
            context.trees[path] = python_view.parse(text) if text is not None else None
        except (SyntaxError, ValueError, RecursionError):
            context.trees[path] = None
    return context.trees[path]


# --- a test -----------------------------------------------------------------------------------


def _claim(statement: ast.stmt) -> ast.expr | None:
    """What an assertion says, as an expression."""
    if isinstance(statement, ast.Assert):
        return statement.test
    call = statement.value if isinstance(statement, ast.Expr) else None
    if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Attribute) or not isinstance(call.func.value, ast.Name):
        return None
    if call.func.value.id != "self" or any(isinstance(a, ast.Starred) for a in call.args):
        return None
    name, given = call.func.attr, call.args
    if name in _COMPARED and len(given) >= 2:
        return ast.Compare(given[0], [_COMPARED[name]()], [given[1]])
    if name in _AGAINST_NONE and given:
        return ast.Compare(given[0], [_AGAINST_NONE[name]()], [ast.Constant(None)])
    if name == "assertTrue" and given:
        return given[0]
    return ast.UnaryOp(ast.Not(), given[0]) if name == "assertFalse" and given else None


def _claims(statement: ast.stmt) -> list[ast.expr]:
    """What an assertion says, each part of an ``and`` by itself: ``assert a and b`` is two."""
    claim = _claim(statement)
    pending, found = [claim] if claim is not None else [], []
    while pending:
        at = pending.pop(0)
        if isinstance(at, ast.BoolOp) and isinstance(at.op, ast.And):
            pending = [*at.values, *pending]
        elif isinstance(at, ast.UnaryOp) and isinstance(at.op, ast.Not) and isinstance(at.operand, ast.BoolOp) and isinstance(at.operand.op, ast.Or):
            pending = [*(ast.UnaryOp(ast.Not(), v) for v in at.operand.values), *pending]
        else:
            found.append(at)
    return found


class Expectations:
    """:class:`Expectation` of the tests of one run."""

    def __init__(self, context: Context) -> None:
        self.context = context
        #: path -> its text, that parsed, and its functions by line.
        self._files: dict[str, tuple[str, ast.Module | None, dict[int, ast.FunctionDef]]] = {}
        self._texts: dict[str, str] = {}
        self._bound: dict[int, tuple[ast.Module, dict[str, list[ast.AST]], set[str]]] = {}
        self._marks: dict[str, list[str]] = {}
        self._found: dict[tuple[str, int, str], Expectation] = {}

    def of(self, test: _Test, name: str) -> Expectation:
        key = (test.unit.file.path, test.unit.node.start_byte, name)
        if key not in self._found:
            self._found[key] = self._judge(test, name)
        return self._found[key]

    def _file(self, path: str) -> tuple[str, ast.Module | None, dict[int, ast.FunctionDef]]:
        if path not in self._files:
            source = self.context.reach.text_of(path) or ""
            try:
                tree = python_view.parse(source)
            except (SyntaxError, ValueError, RecursionError):
                tree = None
            functions: dict[int, ast.FunctionDef] = {}
            for node in ast.walk(tree) if tree is not None else ():
                if isinstance(node, ast.FunctionDef):
                    functions.setdefault(node.lineno, node)
            self._files[path] = source, tree, functions
        return self._files[path]

    def _judge(self, test: _Test, name: str) -> Expectation:
        path, context = test.unit.file.path, self.context
        result = Expectation()
        source, tree, functions = self._file(path)
        function = functions.get(test.test.node.start_point[0] + 1)
        if function is None or any(isinstance(n, (ast.Yield, ast.YieldFrom, ast.NamedExpr, ast.Global)) for n in ast.walk(function)):
            return result
        units = context.reach._may_run(test)
        if any(_SKIPS.search(patches._text(u.node)) for u in units) or _SKIPS.search(self._around(test)):
            return result
        kept, removed = (_Reading(context, name, value, (path, tree), self._bound) for value in (context.treatment, not context.treatment))
        names = dict.fromkeys(a.arg for a in [*function.args.posonlyargs, *function.args.args, *function.args.kwonlyargs])
        names |= dict.fromkeys(n for s in function.body for n in _bound_in(s))
        sides = [(kept, dict(names)), (removed, dict(names))]
        only = True
        for statement, simple in _straight(function.body):
            claims = _claims(statement)
            if not claims:
                only = only and simple and _is_quiet(statement, name) and (
                    _stores_accessor(statement, name) or removed.knows(statement, sides[1][1], path)
                )
                sides = [(r, r.assigned(statement, held, path)) for r, held in sides]
                continue
            for claim in claims:
                now, then = (r.truth(claim, held, path) for r, held in sides)
                if now == {False} and then == {True}:
                    result.fails = result.fails or ast.unparse(statement)[:120]
                    only = only and removed.knows(claim, sides[1][1], path)
                else:
                    only = False
        only = only and not _leaves_early(function.body) and all(ast.unparse(d).startswith("pytest.mark.") for d in function.decorator_list)
        result.modules = kept.modules | removed.modules
        if result.fails is None or self._replaced(kept.used | removed.used, units, source):
            return Expectation()
        result.only_removed = only
        return result

    def _around(self, test: _Test) -> str:
        """The marks a test gets from its class and its module."""
        root, node = test.unit.file.root, test.unit.node
        if test.unit.file.path not in self._marks:
            self._marks[test.unit.file.path] = [t for s in root.named_children if (t := patches._text(s)).startswith("pytestmark")]
        text = list(self._marks[test.unit.file.path])
        while node is not None:
            if node.type == "decorated_definition":
                text += [patches._text(c) for c in node.children if c.type == "decorator"]
            elif node.type == "class_definition":
                text += re.findall(r"^\s+pytestmark\b.*", patches._text(node), re.MULTILINE)
            node = node.parent
        return "\n".join(text)

    def _replaced(self, used: set[str], units: list, source: str) -> bool:
        """Whether the test support puts something in the place of what was read."""
        if not used:
            return False
        either = "|".join(re.escape(n) for n in used)
        spelled = re.compile(rf"""["'.](?:{either})["']|\.(?:{either})\s*=(?!=)|\.(?:{either})\s*\.\s*(?:return_value|side_effect)""")
        for unit in units:
            if unit.file.path not in self._texts:
                self._texts[unit.file.path] = unit.file.root.text.decode("utf-8", "replace")  # root-text-ok: the whole file, only searched
        return any(spelled.search(t) for t in [source, *(self._texts[p] for p in {u.file.path for u in units})])


def _straight(body: list[ast.stmt]) -> Iterator[tuple[ast.stmt, bool]]:
    """The statements that run for certain, each once, and whether it is a plain one: those
    of a ``try`` with no handler and of a ``with`` that lets a failure out are taken in."""
    for statement in body:
        if isinstance(statement, ast.Try) and not statement.handlers and not statement.orelse:
            yield from _straight(statement.body)
            yield from _straight(statement.finalbody)
        elif isinstance(statement, ast.With) and not any(
            re.search(r"raises|assertRaises|suppress|warns", ast.unparse(i.context_expr)) for i in statement.items
        ):
            # What it binds, and that it is no plain statement.
            yield ast.With(items=statement.items, body=[ast.Pass()]), False
            yield from _straight(statement.body)
        else:
            yield statement, not isinstance(statement, (ast.If, ast.For, ast.While, ast.Try, ast.With, ast.Match, ast.AsyncFor, ast.AsyncWith))
        if any(isinstance(n, (ast.Return, ast.Raise)) for n in _own(statement)):
            return


def _leaves_early(body: list[ast.stmt]) -> bool:
    return any(isinstance(n, (ast.Return, ast.Raise)) for s in body for n in _own(s))


def _is_place(target: ast.expr, name: str) -> bool:
    """Whether ``target`` is where something holds the accessor: ``views.has``, ``vars(views)["has"]``."""
    if isinstance(target, ast.Subscript):
        return _is_names(target.value) and isinstance(target.slice, ast.Constant) and target.slice.value == name
    return isinstance(target, ast.Attribute) and target.attr == name


def _puts(node: ast.AST, name: str) -> bool:
    """Whether ``node`` stores something under ``name``: ``self.pay = …``, ``setattr(self, "pay", …)``."""
    if isinstance(node, ast.Call):
        return isinstance(node.func, ast.Name) and node.func.id == "setattr" and len(node.args) == 3 and (
            isinstance(node.args[1], ast.Constant) and node.args[1].value == name
        )
    return isinstance(node, (ast.Attribute, ast.Subscript)) and not isinstance(node.ctx, ast.Load) and _is_place(node, name)


def _is_names(node: ast.expr) -> bool:
    return isinstance(node, ast.Attribute) and node.attr == "__dict__" or (
        isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "vars"
    )


def _targets(statement: ast.stmt) -> list[ast.expr]:
    if not isinstance(statement, (ast.Assign, ast.AnnAssign)):
        return []
    targets = statement.targets if isinstance(statement, ast.Assign) else [statement.target]
    return [p for t in targets for p in (t.elts if isinstance(t, (ast.Tuple, ast.List)) else [t])]


def _stores_accessor(statement: ast.stmt, name: str) -> bool:
    """Whether a statement only puts something in the accessor's place, or puts the real one back."""
    if isinstance(statement, ast.Delete):
        return all(_is_place(t, name) for t in statement.targets)
    call = statement.value if isinstance(statement, ast.Expr) else None
    if isinstance(call, ast.Call) and isinstance(call.func, ast.Name):
        return len(call.args) == {"setattr": 3, "delattr": 2}.get(call.func.id) and (
            isinstance(call.args[1], ast.Constant) and call.args[1].value == name
        )
    if isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute):
        return call.func.attr == "update" and _is_names(call.func.value) and not call.args and [k.arg for k in call.keywords] == [name]
    return any(_is_place(t, name) for t in _targets(statement))


def _is_quiet(statement: ast.stmt, name: str) -> bool:
    """Whether a statement of a test only prepares: it imports, stores a value, or puts
    something in the accessor's place."""
    if isinstance(statement, (ast.Import, ast.ImportFrom, ast.Pass)) or _stores_accessor(statement, name) and isinstance(statement, (ast.Expr, ast.Delete)):
        return True
    if isinstance(statement, ast.Expr):
        return isinstance(statement.value, ast.Constant)
    targets = _targets(statement)
    return bool(targets) and all(isinstance(t, ast.Name) or _is_place(t, name) for t in targets)
