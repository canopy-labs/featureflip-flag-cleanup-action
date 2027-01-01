"""A value several tests share that gives the flag the removed value.

``const FLAGS_ON = { 'k': true }``, handed over by each test, pins the flag in
every test that reads it, exactly as if the object were written there. The run
empties the object (``rules/ts_entries.toml``), so a test expecting the removed
value fails, and nothing in the test itself says why.

:func:`readers` names those reads, each with the test it sits in.
:func:`flag_cleanup.ts_tests.choose_tests` deletes and lists such a test only
on proof; :func:`flag_cleanup.ts_branch_tests.decide` refuses over any other,
naming it. A title that says it holds in both states ("even when the flag is
off") is left alone, as it is with the object inline.

The value is shared when it sits, outside every test, in

* a ``const``/``let``/``var``'s initialiser, however deep or wrapped
  (``Object.freeze({…})``), but not inside a function there;
* an assignment to a plain name (``beforeEach(() => { flags = {…}; })``);
* what a same-file function returns, written as an object (``() => ({…})``);
* any of these reading another of them;
* a name imported from a file that exports one of them (:func:`exported`,
  resolved by the caller).

A read counts where the name still means that declaration, is not a type, and
is not spread before a pair that gives the flag a value again. It has to be of
the whole value or of the member holding the pin: ``STATES.off`` beside
``on: { 'k': true }`` is no read of it (:class:`Held` keeps where it sits).

Proof (:attr:`Read.sure`) needs more: the path from the name to the pin is
read off the code, and the name is given a value once and written to nowhere,
in no test either. :attr:`Read.alone` says that nothing sits beside the pin;
otherwise "the flag is on" can be about another flag, and the test's title has
to spell the key. Either way the title may speak of no other flag
(:func:`only_this_flag`).
"""

from __future__ import annotations

import os
import re
from bisect import bisect_right
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace

from tree_sitter import Node

from flag_cleanup import ts_tests
from flag_cleanup.ts_syntax import _parse, _walk

_FUNCTIONS = frozenset(
    {"arrow_function", "function_expression", "function", "function_declaration", "method_definition",
     "generator_function", "generator_function_declaration"}
)
_BLOCKS = frozenset({"program", "statement_block"})
#: What else gives a name a meaning of its own.
_BINDERS = _FUNCTIONS | {"for_in_statement", "for_statement", "catch_clause", "switch_body", "class"}
_READS = frozenset({"identifier", "shorthand_property_identifier"})
_TYPES = frozenset({"type_annotation", "type_query", "type_arguments", "type_parameters", "type_alias_declaration"})
#: What may stand between an object and the ``return`` (or arrow) handing it over.
_WRAPPERS = frozenset({"parenthesized_expression", "as_expression", "satisfies_expression", "object", "pair", "array",
                       "spread_element"})
#: What hands on the value inside it unchanged.
_SAME = frozenset({"parenthesized_expression", "as_expression", "satisfies_expression", "non_null_expression"})
#: The step of a path that calls the value so far.
CALL = "()"
#: A path longer than this is a value built from itself.
_DEEPEST = 8


@dataclass(frozen=True)
class Held:
    """Where in a value the pin sits: the members that lead to the object
    holding it, ``None`` when the code does not show them, and per object on
    the way (its own last) whether nothing sits beside it."""

    path: tuple[str, ...] | None = None
    alone: tuple[bool, ...] = ()
    sure: bool = True

    def under(self, step: str, alone: bool) -> Held:
        if self.path is None or len(self.path) >= _DEEPEST:
            return UNKNOWN
        return replace(self, path=(step, *self.path), alone=(alone, *self.alone))

    def beside(self) -> Held:
        """Merged into an object that sets something else."""
        return self if self.path is None else replace(self, alone=(False, *self.alone[1:]))


UNKNOWN = Held(sure=False)
#: What a file imports that holds the pin: each local name, and where in it.
Imported = Mapping[str, frozenset[Held]]


@dataclass(frozen=True)
class Read:
    """A read, inside ``test``, of the shared value ``name``."""

    node: Node
    name: str
    test: Node
    sure: bool
    alone: bool


def _bound(pattern: Node | None, data: bytes) -> set[str]:
    """The names a binding pattern declares; a default's value declares none."""
    names: set[str] = set()
    stack = [pattern] if pattern is not None else []
    while stack:
        node = stack.pop()
        if node.type in ("identifier", "shorthand_property_identifier_pattern"):
            names.add(ts_tests._text(node, data))
            continue
        part = {
            "assignment_pattern": "left", "object_assignment_pattern": "left", "required_parameter": "pattern",
            "optional_parameter": "pattern", "pair_pattern": "value",
        }.get(node.type)
        inner = node.child_by_field_name(part) if part is not None else None
        if inner is not None:
            stack.append(inner)
        elif node.type != "type_annotation":
            stack.extend(node.named_children)
    return names


class Scopes:
    """What each name of a file means where it is read."""

    def __init__(self, root: Node, data: bytes) -> None:
        self.root, self.data = root, data
        self._names: dict[int, frozenset[str]] = {}

    def names(self, scope: Node) -> frozenset[str]:
        """The names ``scope`` declares itself."""
        if scope.id not in self._names:
            self._names[scope.id] = frozenset(self._declared(scope))
        return self._names[scope.id]

    def _declared(self, scope: Node) -> set[str]:
        def field(name: str) -> set[str]:
            return _bound(scope.child_by_field_name(name), self.data)

        if scope.type in _FUNCTIONS:
            # A declaration's own name belongs to the block around it.
            own = field("name") if scope.type in ("function_expression", "function", "generator_function") else set()
            return field("parameters") | field("parameter") | own
        if scope.type == "class":
            return field("name")
        if scope.type == "catch_clause":
            return field("parameter")
        if scope.type == "for_in_statement":
            return field("left") if scope.child_by_field_name("kind") is not None else set()
        if scope.type == "for_statement":
            start = scope.child_by_field_name("initializer")
            return self._declaration(start) if start is not None else set()
        found: set[str] = set()
        for child in scope.named_children:
            if child.type in ("switch_case", "switch_default"):
                for inner in child.named_children:
                    found |= self._declaration(inner)
            found |= self._declaration(child)
        if scope.type == "program" or scope.parent is not None and scope.parent.type in _FUNCTIONS:
            # A `var` further in belongs to the whole function.
            stack = list(scope.named_children)
            while stack:
                node = stack.pop()
                if node.type == "variable_declaration":
                    found |= self._declaration(node)
                if node.type not in _FUNCTIONS:
                    stack.extend(node.named_children)
        return found

    def _declaration(self, node: Node) -> set[str]:
        if node.type == "export_statement":
            node = node.child_by_field_name("declaration") or node
        if node.type in ("lexical_declaration", "variable_declaration"):
            return set().union(*(_bound(d.child_by_field_name("name"), self.data) for d in node.named_children))
        if node.type in ("function_declaration", "generator_function_declaration", "class_declaration"):
            name = node.child_by_field_name("name")
            return {ts_tests._text(name, self.data)} if name is not None else set()
        return set()

    def home(self, name: str, at: Node) -> Node | None:
        """What gives ``name`` its meaning at ``at``: the block declaring it,
        or the function, loop or ``catch`` binding it; ``None`` for a name the
        file does not declare."""
        up = at.parent
        while up is not None:
            if (up.type in _BLOCKS or up.type in _BINDERS) and name in self.names(up):
                return up
            up = up.parent
        return None

    def block(self, name: str, at: Node) -> int:
        """:meth:`home` by id, the file's for a name it does not declare."""
        home = self.home(name, at)
        return home.id if home is not None else self.root.id

    def count(self, name: str, block: int, writes: dict[str, list[Node]]) -> int:
        """How many of ``writes`` (:func:`_writes`) are to the ``name`` of ``block``."""
        return sum(self.block(name, node) == block for node in writes.get(name, ()))


def _scope(node: Node) -> Node:
    """The block (or file) ``node`` is declared in."""
    up = node.parent
    while up is not None and up.type not in _BLOCKS and up.type not in ("for_statement", "switch_body"):
        up = up.parent
    return up if up is not None else node


def _only(node: Node, holder: Node) -> bool:
    """``node`` is all ``holder``, an object, holds."""
    return all(child == node or child.type == "comment" for child in holder.named_children)


def _carrier(node: Node, held: Held, scopes: Scopes) -> tuple[str, Node, Held] | None:
    """``(name, block declaring it, where the pin sits)`` of the shared value
    that ``node``, holding the pin at ``held``, is part of."""
    data = scopes.data
    child, up = node, node.parent
    direct = True  # nothing but wrappers so far: what a function returns
    if node.type == "shorthand_property_identifier" and up is not None and up.type == "object":
        held = held.under(ts_tests._text(node, data), _only(node, up))
    while up is not None:
        if up.type == "variable_declarator":
            target = up.child_by_field_name("name")
            if target is None or target.type != "identifier" or child == target:
                return None
            return ts_tests._text(target, data), _scope(up), held
        if up.type == "assignment_expression":
            target = up.child_by_field_name("left")
            if target is None or target.type != "identifier" or child == target:
                return None
            name = ts_tests._text(target, data)
            home = scopes.home(name, up)
            return (name, home, held) if home is not None and home.type in _BLOCKS else None
        if up.type in _FUNCTIONS:
            returned = up.type == "arrow_function" and child == up.child_by_field_name("body")
            return _function(up, held, data) if direct and returned else None
        if up.type == "return_statement":
            function = up.parent
            while function is not None and function.type not in _FUNCTIONS:
                function = function.parent
            if not direct or function is None:
                return None
            body = function.child_by_field_name("body")
            if up.parent != body or sum(n.type == "return_statement" for n in _walk(body)) != 1:
                held = UNKNOWN
            return _function(function, held, data)
        if up.type in _BLOCKS:
            return None
        if up.type == "pair" and up.parent is not None:
            key = up.child_by_field_name("key")
            step = ts_tests._key_text(key, data) if key is not None and key != child else None
            held = held.under(step, _only(up, up.parent)) if step is not None else UNKNOWN
        elif up.type == "spread_element" and up.parent is not None and up.parent.type == "object":
            held = held if _only(up, up.parent) else held.beside()
        elif up.type == "arguments":
            callee = up.parent.child_by_field_name("function") if up.parent is not None else None
            if callee is None or ts_tests._text(callee, data) not in ("Object.freeze", "Object.seal"):
                held = UNKNOWN
        elif up.type not in _SAME and up.type not in ("object", "call_expression"):
            held = UNKNOWN
        direct = direct and up.type in _WRAPPERS
        child, up = up, up.parent
    return None


def _function(function: Node, held: Held, data: bytes) -> tuple[str, Node, Held] | None:
    """The function, declared under a plain name, that returns the value."""
    held = held.under(CALL, True) if not _async(function) else UNKNOWN
    holder = function if function.type == "function_declaration" else function.parent
    if holder is None or holder.type not in ("function_declaration", "variable_declarator"):
        return None
    name = holder.child_by_field_name("name")
    if name is None or name.type != "identifier":
        return None
    return ts_tests._text(name, data), _scope(holder), held


def _async(function: Node) -> bool:
    return any(child.type == "async" for child in function.children)


def _reached(read: Node, data: bytes) -> tuple[Node, list[str | None]]:
    """The whole expression ``read`` starts, and the steps it takes from it
    (``None`` for a computed one): ``STATES.on`` and ``["on"]``."""
    node, steps = read, []
    if read.type == "shorthand_property_identifier":
        return node, steps
    while (up := node.parent) is not None:
        if up.type == "member_expression" and up.child_by_field_name("object") == node:
            steps.append(ts_tests._text(up.child_by_field_name("property"), data))
        elif up.type == "subscript_expression" and up.child_by_field_name("object") == node:
            steps.append(ts_tests._literal_text(up.child_by_field_name("index"), data))
        elif up.type == "call_expression" and up.child_by_field_name("function") == node:
            steps.append(CALL)
        elif up.type not in _SAME:
            break
        node = up
    return node, steps


def _taken(held: Held, end: Node, steps: list[str | None], data: bytes, flag_key: str) -> Held | None:
    """What the expression ``end``, ``steps`` into a value holding the pin at
    ``held``, holds of it; ``None`` when the pin sits elsewhere in the value."""
    if held.path is None:
        return held
    for at, step in enumerate(steps):
        inner = at < len(held.path)
        if inner and step == held.path[at]:
            continue
        called = at + 1 < len(steps) and steps[at + 1] == CALL
        # A computed member, a method, the flag's own value: not shown.
        if step in (None, CALL) or called or (held.path[at] == CALL if inner else step == flag_key):
            return UNKNOWN
        return None
    held = replace(held, path=held.path[len(steps):], alone=held.alone[len(steps):])
    # `const { user } = FIXTURE` takes the members it names.
    up = end.parent
    pattern = up.child_by_field_name("name") if up is not None and up.type == "variable_declarator" else None
    if pattern is None or pattern.type != "object_pattern" or held.path[:1] == (CALL,):
        return held
    wanted = held.path[0] if held.path else flag_key
    for part in pattern.named_children:
        if part.type == "comment":
            continue
        key = part.child_by_field_name("key") or part.child_by_field_name("left") or part
        name = (
            ts_tests._text(key, data) if key.type == "shorthand_property_identifier_pattern"
            else ts_tests._key_text(key, data)
        )
        if name is None or name == wanted:
            return held if held.path else UNKNOWN
    return None


def _written_again(end: Node, data: bytes, flag_key: str) -> bool:
    """``{ ...FLAGS, 'k': x }``: the spread's value for the flag never lands."""
    spread = end.parent
    if spread is None or spread.type != "spread_element":
        return False
    after = spread.next_named_sibling
    while after is not None:
        if ts_tests._sets_key(after, data, flag_key):
            return True
        after = after.next_named_sibling
    return False


def _handed(held: Held, end: Node, data: bytes) -> Held:
    """``held`` as the test hands it over: spread beside other keys, or merged
    by ``Object.assign``."""
    up = end.parent
    if up is not None and up.type == "spread_element" and up.parent is not None and up.parent.type == "object":
        return held if _only(up, up.parent) else held.beside()
    if up is not None and up.type == "arguments" and up.parent is not None:
        callee = up.parent.child_by_field_name("function")
        if callee is not None and ts_tests._text(callee, data) == "Object.assign":
            return UNKNOWN
    return held


def _typed(node: Node) -> bool:
    up = node.parent
    while up is not None and up.type not in _BLOCKS:
        if up.type in _TYPES:
            return True
        up = up.parent
    return False


class _Tests:
    """The tests of a file, and the innermost one around a node."""

    def __init__(self, tests: list[Node]) -> None:
        self.tests = tests  # in source order
        self.starts = [test.start_byte for test in tests]
        self.outer: list[int] = []
        for at, test in enumerate(tests):
            self.outer.append(self._around(at - 1, test))

    def _around(self, at: int, node: Node) -> int:
        while at >= 0 and not ts_tests._contains(self.tests[at], node):
            at = self.outer[at]
        return at

    def around(self, node: Node) -> Node | None:
        at = self._around(bisect_right(self.starts, node.start_byte) - 1, node)
        return self.tests[at] if at >= 0 else None


def _writes(nodes: list[Node], data: bytes) -> dict[str, list[Node]]:
    """Where each name is given a value or written to, anywhere in the file."""
    found: dict[str, list[Node]] = {}
    for node in nodes:
        target: Node | None = None
        if node.type == "variable_declarator":
            target = node.child_by_field_name("name") if node.child_by_field_name("value") is not None else None
        elif node.type in ("assignment_expression", "augmented_assignment_expression"):
            target = node.child_by_field_name("left")
        elif node.type == "for_in_statement" and node.child_by_field_name("kind") is None:
            target = node.child_by_field_name("left")
        elif node.type == "function_declaration":
            target = node.child_by_field_name("name")
        elif node.type == "unary_expression" and node.children[0].type == "delete":
            target = node.child_by_field_name("argument")
        elif node.type == "call_expression":
            callee, arguments = node.child_by_field_name("function"), node.child_by_field_name("arguments")
            if callee is not None and arguments is not None and arguments.named_children and ts_tests._text(
                callee, data
            ) in ("Object.assign", "Object.defineProperty"):
                target = arguments.named_children[0]
        if target is None:
            continue
        while target.type in ("member_expression", "subscript_expression", *_SAME):
            target = target.child_by_field_name("object") or target.named_children[0]
        for name in _bound(target, data):
            found.setdefault(name, []).append(node)
    return found


def _shared(
    root: Node, data: bytes, flag_key: str, untreated: str, imported: Mapping[str, Iterable[Held]], tests: list[Node]
) -> tuple[dict[tuple[str, int], set[Held]], list[Read]]:
    """The shared values, by name and declaring block, with where each holds
    the pin, and every read of one inside a test."""
    nodes = list(_walk(root))
    scopes, inside = Scopes(root, data), _Tests(tests)
    found: dict[tuple[str, int], set[Held]] = {}
    queue: list[tuple[str, int, Held]] = []

    def add(name: str, block: int, held: Held) -> None:
        kept = found.setdefault((name, block), set())
        if held not in kept:
            kept.add(held)
            queue.append((name, block, held))

    def carry(node: Node, held: Held) -> None:
        carrier = _carrier(node, held, scopes)
        if carrier is not None:
            add(carrier[0], carrier[1].id, carrier[2])

    for name, holds in imported.items():
        for held in holds:
            add(name, root.id, held)
    for node in nodes:
        if ts_tests._pins(node, data, flag_key, untreated) and node.parent is not None and inside.around(node) is None:
            carry(node.parent, Held((), (_only(node, node.parent),)))
    if not queue:
        return found, []
    # What a name means is worked out for the names that turn out to matter.
    named: dict[str, list[Node]] = {}
    for node in nodes:
        if node.type in _READS:
            named.setdefault(ts_tests._text(node, data), []).append(node)
    homes: dict[str, list[tuple[Node, int]]] = {}
    writes = _writes(nodes, data)
    reads: dict[int, Read] = {}
    while queue:
        name, block, held = queue.pop()
        once = scopes.count(name, block, writes) <= (0 if name in imported and block == root.id else 1)
        if name not in homes:
            homes[name] = [
                (node, scopes.block(name, node)) for node in named.get(name, ())
                if not _declares(node) and not _typed(node)
            ]
        for node, home in homes[name]:
            if home != block:
                continue
            end, steps = _reached(node, data)
            taken = _taken(held, end, steps, data, flag_key)
            if taken is None or not taken.path and _written_again(end, data, flag_key):
                continue
            if not once:
                taken = replace(taken, sure=False)
            test = inside.around(node)
            if test is None:
                carry(end, taken)
                continue
            taken = _handed(taken, end, data)
            read = Read(
                node, name, test, taken.sure and taken.path is not None and CALL not in taken.path, all(taken.alone)
            )
            known = reads.get(node.id)
            # Two pins in what it reads: it is as uncertain as the less certain.
            reads[node.id] = read if known is None else replace(
                read, sure=read.sure and known.sure, alone=read.alone and known.alone
            )
    return found, sorted(reads.values(), key=lambda read: read.node.start_byte)


def _declares(node: Node) -> bool:
    """``node`` is the name being declared, assigned or imported, not a read."""
    up = node.parent
    if up is None:
        return False
    if up.type in ("variable_declarator", "function_declaration") and up.child_by_field_name("name") == node:
        return True
    if up.type == "assignment_expression" and up.child_by_field_name("left") == node:
        return True
    return up.type in ("import_specifier", "import_clause", "export_specifier")


_NOUNS = r"(?:flags?|features?|toggles?|gates?)"
#: What a title may still say once its clauses about this flag are out: no
#: flag, nothing in a state ("the light is on"; "on the page" is none), and no
#: name spelled like a key (``other-flag``, ``OTHER_FLAG``, ``otherFlag``).
_ANOTHER = re.compile(
    rf"\b(?i:{_NOUNS}|off|enabled|disabled|(?:is|are|=|:|to)\s*(?:true|false))\b"
    r"|\b(?i:on)\b(?!\s+(?i:the|a|an|this|its|each|every|all)\b)"
    rf"|\w[-_.]\w|\b[a-z][a-z0-9]*[A-Z]|[a-z0-9](?:Flags?|Features?|Toggles?|Gates?)\b"
)


def only_this_flag(title: str, flag_key: str) -> bool:
    """Whether every word of ``title`` about a flag, or about something being
    on or off, is about this one: named by its key, or as "the flag" with no
    word before it but the key's own. "The sidebar flag", ``other-flag``, a
    second condition after "and", and whatever is not recognised are not."""
    key = rf"(?<![\w.-]){re.escape(flag_key)}(?![\w-]|\.\w)"
    own = "|".join(map(re.escape, sorted(ts_tests._key_words(flag_key), key=len, reverse=True)) or "(?!)")
    word = rf"(?:(?:feature|{own})[\s-]+)*"
    subject = rf"(?:(?:the|a|this)\s+)?(?:{word}{_NOUNS}|(?:feature\s+)?(?:{_NOUNS}\s+)?{key}(?:\s+(?:feature\s+)?{_NOUNS})?)"
    being = r"(?:is|are|was|were|being|gets|stays|remains|has|been|still|turned|switched|set|to)"
    state = r"(?:not\s+enabled|on|off|enabled|disabled|true|false|dark)"
    clause = re.compile(
        rf"(?:^\s*|[(\[:;,]\s*|\b(?:when|whenever|if|while|once|with)\s+)"
        rf"(?:{subject}(?:\s+{being}){{0,3}}\s+{state}|(?:(?:the|a|an)\s+)?(?:enabled|disabled)\s+{subject})"
        r"(?![\w-])(?!\s*,?\s*(?:and|or|but|nor|plus|with|without|while|when|if)\b)",
        re.IGNORECASE,
    )
    rest, clauses = clause.subn(" ; ", title)
    return clauses > 0 and not _ANOTHER.search(rest)


def proves(read: Read, title: str, flag_key: str, untreated: str) -> bool:
    """Whether the test of ``read``, titled ``title``, is about the removed
    state alone: its title says so, and of no other flag."""
    patterns = ts_tests.pin_title_patterns(flag_key, untreated, generic=read.alone)
    return (
        read.sure and ts_tests.title_verdict(title, *patterns) == ts_tests.DELETE
        and only_this_flag(title, flag_key)
    )


_SPECIFIER = re.compile(
    r"""\b(?:from|import|require(?:\.resolve)?)\s*\(?\s*(?:/\*(?:[^*]|\*(?!/))*\*/\s*)*(['"`])([^'"`\n$]+)\1|(['"`])([^'"`\n$]*/[^'"`\n$]*)\3""",
    re.DOTALL,
)
#: A module loaded by a path put together at run time, or by a pattern: what
#: stands before the first part not written out.
_COMPUTED = re.compile(
    r"""(?:\brequire\.context|\bimport\.meta\.glob\w*)\s*\(\s*\[?\s*['"`]?([^'"`\n$*]*)"""
    r"""|(?<![.\w])(?:import|require)\s*\(\s*(?:/\*(?:[^*]|\*(?!/))*\*/\s*)*(?:`([^`$]*)\$|(['"])([^'"\n]*)\3\s*\+|(?=[A-Za-z_(]))""",
    re.DOTALL,
)


def reads_module(source: str, path: str, target: str) -> bool:
    """Whether the file ``source`` at ``path`` loads the module ``target``, in
    any spelling, or loads one this cannot tell from it (an alias ending in
    its name, a path put together at run time)."""
    here, bare = os.path.dirname(path), re.sub(r"\.[cm]?[jt]sx?$", "", target)
    names = {bare, os.path.dirname(bare)} if os.path.basename(bare) == "index" else {bare}
    for match in _SPECIFIER.finditer(source):
        specifier = re.sub(r"\.[cm]?[jt]sx?$", "", (match[2] or match[4]).rstrip("/"))
        if specifier.startswith("."):
            if os.path.normpath(os.path.join(here, specifier)) in names:
                return True
        elif specifier.rsplit("/", 1)[-1] in {os.path.basename(name) for name in names}:
            return True
    for match in _COMPUTED.finditer(source):
        start = next((part for part in (match[1], match[2], match[4]) if part), "")
        folder = os.path.normpath(os.path.join(here, start.rsplit("/", 1)[0])) if start.startswith(".") else ""
        if not folder or bare.startswith(folder.rstrip("/") + "/"):
            return True
    return False


def readers(
    root: Node, data: bytes, flag_key: str, untreated: str, imported: Mapping[str, Iterable[Held]] | None = None
) -> list[Read]:
    """Every read, inside a test, of a value declared outside every test that
    gives ``flag_key`` the ``untreated`` literal."""
    # A cheap way out: most files give the flag no value at all.
    if not imported and not any(ts_tests._pins(node, data, flag_key, untreated) for node in _walk(root)):
        return []
    tests = [
        node for node, callee, _title in ts_tests._titled_tests(root, data, parametrised=True)
        if "describe" not in callee.split(".")[0]
    ]
    return _shared(root, data, flag_key, untreated, imported or {}, tests)[1]


def exported(source: str, language: str, flag_key: str, untreated: str) -> dict[str, frozenset[Held]]:
    """The names ``source`` exports that hold the removed value, and where."""
    data = source.encode("utf-8")
    root = _parse(source, language)
    found, _reads = _shared(root, data, flag_key, untreated, {}, [])
    top = {name: frozenset(holds) for (name, block), holds in found.items() if block == root.id}
    if top:
        scopes, writes = Scopes(root, data), _writes(list(_walk(root)), data)
        for name in top:
            if scopes.count(name, root.id, writes) > 1:
                top[name] = frozenset(replace(held, sure=False) for held in top[name])
    names: dict[str, frozenset[Held]] = {}
    for node in root.named_children if top else ():
        if node.type != "export_statement" or node.child_by_field_name("source") is not None:
            continue
        declaration = node.child_by_field_name("declaration")
        if declaration is not None:
            names |= {name: top[name] for name in top if _binds_in(declaration, name, data)}
        for spec in _walk(node):
            if spec.type == "export_specifier":
                name = ts_tests._text(spec.child_by_field_name("name"), data)
                alias = spec.child_by_field_name("alias")
                if name in top:
                    names[ts_tests._text(alias, data) if alias is not None else name] = top[name]
    return names


def _binds_in(declaration: Node, name: str, data: bytes) -> bool:
    holders = declaration.named_children if declaration.type != "function_declaration" else [declaration]
    return any(
        target is not None and ts_tests._text(target, data) == name
        for target in (holder.child_by_field_name("name") for holder in holders)
    )


def only_pins(source: str, language: str, flag_key: str, values: Iterable[str]) -> bool:
    """Whether every mention of ``flag_key`` in the code of ``source`` is the
    key of a pin to one of ``values`` itself, and so is every use of a constant such a pin is keyed
    by: nothing there names the flag for another purpose, such as a table of
    labels with the same key."""
    data = source.encode("utf-8")
    nodes = list(_walk(_parse(source, language)))
    values = tuple(values)
    keys, constants = set(), set()
    for node in nodes:
        if any(ts_tests._pins(node, data, flag_key, value) for value in values):
            key = node.child_by_field_name("key")
            keys |= {inner.id for inner in _walk(key)}
            constants |= {ts_tests._text(inner, data) for inner in _walk(key) if inner.type == "identifier"}
    mention = re.compile(rf"(?<![A-Za-z0-9_-]){re.escape(flag_key)}(?![A-Za-z0-9_-])")
    for node in nodes:
        if node.id in keys:
            continue
        if node.type in ("string", "template_string", "jsx_text", "property_identifier", "regex",
                         "shorthand_property_identifier") and mention.search(ts_tests._text(node, data)):
            return False
        if node.type in ("identifier", "shorthand_property_identifier") and ts_tests._text(node, data) in constants:
            if node.parent is None or node.parent.type != "import_specifier":
                return False
    return True


def imports(source: str, language: str) -> list[tuple[str, str, str]]:
    """``(specifier, imported name, local name)`` of every relative import."""
    data = source.encode("utf-8")
    found = []
    for node in _parse(source, language).named_children:
        origin = node.child_by_field_name("source") if node.type == "import_statement" else None
        specifier = ts_tests._literal_text(origin, data) if origin is not None else None
        if specifier is None or not specifier.startswith("."):
            continue
        for spec in _walk(node):
            if spec.type == "import_specifier":
                name = ts_tests._text(spec.child_by_field_name("name"), data)
                alias = spec.child_by_field_name("alias")
                found.append((specifier, name, ts_tests._text(alias, data) if alias is not None else name))
    return found
