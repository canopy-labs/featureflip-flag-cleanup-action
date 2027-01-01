"""Whether a class of the checkout may be built on a given one and hold another value.

``self.KEY`` in a method of ``T`` is ``T.KEY`` unless the object is of a class built on
``T`` whose ``KEY`` is another. Two classes with an attribute ``KEY`` are ordinary, so a
class counts only when it can have to do with ``T``. That is followed by name, through the
whole checkout and without asking what a name means where it is read, so it errs towards
yes:

* **down**: ``T``, and every name whose class (its header, or what its body
  takes from elsewhere), function that returns something, assignment or renaming import spells a name found so far. ``mid.py`` spelling ``T`` and
  ``leaf.py`` spelling only ``Mid``, ``mod.T``, a star import and ``T.__subclasses__()``
  all spell what they are built on;
* **up**: the other bases of those classes, and theirs: in ``class Leaf(Other, T)`` it is
  ``Other`` that gives ``Leaf`` its ``KEY``.

A class whose base names cannot follow (a call, a name of the function around it), one
made or filled in a call, and one in a file that does not parse always count.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass

from flag_cleanup import python_view
from flag_cleanup.cross_file_python_syntax import _ast_bound, _nfkc

_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
#: Calls in a class header that make a base of their own, or of the classes they are handed.
_KNOWN_CALLS = frozenset({"namedtuple", "NamedTuple", "TypedDict", "with_metaclass"})
#: Calls that put a class in a collection a base may be read from.
_FILLS = frozenset({"append", "add", "extend", "insert", "setdefault", "update"})
_DOTTED = re.compile(r"[\w.:]+")
#: Ways to give a class attributes that no class body binds.
_MAKES_A_CLASS = re.compile(
    r"\b(?:type\s*\([^()]*,|new_class\b|make_dataclass\b|parameterized_class\b|(?:locals|vars)\s*\(\s*\)|(?:exec|setattr)\s*\()"
)


def makes_a_class(text: str, name: str) -> bool:
    """Whether ``text`` makes or fills a class in a call and spells ``name`` as a string or
    a keyword, as that call would."""
    if _MAKES_A_CLASS.search(text) is None:
        return False
    word = re.escape(name)
    # A keyword follows a bracket or a comma; code in a string may be on any line of it.
    before = r"(?<![\w.])" if re.search(r"\bexec\b", text) else r"[(,][^\S\n]*(?:#[^\n]*)?\s*"
    return re.search(rf"[\"']{word}[\"']|{before}{word}\s*=(?!=)", text) is not None


@dataclass(frozen=True)
class _Link:
    """A statement giving ``names`` something it spells ``words`` for."""

    names: frozenset[str]
    words: frozenset[str]
    #: Those of them that may be the bases of one class.
    bases: frozenset[str] = frozenset()


@dataclass(frozen=True)
class _Giver:
    """A class whose body binds the attribute; ``words`` is ``None`` when it always counts."""

    name: str
    words: frozenset[str] | None


_ALWAYS = _Giver("", None)


class Family:
    """The classes of one checkout, by the names that lead from one to another."""

    def __init__(self, sources: Callable[[], list[tuple[str, str]]]) -> None:
        self._sources = sources
        self._links: dict[str, tuple[_Link, ...] | None] = {}
        self._givers: dict[str, dict[str, list[_Giver]]] = {}
        self._answers: dict[tuple[str, str, str], bool] = {}

    def forget(self) -> None:
        self._links, self._givers, self._answers = {}, {}, {}

    def overrides(self, owner: str, name: str, home: str) -> bool:
        """Whether a class of a file other than ``home`` may be built on ``home``'s class
        ``owner`` and give its attribute ``name`` a value."""
        key = (owner, name, home)
        if key not in self._answers:
            if name not in self._givers:
                self._givers[name] = {p: found for p, t in self._sources() if name in t and (found := _giving(t, name))}
            givers = [g for path, found in self._givers[name].items() if path != home for g in found]
            self._answers[key] = bool(givers) and (any(g.words is None for g in givers) or self._related(owner, givers))
        return self._answers[key]

    def _related(self, owner: str, givers: list[_Giver]) -> bool:
        below, beside = {owner}, set()
        for link in self._following(below, _spelling, lambda link: link.names if link.words & below else ()):
            if link is None:
                return True
            if link.words & below:
                beside |= link.bases
        beside -= below
        for link in self._following(beside, _binding, lambda link: link.words if link.names & beside else ()):
            if link is None:
                return True
        # Of the owner's own name alone, another file's class is another class.
        related = (below - {owner}) | beside
        return any(g.words & below or g.name in related for g in givers)

    def _following(
        self, names: set[str], pattern: Callable[[str], re.Pattern[str]], leads: Callable[[_Link], Iterable[str]]
    ) -> Iterator[_Link | None]:
        """Grow ``names`` by what ``leads`` finds in the files ``pattern`` finds one of them
        in, until nothing is new, then give every link of those files; ``None`` for a file
        that does not parse."""
        reached: dict[str, tuple[_Link, ...]] = {}
        asked: set[str] = set()
        while new := names - asked:
            asked |= new
            for name in new:
                spelled = pattern(re.escape(name))
                for path, text in self._sources():
                    if path in reached or name not in text or not spelled.search(text):
                        continue
                    if path not in self._links:
                        self._links[path] = _links(text)
                    links = self._links[path]
                    if links is None:
                        yield None
                        return
                    reached[path] = links
            grown = True
            while grown:
                before = len(names)
                for links in reached.values():
                    for link in links:
                        names.update(leads(link))
                grown = len(names) > before
        for links in reached.values():
            yield from links


def _spelling(name: str) -> re.Pattern[str]:
    return re.compile(rf"(?<!\w){name}(?!\w)")


def _binding(name: str) -> re.Pattern[str]:
    return re.compile(rf"\b(?:class|def|as)[\s\\]+{name}(?!\w)|(?<![\w.]){name}\s*(?:[:,)\]=]|\.\w+\s*[=(])")


def _parsed(text: str) -> ast.Module | None:
    try:
        return python_view.parse(text)
    except (SyntaxError, ValueError, RecursionError):
        return None


def _words(nodes: Iterable[ast.AST]) -> frozenset[str]:
    """Every name ``nodes`` spell, a dotted string's parts included."""
    found: set[str] = set()
    for root in nodes:
        for node in ast.walk(root):
            if isinstance(node, ast.Name):
                found.add(_nfkc(node.id))
            elif isinstance(node, ast.Attribute):
                found.add(_nfkc(node.attr))
            elif isinstance(node, ast.alias):
                found.add(_nfkc(node.name.rsplit(".", 1)[-1]))
            elif isinstance(node, ast.Constant) and isinstance(node.value, str) and _DOTTED.fullmatch(node.value):
                found.update(re.split(r"[.:]", node.value))
    return frozenset(found)


def _header(node: ast.ClassDef) -> list[ast.AST]:
    return [*node.bases, *(k.value for k in node.keywords), *node.decorator_list]


def _borrowed(node: ast.ClassDef) -> list[ast.AST]:
    """What the class body takes from elsewhere: ``test_home = T.test_home``."""
    return [n for n in node.body if not isinstance(n, (*_FUNCTIONS, ast.ClassDef))]


def _links(text: str) -> tuple[_Link, ...] | None:
    tree = _parsed(text)
    if tree is None:
        return None
    found: list[_Link] = []
    # What runs in a function is seen by others only through what the function returns.
    work: list[tuple[ast.AST, bool]] = [(tree, False)]
    while work:
        node, inside = work.pop()
        if isinstance(node, ast.ClassDef):
            bases = _words(_header(node))
            found.append(_Link(frozenset({_nfkc(node.name)}), bases | _words(_borrowed(node)), bases))
        elif isinstance(node, _FUNCTIONS):
            within = list(ast.walk(node))
            if any(isinstance(n, (ast.Yield, ast.YieldFrom)) or isinstance(n, ast.Return) and n.value is not None for n in within):
                found.append(_Link(frozenset({_nfkc(node.name)}), _words([node])))
            shared = {_nfkc(name) for n in within if isinstance(n, ast.Global) for name in n.names}
            if shared:
                found.append(_Link(frozenset(shared), _words([node])))
            inside = True
        elif isinstance(node, ast.ImportFrom):
            found.extend(
                _Link(frozenset({_nfkc(a.asname)}), frozenset({_nfkc(a.name)})) for a in node.names if a.asname not in (None, a.name)
            )
        elif not inside:
            found.extend(_given(node))
        work.extend((child, inside) for child in ast.iter_child_nodes(node))
    return tuple(found)


def _given(node: ast.AST) -> Iterator[_Link]:
    if isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign, ast.NamedExpr)):
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        names = _words(targets)
        # An export list puts classes side by side that have nothing to do with each other.
        if node.value is not None and "__all__" not in names:
            words = _words([node.value])
            yield _Link(names, words, words)
    elif isinstance(node, (ast.For, ast.comprehension)):
        yield _Link(_words([node.target]), _words([node.iter]))
    elif isinstance(node, ast.withitem) and node.optional_vars is not None:
        yield _Link(_words([node.optional_vars]), _words([node.context_expr]))
    elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in _FILLS:
        # `BASES.append(T)`
        yield _Link(_words([node.func.value]), _words([*node.args, *(k.value for k in node.keywords)]))


def _giving(text: str, name: str) -> list[_Giver]:
    """The classes of a file that give their ``name`` a value."""
    if makes_a_class(text, name):
        return [_ALWAYS]
    if not _spelling(re.escape(name)).search(text) or not re.search(r"\bclass\b", text):
        return []
    tree = _parsed(text)
    if tree is None:
        return [_ALWAYS]
    found: list[_Giver] = []
    work: list[tuple[ast.AST, tuple[ast.AST, ...]]] = [(tree, ())]
    while work:
        node, around = work.pop()
        if isinstance(node, ast.ClassDef) and _binds(node, name):
            local = {_nfkc(b) for f in around for n in ast.walk(f) if n is not f for b in _ast_bound(n)}  # identity: the node itself
            bases = _words(_header(node))
            unknown = bool(bases & local) or any(
                isinstance(n, ast.Call) and _callee(n) not in _KNOWN_CALLS for b in node.bases for n in ast.walk(b)
            )
            found.append(_Giver(_nfkc(node.name), None if unknown else bases | _words(_borrowed(node))))
        if isinstance(node, _FUNCTIONS):
            around = (*around, node)
        # No expression holds a class.
        work.extend((child, around) for child in ast.iter_child_nodes(node) if not isinstance(child, ast.expr))
    return found


def _callee(call: ast.Call) -> str:
    return call.func.id if isinstance(call.func, ast.Name) else call.func.attr if isinstance(call.func, ast.Attribute) else ""


def _binds(owner: ast.ClassDef, name: str) -> bool:
    """Whether the class body itself binds ``name``, an import of it included."""
    work: list[ast.AST] = list(owner.body)
    while work:
        node = work.pop()
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            if any(a.name == "*" or _nfkc(a.asname or a.name.split(".")[0]) == name for a in node.names):
                return True
        elif name in {_nfkc(n) for n in _ast_bound(node)}:
            return True
        if not isinstance(node, (*_FUNCTIONS, ast.ClassDef, ast.Lambda)):
            work.extend(ast.iter_child_nodes(node))
        elif not isinstance(node, ast.Lambda):
            work.extend(node.decorator_list)
    return False
