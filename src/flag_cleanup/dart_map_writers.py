"""Where a Dart repository itself writes the REMOVED value for an enum entry.

``isEnabled(F.pane)`` answering ``_m[F.pane]`` is the flag's value while what
fills the map arrives at run time. A value this repository's own code writes
for the entry is not, and when it is the one being removed, folding the read
changes the program. So an entry read through a map is refused when production
code visibly pairs it with the removed literal, wherever that is written:

- a map literal's ``F.pane: false``, a ``MapEntry(F.pane, false)``, an index
  write ``m[F.pane] = false``, ``putIfAbsent``/``update`` with a closure
  answering it, ``Map.fromIterable(s)``;
- any other call handed both (``s.put(F.pane, false)``), unless it runs only
  when a user acts on a widget (``onTap:``).

The entry counts under every name it can be told by: ``(F.pane)``, ``.pane``,
a constant or variable set to it, ``F.values.first``, ``byName``, and the
variable of a loop or closure over ``F.values``.

Which map the accessor reads is not asked: an unrelated ``{F.pane: false}``
refuses too, unless its values are not ``bool``. The reverse is the known
limit, by design: a removed value that is not a literal beside the entry (a
parameter, a constant, a helper's answer, an inverted copy) is not seen.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from tree_sitter import Node

from flag_cleanup import dart_entry_accessors as dea

_named = dea._named
_text = dea._text
_IDENTIFIER = re.compile(r"[A-Za-z_$][\w$]*")
_SPACE = re.compile(r"\s+|/\*.*?\*/", re.DOTALL)
_INDEXED = ("unconditional_assignable_selector", "conditional_assignable_selector")
_NAMES = ("identifier", "type_identifier")
#: Map methods whose second argument is a closure answering the stored value.
_STORES_AN_ANSWER = frozenset({"putIfAbsent", "update"})
#: Values no ``Map<F, bool>`` literal holds beside a bool.
_NOT_BOOL = frozenset({
    "string_literal", "decimal_integer_literal", "decimal_floating_point_literal", "list_literal", "set_or_map_literal",
})
_GESTURE = re.compile(r"on[A-Z]")


@dataclass(frozen=True)
class _Alias:
    """A constant or variable set to the entry. ``holder`` is the type
    declaring it; a local one counts only inside ``scope`` of ``path``."""

    name: str
    holder: str | None
    path: str = ""
    scope: tuple[int, int] = (0, 0)


def sites(ctx: dea._Context, entry: dea.Entry, removed: str) -> list[tuple[str, bytes, Node]]:
    """``(path, source, node)`` of every place production code writes
    ``removed`` (``"true"``/``"false"``) for ``entry``."""
    return _Writers(ctx, entry, removed).found()


class _Writers:
    def __init__(self, ctx: dea._Context, entry: dea.Entry, removed: str) -> None:
        self.ctx = ctx
        self.entry = entry
        self.removed = removed
        self.kept = "false" if removed == "true" else "true"
        self.aliases: set[_Alias] = set()
        owner = re.escape(entry.owner)
        self.all_entries = re.compile(rf"(?<![\w$]){owner}\.values(?![\w$])")
        self.this_entry = re.compile(rf"(?<![\w$]){owner}\.{re.escape(entry.name)}(?![\w$])")
        self.path = ""

    def found(self) -> list[tuple[str, bytes, Node]]:
        texts = dea._texts(self.ctx) or []
        self.find_aliases(texts)
        words = {self.entry.name, *(a.name for a in self.aliases)}
        spelled = re.compile(
            rb"(?<![\w$])(?:" + b"|".join(sorted(re.escape(w.encode()) for w in words))
            + rb"|" + re.escape(self.entry.owner.encode()) + rb"\s*\.\s*values)(?![\w$])"
        )
        result = []
        for path, data in texts:
            if (b"true" in data or b"false" in data) and spelled.search(data) and self.is_production(path):
                self.path = path
                result += [(path, data, n) for n in dea._walk(dea._parse(self.ctx, path, data)) if self.writes(n)]
        return result

    def is_production(self, path: str) -> bool:
        return not dea._is_test_file(self.ctx, path)

    # -- the entry under another name --------------------------------------

    def find_aliases(self, texts: list[tuple[str, bytes]]) -> None:
        """Constants and variables initialized to the entry, then to those."""
        pending = {self.entry.name}
        seen: set[str] = set()
        while pending - seen:
            word = sorted(pending - seen)[0]
            seen.add(word)
            assigned = re.compile(rb"=[\s(]*(?:[\w$]+\s*\.\s*)*\.?\s*" + re.escape(word.encode()) + rb"[\s)]*[;,]")
            for path, data in texts:
                if not assigned.search(data) or not self.is_production(path):
                    continue
                self.path = path
                for node in dea._walk(dea._parse(self.ctx, path, data)):
                    if node.type not in (
                        "static_final_declaration", "initialized_identifier", "initialized_variable_definition",
                    ):
                        continue
                    before, value = _around(node, "=")
                    names = [n for n in before if n.type == "identifier"]
                    if names and self.is_entry(value):
                        pending.add(_text(names[-1]))
                        self.aliases.add(self.alias(node, _text(names[-1])))

    def alias(self, node: Node, name: str) -> _Alias:
        reachable, holder = dea._holder_of(node)
        if reachable:
            return _Alias(name, None if holder is None else dea._name_of(holder))
        block = node.parent
        while block.parent is not None and block.type not in ("block", "function_body"):
            block = block.parent
        return _Alias(name, None, self.path, (block.start_byte, block.end_byte))

    def is_entry(self, nodes: list[Node]) -> bool:
        """Whether an expression may be this very entry."""
        nodes = _unwrapped(nodes)
        if not nodes:
            return False
        text = _SPACE.sub("", "".join(_text(n) for n in nodes)).rstrip("!")
        every = self.all_entries.search(text)
        if every is not None and every.start() in (0, text.find(".") + 1):
            named = re.fullmatch(r"\.byName\((['\"])([\w$]+)\1\)", text[every.end():])
            return text[every.end():] != "" and (named is None or named.group(2) == self.entry.name)
        names = text.split(".")
        if not all(_IDENTIFIER.fullmatch(n) for n in names[1:]) or not _IDENTIFIER.fullmatch(names[0] or "x"):
            return False
        *before, name = names
        holder = before[-1] if before else self.inside(nodes[0])
        if holder == "":
            holder = self.entry.owner  # `.pane`, where the context is the enum
        if holder == self.entry.owner and name == self.entry.name:
            return True
        if any(self.names(a, holder, name, nodes[0], bool(before)) for a in self.aliases):
            return True
        return not before and self.looped(nodes[0], name)

    def names(self, alias: _Alias, holder: str | None, name: str, node: Node, qualified: bool) -> bool:
        if alias.name != name:
            return False
        if alias.path:
            return not qualified and alias.path == self.path and alias.scope[0] <= node.start_byte < alias.scope[1]
        return alias.holder == holder if alias.holder is not None else True

    @staticmethod
    def inside(node: Node) -> str | None:
        """The type whose static members a bare name at ``node`` can mean."""
        current = node.parent
        while current is not None:
            if current.type in dea._BODIES and current.parent is not None:
                return dea._name_of(current.parent)
            current = current.parent
        return None

    def looped(self, node: Node, name: str) -> bool:
        """Whether ``name`` is the variable of a loop, or the parameter of a
        closure, that runs over entries holding this one."""
        child, current = node, node.parent
        while current is not None:
            if current.type in ("for_element", "for_statement"):
                parts = next((c for c in current.children if c.type == "for_loop_parts"), None)
                variable, over = ([], []) if parts is None else _around(parts, "in")
                if parts is not None and parts.id != child.id and name in {_text(n) for n in variable}:
                    return self.holds(over)
            if current.type == "function_expression":
                formals = next((c for c in current.children if c.type == "formal_parameter_list"), None)
                if formals is not None and name in {_text(n) for n in dea._walk(formals) if n.type == "identifier"}:
                    return self.holds(_receiver(current))
            child, current = current, current.parent
        return False

    def holds(self, nodes: list[Node]) -> bool:
        """Whether a list of entries may hold this one."""
        text = _SPACE.sub("", "".join(_text(n) for n in nodes))
        return bool(self.all_entries.search(text) or self.this_entry.search(text))

    # -- the removed value beside it ---------------------------------------

    def is_removed(self, nodes: list[Node]) -> bool:
        """Whether an expression is visibly the removed literal, or may answer
        it by a branch of its own."""
        nodes = _unwrapped(nodes)
        if len(nodes) != 1:
            return False
        node = nodes[0]
        if node.type == "unary_expression":
            return _text(node).replace(" ", "") == f"!{self.kept}"
        if node.type == "conditional_expression":
            _condition, branches = _around(node, "?")
            return any(b.type == self.removed for b in branches)
        return node.type == self.removed

    def answers_removed(self, nodes: list[Node]) -> bool:
        """Whether a closure's body answers the removed literal."""
        if len(nodes) != 1 or nodes[0].type != "function_expression":
            return False
        body = nodes[0].named_children[-1]
        if body.children and body.children[0].type == "=>":
            return self.is_removed(_named(body))
        return any(n.type == "return_statement" and self.is_removed(_named(n)) for n in dea._walk(body))

    def writes(self, node: Node) -> bool:
        if node.type == "pair":
            key, value = _around(node, ":")
            return self.is_removed(value) and self.is_entry(key) and not _not_bools(node)
        if node.type in ("assignment_expression", "cascade_section"):
            target, value = _around(node, "=", "??=")
            if target and target[-1].type == "assignable_expression":
                target = _named(target[-1])
            index = _named(target[-1]) if target and target[-1].type in (*_INDEXED, "cascade_selector") else []
            return bool(index) and index[0].type == "index_selector" and (
                self.is_removed(value) and self.is_entry(_named(index[0]))
            )
        return node.type == "arguments" and self.call_writes(node)

    def call_writes(self, arguments: Node) -> bool:
        positional = [_named(a) for a in _named(arguments) if a.type == "argument"]
        labelled = {
            _text(_named(_named(a)[0])[0]): _named(a)[1:] for a in _named(arguments) if a.type == "named_argument"
        }
        callee = _callee(arguments)
        if callee == "fromIterable":
            return bool(positional) and self.holds(positional[0]) and self.answers_removed(labelled.get("value", []))
        if callee == "fromIterables":
            return len(positional) == 2 and self.holds(positional[0]) and any(
                n.type == self.removed for value in positional[1] for n in dea._walk(value)
            )
        if not any(self.is_entry(p) for p in positional):
            return False
        if callee in _STORES_AN_ANSWER:
            return any(self.answers_removed(p) for p in (*positional, *labelled.values()))
        return any(self.is_removed(p) for p in positional) and (callee == "MapEntry" or not _on_a_gesture(arguments))


def _around(node: Node, *marks: str) -> tuple[list[Node], list[Node]]:
    """The named children before and after the first child typed in ``marks``."""
    at = next((i for i, c in enumerate(node.children) if c.type in marks), None)
    if at is None:
        return [], []
    sides = node.children[:at], node.children[at + 1:]
    before, after = ([c for c in side if c.is_named and c.type not in dea._COMMENTS] for side in sides)
    return before, after


def _unwrapped(nodes: list[Node]) -> list[Node]:
    while len(nodes) == 1 and nodes[0].type == "parenthesized_expression":
        nodes = _named(nodes[0])
    return nodes


def _before(node: Node) -> list[Node]:
    """The parts of the call chain an argument list ends: ``m``, ``.put``, or
    a construction's names."""
    if node.parent is not None and node.parent.type not in ("argument_part", "selector"):
        return [c for c in node.parent.named_children if c.type in _NAMES and c.end_byte <= node.start_byte]
    while node.parent is not None and node.type in ("arguments", "argument_part"):
        if node.type == "argument_part" and node.parent.type != "selector":
            break
        node = node.parent
    chain: list[Node] = []
    previous = node.prev_named_sibling
    while previous is not None:
        chain.insert(0, previous)
        if previous.type not in ("selector", *_INDEXED):
            break
        previous = previous.prev_named_sibling
    return chain


def _callee(arguments: Node) -> str:
    chain = _before(arguments)
    names = [n for n in dea._walk(chain[-1]) if n.type in _NAMES] if chain else []
    return _text(names[-1]) if names else ""


def _receiver(closure: Node) -> list[Node]:
    """What a closure handed to a call runs over: ``F.values`` of
    ``F.values.map((f) => ...)``, or the call's first argument."""
    arguments = closure.parent
    while arguments is not None and arguments.type in ("argument", "named_argument"):
        arguments = arguments.parent
    if arguments is None or arguments.type != "arguments":
        return []
    first = next((a for a in _named(arguments) if a.type == "argument"), None)
    over = [] if first is None or first.end_byte >= closure.end_byte else [first]
    return _before(arguments) + over


def _on_a_gesture(node: Node) -> bool:
    """Whether ``node`` runs in a closure handed over as ``onTap:`` or alike."""
    current = node.parent
    inside = False
    while current is not None:
        inside = inside or current.type == "function_expression"
        if inside and current.type == "named_argument" and _GESTURE.match(_text(current)):
            return True
        current = current.parent
    return False


def _not_bools(pair: Node) -> bool:
    """Whether the map literal ``pair`` stands in visibly holds other values
    than ``bool``: by its type arguments, its variable's type, or a value."""
    literal = pair.parent
    while literal is not None and literal.type != "set_or_map_literal":
        literal = literal.parent
    if literal is None:
        return False
    current: Node | None = literal
    while current is not None:
        types = next((c for c in current.named_children if c.type == "type_arguments"), None)
        if types is not None:
            sides = _SPACE.sub("", _text(types))[1:-1].split(",", 1)
            return len(sides) == 2 and sides[1] not in ("bool", "bool?")
        if current.id != literal.id and current.type not in (
            "static_final_declaration", "initialized_identifier", "static_final_declaration_list",
            "initialized_identifier_list",
        ):
            break
        current = current.parent
    values = (_around(p, ":")[1] for p in literal.named_children if p.type == "pair")
    return any(value and value[0].type in _NOT_BOOL for value in values)
