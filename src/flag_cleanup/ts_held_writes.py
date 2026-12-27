"""Writes, in the reading file, to the object a TypeScript or JavaScript flag
read goes through.

``infos.isOn('k')`` folds unless something in the repository says ``isOn`` may
be async, and nothing there can say so of code outside the repository:

    const infos = useInfos()
    Object.assign(infos, remote.client())   // its isOn asks a server
    if (infos.isOn('k')) …

:func:`written` finds the places where the file itself visibly replaces the
member, whatever the type of ``infos``: an assignment to the member or to a
computed one, ``delete``, the ``Object``/``Reflect`` writers, a second
assignment of the name, a merge the name is bound to, and a direct ``eval``
that sees the name. A path (``ax.features.isOn``) is judged at each of its
steps, and a name bound to the same object by a plain ``const y = x`` counts as
the object. Where the write stands does not matter: before or after the read.

Handing the object on (an argument, a JSX prop, ``return``) and calling another
of its methods are not writes: either could replace the member, and is trusted
not to. Nor is the write that first gives the file's object what is read
(``let x; x = useInfos()``, ``app.flags = createFlags()``, ``const flags = {};
flags.isOn = …``): that defines it. Not followed: ``this``, the file's own
``exports``, a copy (``{ ...infos }``), and a name destructured from the object.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Iterator

from tree_sitter import Node

from flag_cleanup import ts_async_reads as reads
from flag_cleanup import ts_scope, ts_syntax

_NAMES = frozenset({"identifier", "shorthand_property_identifier", "shorthand_property_identifier_pattern"})
_MEMBERS = frozenset({"member_expression", "subscript_expression"})
_PATTERNS = frozenset({"array_pattern", "object_pattern", "rest_pattern", "array", "object", "spread_element"})
_ASSIGNMENTS = frozenset({"assignment_expression", "augmented_assignment_expression"})
_LOGICAL = frozenset({"&&", "||", "??"})
#: What each writer does to its first argument: merges its other arguments
#: into it, sets the member its second argument names, defines those its second
#: argument lists, or replaces whatever it inherits.
_WRITERS = {
    "Object.assign": "merge",
    "Object.defineProperty": "key",
    "Object.defineProperties": "map",
    "Object.setPrototypeOf": "all",
    "Reflect.set": "key",
    "Reflect.defineProperty": "key",
    "Reflect.deleteProperty": "key",
    "Reflect.setPrototypeOf": "all",
}
#: The writers whose value is the object they were handed.
_RETURN_TARGET = frozenset(
    {"Object.assign", "Object.defineProperty", "Object.defineProperties", "Object.setPrototypeOf"}
)
_STEPS = 256


@dataclass(frozen=True)
class _Name:
    """One binding: the name and the scope it is visible in."""

    name: str
    start: int
    end: int


@dataclass
class _File:
    root: Node
    mentions: dict[str, list[Node]] = field(default_factory=dict)
    evals: list[Node] = field(default_factory=list)
    #: ``name -> [(scope start, scope end, declaring node)]``.
    declared: dict[str, list[tuple[int, int, Node]]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for node in ts_syntax._walk(self.root):
            if node.type in _NAMES:
                self.mentions.setdefault(reads._text(node), []).append(node)
            elif node.type == "call_expression":
                callee = node.child_by_field_name("function")
                if callee is not None and callee.type == "identifier" and reads._text(callee) == "eval":
                    self.evals.append(node)

    def declarations(self, name: str) -> list[tuple[int, int, Node]]:
        if name not in self.declared:
            found = []
            for bound in ts_scope.bindings(self.root, name):
                scope = reads._binding_scope(bound, self.root)
                if scope is not None and scope.type == "export_statement":
                    scope = scope.parent
                if scope is not None:
                    found.append((scope.start_byte, scope.end_byte, bound))
            self.declared[name] = found
        return self.declared[name]

    def binding(self, use: Node) -> _Name:
        """The binding ``use`` means: the one with the innermost scope around
        it, else the file's own (a global, an ambient declaration)."""
        name = reads._text(use)
        around = [(s, e) for s, e, _ in self.declarations(name) if s <= use.start_byte and use.end_byte <= e]
        start, end = max(around, key=lambda span: (span[0], -span[1]), default=(self.root.start_byte, self.root.end_byte))
        return _Name(name, start, end)

    def binders(self, bound: _Name) -> list[Node]:
        return [node for s, e, node in self.declarations(bound.name) if (s, e) == (bound.start, bound.end)]

    def uses(self, bound: _Name) -> Iterator[Node]:
        """Every mention of the binding but where it is declared."""
        binders = {n.id for n in self.binders(bound)}
        for node in self.mentions.get(bound.name, ()):
            if bound.start <= node.start_byte and node.end_byte <= bound.end and node.id not in binders:
                if self.binding(node) == bound:
                    yield node


def _peeled(node: Node | None) -> Node | None:
    while node is not None and node.type in reads._SEE_THROUGH:
        node = reads._unwrap_once(node)
    return node


def _key(access: Node) -> str | None:
    """The member ``x.k`` or ``x['k']`` names; ``None`` for a computed one."""
    if access.type == "member_expression":
        prop = access.child_by_field_name("property")
        return None if prop is None else reads._text(prop)
    return reads._static_key(access.child_by_field_name("index"))


def _target(node: Node) -> bool:
    """Whether ``node`` is written: assigned, updated, deleted, or filled by a
    destructuring pattern or a ``for … in/of`` head. A pattern's default and a
    pair's key are read."""
    while (parent := node.parent) is not None:
        kind = parent.type
        if kind in ("assignment_pattern", "object_assignment_pattern"):
            if parent.child_by_field_name("left") != node:
                return False
        elif kind in ("pair", "pair_pattern"):
            if parent.child_by_field_name("value") != node:
                return False
        elif kind not in _PATTERNS and kind not in reads._SEE_THROUGH:
            break
        node = parent
    if parent is None:
        return False
    if kind in _ASSIGNMENTS or kind == "for_in_statement":
        return parent.child_by_field_name("left") == node
    return kind == "update_expression" or kind == "unary_expression" and any(c.type == "delete" for c in parent.children)


def _arms(node: Node) -> list[Node] | None:
    """The operands whose value ``node`` may be, when it is a ternary, ``&&``,
    ``||``, ``??`` or a sequence."""
    if node.type == "ternary_expression":
        found = [node.child_by_field_name("consequence"), node.child_by_field_name("alternative")]
    elif node.type == "binary_expression" and reads._text(node.child_by_field_name("operator") or node) in _LOGICAL:
        found = [node.child_by_field_name("left"), node.child_by_field_name("right")]
    elif node.type == "sequence_expression":
        found = [c for c in node.named_children if c.type != "comment"][-1:]
    else:
        return None
    return [n for n in found if n is not None]


def _nothing(node: Node | None) -> bool:
    return node is None or node.type in ("null", "undefined") or node.type == "identifier" and reads._text(node) == "undefined"


def _writer(call: Node) -> tuple[str, list[Node]] | None:
    """The :data:`_WRITERS` name ``call`` calls, and its arguments."""
    callee, arguments = call.child_by_field_name("function"), call.child_by_field_name("arguments")
    if callee is None or arguments is None or callee.type not in _MEMBERS:
        return None
    name = reads._callee_name(callee)
    for whole in ("globalThis.", "window.", "global.", "self."):
        name = name.removeprefix(whole)
    return (name, [c for c in arguments.named_children if c.type != "comment"]) if name in _WRITERS else None


#: How a layer of a merged object bears on a member: it sets it, or it may.
_SETS, _MAY = "sets", "may"


def _layers(node: Node | None, member: str) -> list[tuple[str, Node]]:
    """What ``node``, merged into an object, puts there under ``member``, first
    to last: nothing for a literal that names only other members."""
    node = _peeled(node)
    if node is None or _nothing(node) or node.type in reads._PRIMITIVE_NODES:
        return []
    if node.type == "object":
        found: list[tuple[str, Node]] = []
        for entry in node.named_children:
            if entry.type == "spread_element":
                found += _layers(entry.named_children[0] if entry.named_children else None, member)
            elif entry.type in ("pair", "method_definition", "shorthand_property_identifier"):
                key = entry.child_by_field_name("key") or entry.child_by_field_name("name") or entry
                name = reads._static_key(key)
                if name is None:
                    found.append((_MAY, entry))
                elif name == member:
                    found.append((_SETS, entry.child_by_field_name("value") or entry))
        return found
    arms = _arms(node)
    if arms is not None:
        if reads._text(node.child_by_field_name("operator") or node) == "&&":
            arms = arms[1:]  # `...(c && { a: 1 })`: a falsy `c` puts nothing there
        return [(_MAY, node)] if any(_layers(arm, member) for arm in arms) else []
    return [(_MAY, node)]


def _harmless(kind: str, arguments: list[Node], member: str) -> bool:
    """Whether a writer handed the object first provably sets other members only."""
    if kind == "key":
        name = reads._static_key(arguments[1]) if len(arguments) > 1 else None
        return name is not None and name not in (member, "__proto__")
    return kind in ("merge", "map") and not any(_layers(a, member) for a in arguments[1:])


class _Search:
    def __init__(self, file: _File, imports: bool) -> None:
        self.file = file
        #: Whether an object an import or a ``require`` binds is judged.
        self.imports = imports
        self.todo: list[tuple[_Name, tuple[str, ...], bool]] = []
        self.seen: set[tuple[_Name, tuple[str, ...], bool]] = set()
        self.found: tuple[Node, str] | None = None
        #: The plain stores met by the scan at hand: ``(step, x.a, value)``.
        self.stores: list[tuple[int, Node, Node]] = []

    def hold(self, use: Node, path: tuple[str, ...], source: bool) -> None:
        """``use`` names an object the member is ``path`` of. ``source``: the
        read's object comes from this name, so what the name is bound to counts."""
        bound = self.file.binding(use)
        if not self.imports and any(ts_scope._in_import(b) for b in self.file.binders(bound)):
            return
        item = (bound, path, source)
        if item not in self.seen:
            self.seen.add(item)
            self.todo.append(item)

    def say(self, node: Node, how: str) -> None:
        if self.found is None:
            self.found = (node, how)

    def run(self) -> tuple[Node, str] | None:
        steps = 0
        while self.todo and self.found is None and steps < _STEPS:
            steps += 1
            self.scan(*self.todo.pop())
        return self.found

    def origin(self, node: Node | None, path: tuple[str, ...]) -> None:
        """Follows the expression the object comes from back to its names, and
        judges a merge met on the way."""
        node = _peeled(node)
        if node is None:
            return
        arms = _arms(node)
        if arms is not None:
            for arm in arms:
                self.origin(arm, path)
        elif node.type == "assignment_expression":
            self.origin(node.child_by_field_name("right"), path)
        elif node.type == "identifier":
            self.hold(node, path, True)
        elif node.type in _MEMBERS:
            key = _key(node)
            if key is not None:
                self.origin(node.child_by_field_name("object"), (key, *path))
        elif node.type == "object":
            self.merged(node, _layers(node, path[0]), path)
        elif node.type == "call_expression" and (call := _writer(node)) is not None and call[1]:
            name, arguments = call
            if name == "Object.assign":
                self.merged(node, [layer for a in arguments for layer in _layers(a, path[0])], path)
            elif name in _RETURN_TARGET and not _harmless(_WRITERS[name], arguments, path[0]):
                self.say(node, f"`{name}` is called on it")
            if name in _RETURN_TARGET and arguments[0].type != "object":
                self.origin(arguments[0], path)

    def merged(self, node: Node, layers: list[tuple[str, Node]], path: tuple[str, ...]) -> None:
        last = max((i for i, (how, _) in enumerate(layers) if how == _SETS), default=-1)
        if len(layers) - last - 1 >= (1 if last >= 0 else 2):
            self.say(node, "it is merged from several objects")
        elif last >= 0 and len(path) > 1:
            self.origin(layers[last][1], path[1:])

    def scan(self, bound: _Name, path: tuple[str, ...], source: bool) -> None:
        assigned: list[tuple[Node, Node | None]] = []
        self.stores: list[tuple[int, Node, Node]] = []
        for use in self.file.uses(bound):
            if _target(use):
                assigned.append(self.assignment(use))
            else:
                self.climb(use, path)
        if not source:
            for _, access, _ in self.stores:
                self.say(access, "a member of it is replaced")
            return
        for call in self.file.evals:
            if bound.start <= call.start_byte and call.end_byte <= bound.end:
                self.say(call, "`eval` can change it")
        held = [self.initializer(b) for b in self.file.binders(bound)]
        for _, value in held:
            self.origin(value, path)
        # `let x; x = useInfos()`, and `let x = null` filled later, declare it.
        # So does the first write of a name the file does not declare.
        room = 1 if all(empty for empty, _ in held) else 0
        for node, value in assigned:
            if value is not None and _nothing(_peeled(value)):
                continue
            if room == 0:
                self.say(node, "it is assigned again")
                return
            room -= 1
            self.origin(value, path)
            held.append((False, value))
        self.stored(self.stores, [value for _, value in held], path)

    def stored(self, stores: list[tuple[int, Node, Node]], values: list[Node | None], path: tuple[str, ...]) -> None:
        """Judges the plain ``x.a = value`` stores, each at the step of ``path``
        it writes. A step's only store defines it, unless the file shows it had
        a value; the read member's does only when the file shows it had none."""
        for step in {step for step, _, _ in stores}:
            here = [(access, value) for at, access, value in stores if at == step]
            last = step == len(path) - 1
            known = step == 0 and bool(values) and all(v is not None and _peeled(v).type == "object" for v in values)
            had = step == 0 and any(_layers(v, path[0]) for v in values if v is not None and _peeled(v).type == "object")
            if len(here) > 1 or had or last and not known:
                self.say(here[-1][0], "a member of it is replaced")
            elif not last:
                self.origin(here[0][1], path[step + 1 :])

    @staticmethod
    def initializer(binder: Node) -> tuple[bool, Node | None]:
        """``(declared without a value, its value)``."""
        parent = binder.parent
        if parent is None or parent.type != "variable_declarator" or parent.child_by_field_name("name") != binder:
            return False, None
        value = parent.child_by_field_name("value")
        return _nothing(_peeled(value)), value

    @staticmethod
    def assignment(use: Node) -> tuple[Node, Node | None]:
        """``(the assigned name, the value)`` of a plain ``x = value``."""
        node = use
        while node.parent is not None and node.parent.type in reads._SEE_THROUGH:
            node = node.parent
        parent = node.parent
        plain = parent is not None and parent.type in _ASSIGNMENTS
        return use, parent.child_by_field_name("right") if plain else None

    def climb(self, node: Node, path: tuple[str, ...]) -> None:
        """Judges one mention of the object: ``node`` is it, and the member is
        ``path`` of it."""
        depth = len(path)
        while (parent := node.parent) is not None:
            kind = parent.type
            if kind in reads._SEE_THROUGH or (arms := _arms(parent)) is not None and node in arms:
                pass
            elif kind in _MEMBERS and parent.child_by_field_name("object") == node:
                key = _key(parent)
                if key not in (None, path[0], "__proto__"):
                    return
                store = parent
                while store.parent is not None and store.parent.type in reads._SEE_THROUGH:
                    store = store.parent
                if key == path[0] and store.parent is not None and store.parent.type == "assignment_expression" and (
                    store.parent.child_by_field_name("left") == store
                ):
                    value = store.parent.child_by_field_name("right")
                    if value is not None and not _nothing(_peeled(value)):
                        self.stores.append((depth - len(path), parent, value))
                    return
                if _target(parent):
                    self.say(parent, "a member of it is replaced")
                    return
                if key != "__proto__":
                    path = path[1:]
                if not path:
                    return
            elif kind == "arguments":
                call = parent.parent
                written = _writer(call) if call is not None and call.type == "call_expression" else None
                if written is None or written[1][0] != node:
                    return
                name, arguments = written
                if not _harmless(_WRITERS[name], arguments, path[0]):
                    self.say(call, f"`{name}` is called on it")
                    return
                if name not in _RETURN_TARGET:
                    return
                node = call
                continue
            elif kind == "variable_declarator" and parent.child_by_field_name("value") == node:
                name_node = parent.child_by_field_name("name")
                if name_node is not None and name_node.type == "identifier":
                    self.hold(name_node, path, False)
                return
            elif kind == "assignment_expression" and parent.child_by_field_name("right") == node:
                left = _peeled(parent.child_by_field_name("left"))
                if left is not None and left.type == "identifier":
                    self.hold(left, path, False)
            else:
                return
            node = parent


def written(callee: Node, files: dict[int, _File], imports: bool = True) -> tuple[int, str, str] | None:
    """``(line, what the file writes to, how)`` when the file of the member read
    ``callee`` (``infos.isOn``, ``ax.features.isOn``) writes to the object it
    reads from, else ``None``. ``files`` keeps what is learned of each tree;
    ``imports`` says whether an imported object is judged."""
    if callee.type not in _MEMBERS or (member := _key(callee)) is None:
        return None
    root = callee
    while root.parent is not None:
        root = root.parent
    # Keyed by the root node's id, which the kept `_File` holds alive.
    file = files.get(root.id) or files.setdefault(root.id, _File(root))
    receiver = callee.child_by_field_name("object")
    own = _peeled(receiver)
    if own is not None and reads._text(own) in ("exports", "module.exports") and not file.declarations(
        "exports" if own.type == "identifier" else "module"
    ):
        return None  # the file's own exports: what its other passes judge
    search = _Search(file, imports)
    search.origin(receiver, (member,))
    found = search.run()
    if found is None or receiver is None:
        return None
    return found[0].start_point[0] + 1, reads._text(receiver), found[1]
