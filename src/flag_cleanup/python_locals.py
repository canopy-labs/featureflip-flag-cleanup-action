"""What a function-local Python name handed to an accessor may hold.

The key proof asks whether a NAME handed in the key's place holds the flag's key, and
answers by name across the repository: ``value`` holds it when any file binds a ``value``
to the key. A name that a function binds for itself cannot be that binding. When the name
read at the call resolves, by Python's own scoping, to a parameter or local of an enclosing
function, lambda or comprehension, what it may hold is what ITS bindings there hand it: the
right side of an assignment, the iterable of a loop, the context of a ``with``, a
parameter's default. Those expressions' names (and any string spelling the key) are asked
instead of the name itself, and a name among them that is itself such a local is asked
through its own bindings in turn.

Closed by construction: the walk below handles each binding form Python's ``ast`` has
(assignment, annotated and augmented assignment, ``for`` and comprehension targets,
``with`` targets, parameters), and every other one it meets (``global``, ``nonlocal``, a
walrus, an import, ``except … as``, ``del``, a ``match`` capture, a ``def`` or ``class``
name, a type parameter, or a store it does not place) marks the name UNJUDGED for the
whole file, where the old question stands. So does a binding of the name at module or
class level anywhere in the file (a constant the key-constant rules may fold), a ``*``
import, and a name the call reads from module level. A file with a carriage return no line
feed follows is not judged at all (its lines are numbered differently here and by the
grammar the calls are found with), and a read is judged only when the name found at its
place is the name the caller reads there.

What this gives up, knowingly: a parameter is judged by its default only, never by what
its callers hand it. Such a call was never folded (its key is no literal or constant at
the call), so it stays a read of the flag in the code, as a positional ``check(KEY)``
always did.
"""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass, field

_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
_COMPREHENSIONS = (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)
_LONE_CR = re.compile(r"\r(?!\n)")


@dataclass
class _Scope:
    kind: str  # "module", "class" or "function" (a lambda and a comprehension included)
    parent: "_Scope | None"
    #: name -> the expression each binding here hands it (None: a parameter without a
    #: default, an annotation without a value)
    bindings: dict[str, list[ast.expr | None]] = field(default_factory=dict)


@dataclass(frozen=True)
class Held:
    """What a local name may hold: ``spells`` when one of its bindings spells the key in a
    string, and the names (identifiers and attribute names) its bindings' expressions read."""

    spells: bool
    names: tuple[str, ...]


#: Nodes no name is in: constants, operators, `Load`/`Store`/`Del`.
_LEAVES = (ast.Constant, ast.expr_context, ast.operator, ast.unaryop, ast.cmpop, ast.boolop)
_LEAF: dict[type, bool] = {}


def children(node: ast.AST) -> list[ast.AST]:
    """``ast.iter_child_nodes`` without :data:`_LEAVES`, most of a tree's nodes: the walks
    over whole files spent most of their time on those."""
    found: list[ast.AST] = []
    for field in node._fields:
        value = getattr(node, field, None)
        for item in value if type(value) is list else (value,):  # identity: a type
            kind = type(item)
            leaf = _LEAF.get(kind)
            if leaf is None:
                leaf = _LEAF[kind] = not isinstance(item, ast.AST) or isinstance(item, _LEAVES)
            if not leaf:
                found.append(item)
    return found


class Locals:
    """The local names of one module, as Python scopes them."""

    def __init__(self, text: str) -> None:
        self._tree = ast.parse(text)
        #: (line, byte column) of each name read -> (name, the scope it is read in)
        self._reads: dict[tuple[int, int], tuple[str, _Scope]] = {}
        self._unjudged: set[str] = set()
        self._star = False
        self._scopes: list[_Scope] = []
        module = self._scope("module", None)
        for statement in self._tree.body:
            self._visit(statement, module)
        #: names bound in a form the walk does not place, wherever that is
        self._unplaced = frozenset(self._unjudged)
        for scope in self._scopes:
            if scope.kind != "function":
                self._unjudged.update(scope.bindings)

    def held(self, line: int, column: int, key: str, name: str | None = None) -> Held | None:
        """What the name read at ``line`` (1-based) and ``column`` (a byte offset) may hold,
        or None when it is not a function-local name this can judge. ``name``, when given,
        is the name the caller reads there: a read of another name is not judged.

        A name a binding's value reads that is itself a function-local name this can judge
        is asked through ITS bindings in turn (``keys = [KEY]; for k in keys: has(k)``)."""
        found = self._reads.get((line, column))
        if found is None or self._star or (name is not None and found[0] != name):
            return None
        scope = self._binding_scope(*found)
        if scope is None:
            return None
        names: list[str] = []
        # A worklist, not recursion: a chain of locals each bound from the last is as deep
        # as the function is long.
        work = [(found[0], scope)]
        seen = {(found[0], id(scope))}

        def expand(node: ast.Name) -> bool | None:
            read = self._reads.get((node.lineno, node.col_offset))
            if read is None or read[0] != node.id:
                return None
            inner = self._binding_scope(*read)
            if inner is None:
                return None
            if (node.id, id(inner)) not in seen:
                seen.add((node.id, id(inner)))
                work.append((node.id, inner))  # its bindings are asked in turn
            return False

        spells = False
        try:
            while work:
                spells = self._bindings_spell(*work.pop(), key, names, expand) or spells
        except RecursionError:
            return Held(True, ())  # an expression nested past the interpreter's limit: it may
        return Held(spells, tuple(dict.fromkeys(names)))

    def _binding_scope(self, name: str, scope: _Scope) -> _Scope | None:
        """The function scope whose binding a read of ``name`` in ``scope`` resolves to, or
        None when the name is unjudged or read from module level or the builtins."""
        if name in self._unjudged:
            return None
        current: _Scope | None = scope
        while current is not None and current.kind != "module":
            # A class body's names are not in scope in the functions inside it (and none
            # of this name's is anywhere here: a class-level binding leaves it unjudged).
            if current.kind == "function" and name in current.bindings:
                return current
            current = current.parent
        return None

    def _bindings_spell(self, name: str, scope: _Scope, key: str, names: list[str], expand) -> bool:
        spells = False
        for value in scope.bindings[name]:
            if value is not None:
                spells = _value_names(value, key, names, expand) or spells
        return spells

    # What :mod:`flag_cleanup.python_key_reach` asks.

    @property
    def tree(self) -> ast.Module:
        return self._tree

    def values_of(self, node: ast.Name) -> list[ast.expr] | None:
        """The values the name read at ``node`` is bound to in the function it is local to,
        or None when it is no such local, or one bound in a form the walk does not place.
        A module- or class-level binding of the name, or a ``*`` import, is hidden there."""
        read = self._reads.get((node.lineno, node.col_offset))
        if read is None or read[0] != node.id or node.id in self._unplaced:
            return None
        if read[1].kind != "function" and node.id in read[1].bindings:
            return None  # read in the class body, or the module, that binds it
        scope: _Scope | None = read[1]
        while scope is not None and not (scope.kind == "function" and node.id in scope.bindings):
            scope = scope.parent
        return None if scope is None else [v for v in scope.bindings[node.id] if v is not None]

    def shared_bindings(self) -> dict[str, list[ast.expr]]:
        """Name -> the values bound to it at module or class level, or, for a name scoping
        cannot judge, anywhere."""
        found: dict[str, list[ast.expr]] = {}
        for scope in self._scopes:
            for name, values in scope.bindings.items():
                if scope.kind != "function" or name in self._unplaced:
                    found.setdefault(name, []).extend(v for v in values if v is not None)
        return found

    def every_binding(self) -> list[tuple[str, ast.expr]]:
        """Each binding of a name to a value, in any scope."""
        return [(n, v) for scope in self._scopes for n, vs in scope.bindings.items() for v in vs if v is not None]

    # The walk.

    def _scope(self, kind: str, parent: _Scope | None) -> _Scope:
        scope = _Scope(kind, parent)
        self._scopes.append(scope)
        return scope

    def _bind(self, scope: _Scope, name: str, value: ast.expr | None) -> None:
        scope.bindings.setdefault(name, []).append(value)

    def _target(self, target: ast.expr, value: ast.expr | None, scope: _Scope) -> None:
        """Bind the names an assignment-like target binds, each handed ``value`` whole."""
        if isinstance(target, ast.Name):
            self._bind(scope, target.id, value)
        elif isinstance(target, (ast.Tuple, ast.List)):
            for element in target.elts:
                self._target(element, value, scope)
        elif isinstance(target, ast.Starred):
            self._target(target.value, value, scope)
        else:
            self._visit(target, scope)  # `a.b = …`, `a[i] = …`: reads, no name bound

    def _arguments(self, arguments: ast.arguments, scope: _Scope) -> None:
        positional = [*arguments.posonlyargs, *arguments.args]
        defaults: list[ast.expr | None] = [None] * (len(positional) - len(arguments.defaults)) + list(arguments.defaults)
        for argument, default in zip(positional, defaults):
            self._bind(scope, argument.arg, default)
        for argument, default in zip(arguments.kwonlyargs, arguments.kw_defaults):
            self._bind(scope, argument.arg, default)
        for argument in (arguments.vararg, arguments.kwarg):
            if argument is not None:
                self._bind(scope, argument.arg, None)

    def _outer_parts(self, arguments: ast.arguments, scope: _Scope) -> None:
        """A function's defaults and annotations are evaluated where it is defined."""
        for default in [*arguments.defaults, *arguments.kw_defaults]:
            if default is not None:
                self._visit(default, scope)
        for argument in [*arguments.posonlyargs, *arguments.args, *arguments.kwonlyargs, arguments.vararg, arguments.kwarg]:
            if argument is not None and argument.annotation is not None:
                self._visit(argument.annotation, scope)

    def _type_parameters(self, node: ast.AST) -> None:
        for parameter in getattr(node, "type_params", ()) or ():
            self._unjudged.add(parameter.name)

    def _visit(self, node: ast.AST, scope: _Scope) -> None:
        if isinstance(node, _FUNCTIONS):
            for decorator in node.decorator_list:
                self._visit(decorator, scope)
            self._outer_parts(node.args, scope)
            if node.returns is not None:
                self._visit(node.returns, scope)
            self._type_parameters(node)
            self._unjudged.add(node.name)
            inner = self._scope("function", scope)
            self._arguments(node.args, inner)
            for statement in node.body:
                self._visit(statement, inner)
        elif isinstance(node, ast.Lambda):
            self._outer_parts(node.args, scope)
            inner = self._scope("function", scope)
            self._arguments(node.args, inner)
            self._visit(node.body, inner)
        elif isinstance(node, ast.ClassDef):
            for part in [*node.decorator_list, *node.bases, *(k.value for k in node.keywords)]:
                self._visit(part, scope)
            self._type_parameters(node)
            self._unjudged.add(node.name)
            inner = self._scope("class", scope)
            for statement in node.body:
                self._visit(statement, inner)
        elif isinstance(node, _COMPREHENSIONS):
            generators = node.generators
            # The first iterable is evaluated in the enclosing scope.
            self._visit(generators[0].iter, scope)
            inner = self._scope("function", scope)
            for index, generator in enumerate(generators):
                if index:
                    self._visit(generator.iter, inner)
                self._target(generator.target, generator.iter, inner)
                for condition in generator.ifs:
                    self._visit(condition, inner)
            for part in ((node.key, node.value) if isinstance(node, ast.DictComp) else (node.elt,)):
                self._visit(part, inner)
        elif isinstance(node, ast.Assign):
            self._visit(node.value, scope)
            for target in node.targets:
                self._target(target, node.value, scope)
        elif isinstance(node, (ast.AnnAssign, ast.AugAssign)):
            if node.value is not None:
                self._visit(node.value, scope)
            if isinstance(node, ast.AnnAssign):
                self._visit(node.annotation, scope)
            self._target(node.target, node.value, scope)
        elif isinstance(node, (ast.For, ast.AsyncFor)):
            self._visit(node.iter, scope)
            self._target(node.target, node.iter, scope)
            for statement in [*node.body, *node.orelse]:
                self._visit(statement, scope)
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            for item in node.items:
                self._visit(item.context_expr, scope)
                if item.optional_vars is not None:
                    self._target(item.optional_vars, item.context_expr, scope)
            for statement in node.body:
                self._visit(statement, scope)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                if alias.name == "*":
                    self._star = True
                else:
                    self._unjudged.add(alias.asname or alias.name.split(".")[0])
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            self._unjudged.update(node.names)
        elif isinstance(node, ast.Name):
            if isinstance(node.ctx, ast.Load):
                self._reads[(node.lineno, node.col_offset)] = (node.id, scope)
            else:
                self._unjudged.add(node.id)  # a store or `del` no form above placed
        else:
            if isinstance(node, ast.NamedExpr):
                # Binds in the enclosing function even from inside a comprehension.
                self._unjudged.add(node.target.id)
                self._visit(node.value, scope)
                return
            if isinstance(node, ast.ExceptHandler) and node.name:
                self._unjudged.add(node.name)
            if isinstance(node, (ast.MatchAs, ast.MatchStar)) and node.name:
                self._unjudged.add(node.name)
            if isinstance(node, ast.MatchMapping) and node.rest:
                self._unjudged.add(node.rest)
            if isinstance(node, ast.TypeAlias):
                self._type_parameters(node)
            for child in children(node):
                self._visit(child, scope)


def _value_names(node: ast.AST, key: str, names: list[str], expand=None) -> bool:
    """Collect into ``names`` the names whose value ``node`` may evaluate to or be built
    from, and say whether a string in it spells ``key``. As the by-name question reads a
    binding (``k = a.b.c`` binds ``k`` to ``c``): an attribute is its member, never its
    object; a call is its arguments and, for a method, its receiver's value, never the
    callee's name (``request.GET.get(name)`` gives ``GET`` and ``name``); everything else
    (a tuple, an operator, a conditional, a subscript, an f-string) is all of its parts.
    ``expand``, when given, answers for a name it can judge itself (None: it cannot)."""
    if isinstance(node, ast.Name):
        inner = expand(node) if expand is not None else None
        if inner is not None:
            return inner
        names.append(node.id)
        return False
    if isinstance(node, ast.Attribute):
        names.append(node.attr)
        return False
    if isinstance(node, ast.Constant):
        return isinstance(node.value, str) and key in node.value
    spells = False
    if isinstance(node, ast.Call):
        parts: list[ast.AST] = [*node.args, *(k.value for k in node.keywords)]
        if isinstance(node.func, ast.Attribute):
            parts.append(node.func.value)
        elif not isinstance(node.func, ast.Name):
            parts.append(node.func)  # `make()(x)`, `fs[0](x)`: what the callee is built from
    else:
        parts = list(ast.iter_child_nodes(node))
    for part in parts:
        spells = _value_names(part, key, names, expand) or spells
    return spells


class Lazy:
    """:func:`locals_of`, parsed only when a name is first asked about: most calls hand a
    literal key, and their files are never parsed a second time."""

    def __init__(self, path: str, text: str) -> None:
        self._path, self._text = path, text
        self._built = False
        self._locals: Locals | None = None

    def held(self, line: int, column: int, key: str, name: str | None = None) -> Held | None:
        if not self._built:
            self._locals, self._built = locals_of(self._path, self._text), True
        return self._locals.held(line, column, key, name) if self._locals is not None else None


def locals_of(path: str, text: str, keep: bool = True) -> Locals | None:
    """The module's :class:`Locals`, kept for the run per file content (unless ``keep`` is
    off); None when the
    standard library's parser rejects it (the old question then stands), or when the text
    holds a carriage return no line feed follows: ``ast`` ends a line there and the
    tree-sitter grammar the calls are found with does not, so their line numbers differ."""
    from flag_cleanup import source_index

    if _LONE_CR.search(text):
        return None

    memo = source_index.run_memo("python_locals.locals_of")
    cached = memo.get(path) if memo is not None else None
    if cached is not None and cached[0] == text:
        return cached[1]
    try:
        found: Locals | None = Locals(text)
    except (SyntaxError, ValueError, RecursionError):
        found = None
    if memo is not None and keep:
        memo[path] = (text, found)
    return found
