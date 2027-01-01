"""What a Dart expression written beside an enum entry must evaluate to.

:mod:`flag_cleanup.dart_map_writers` refuses an entry this repository pairs
with the removed value. That value need not be a literal there. This module
evaluates what it can follow to ONE answer: a constant, a function or getter
that only returns a constant, a method every implementation of which does, an
entry's own field, ``bool.parse('…')``, a comparison of literals, the
element of a list, a record or a constant map a loop runs over.

It answers ``None`` for everything else, and the entry then folds: a stored
value and its default (``prefs.getBool(k) ?? false``), a function with a
branch, a parameter, a variable that may be written, a name declared twice, or
one spelled in a file that does not parse. A name counts as what a top-level
declaration says only where that declaration is in the same library or imported,
and nothing around the mention (a parameter, a pattern, a ``catch``) binds it.
"""

from __future__ import annotations

import json
import re
from collections import defaultdict
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

from tree_sitter import Node

from flag_cleanup import dart_entry_accessors as dea
from flag_cleanup import dart_namespace, source_index

_named = dea._named
_text = dea._text
_INDEXED = ("unconditional_assignable_selector", "conditional_assignable_selector")
_LITERAL = ("true", "false")
_COMPARED = ("decimal_integer_literal", "decimal_floating_point_literal", "string_literal")
_VALUES = ("initialized_identifier", "static_final_declaration", "initialized_variable_definition")
_DEPTH = 8
#: Declarations one answer may lead through.
_NESTED = 40


class _TooDeep(Exception):
    """An answer led through more than :data:`_NESTED` declarations."""


#: What a loop binds: a name to an expression, a record's fields, or a map's pair.
Bound = tuple[str, list[list[Node]]]


@dataclass(frozen=True)
class _Declared:
    """What a name stands for: its declared type, and the value it always has."""

    type: str | None = None
    value: tuple[Node, ...] | None = None


def around(node: Node, *marks: str) -> tuple[list[Node], list[Node]]:
    """The named children before and after the first child typed in ``marks``."""
    at = next((i for i, c in enumerate(node.children) if c.type in marks), None)
    if at is None:
        return [], []
    sides = node.children[:at], node.children[at + 1:]
    before, after = ([c for c in side if c.is_named and c.type not in dea._COMMENTS] for side in sides)
    return before, after


def unwrapped(nodes: list[Node]) -> list[Node]:
    while len(nodes) == 1 and nodes[0].type == "parenthesized_expression":
        nodes = _named(nodes[0])
    return nodes


def _items(literal: Node) -> list[list[Node]]:
    """The elements of a list literal, each as the nodes it is written with."""
    items: list[list[Node]] = [[]]
    for child in literal.children:
        if child.type == ",":
            items.append([])
        elif child.is_named and child.type not in (*dea._COMMENTS, "type_arguments", "const_builtin"):
            items[-1].append(child)
    return [i for i in items if i]


def _member(selector: Node) -> str | None:
    """``name`` of a ``.name`` selector."""
    inner = _named(selector)
    if selector.type == "selector" and len(inner) == 1 and inner[0].type in _INDEXED:
        names = _named(inner[0])
        if len(names) == 1 and names[0].type == "identifier":
            return _text(names[0])
    return None


def _index(selector: Node) -> list[Node] | None:
    """The key of a ``[key]`` selector."""
    inner = _named(selector)
    if selector.type == "selector" and len(inner) == 1 and inner[0].type in _INDEXED:
        index = _named(inner[0])
        if len(index) == 1 and index[0].type == "index_selector":
            return _named(index[0])
    return None


def _call(selector: Node) -> list[Node] | None:
    """The arguments of a ``(…)`` selector."""
    inner = _named(selector)
    if selector.type != "selector" or len(inner) != 1 or inner[0].type != "argument_part":
        return None
    arguments = next((c for c in _named(inner[0]) if c.type == "arguments"), None)
    return None if arguments is None else _named(arguments)


def _string(nodes: list[Node]) -> str | None:
    found = re.fullmatch(r"(['\"])([^'\"\\$]*)\1", _text(nodes[0])) if len(nodes) == 1 else None
    return None if found is None else found.group(2)


class Values:
    """Evaluates expressions for one entry. ``is_entry`` answers whether an
    expression may be it; ``is_production`` leaves test files out."""

    def __init__(
        self, ctx: dea._Context, entry: dea.Entry, is_entry: Callable[[list[Node]], bool], is_production: Callable[[str], bool]
    ) -> None:
        self.ctx = ctx
        self.entry = entry
        self.is_entry = is_entry
        self.is_production = is_production
        self.bound: dict[str, Bound] = {}
        #: The name the entry stands under beside the value: a loop's variable.
        self.key = ""
        self.known: dict[int, str | None] = {}
        self.asked: set[int] = set()
        self.memo: dict = {}

    def once(self, key: tuple, ask: Callable):
        if key not in self.memo:
            self.memo[key] = ask()
        return self.memo[key]

    # -- evaluation ---------------------------------------------------------

    def value(self, nodes: list[Node], depth: int = 0) -> str | None:
        """``"true"``, ``"false"`` or ``"null"``; ``None`` when not known."""
        nodes = unwrapped(self.substituted(unwrapped(nodes)))
        if not nodes or depth > _DEPTH:
            return None
        head, *selectors = nodes
        if selectors:
            return self.chain(nodes)
        if head.type in _LITERAL or head.type == "null_literal":
            return "null" if head.type == "null_literal" else head.type
        if head.type == "unary_expression":
            answer = self.value(_named(head)[1:], depth + 1) if _text(head).startswith("!") else None
            return {"true": "false", "false": "true"}.get(answer or "")
        if head.type == "if_null_expression":
            left, right = around(head, "??")
            answer = self.value(left, depth + 1)
            return self.value(right, depth + 1) if answer == "null" else answer
        if head.type == "type_cast_expression":
            return self.value(_named(head)[:-1], depth + 1)
        if head.type == "equality_expression":
            left, right = around(head, "equality_operator")
            operator = next(_text(c) for c in _named(head) if c.type == "equality_operator")
            sides = [self.entry_named(side) or self.compared(side, depth) for side in (left, right)]
            if None in sides or operator not in ("==", "!="):
                return None
            if "another entry" in (sides[0][0], sides[1][0]):
                return str(operator == "!=").lower() if "entry" in (sides[0][0], sides[1][0]) else None
            if sides[0][0] != sides[1][0]:
                return None
            return str((sides[0] == sides[1]) == (operator == "==")).lower()
        if head.type == "identifier":
            declared = self.declared(head)
            return None if declared is None or declared.value is None else self.elsewhere(list(declared.value))
        return None

    def elsewhere(self, nodes: list[Node]) -> str | None:
        """The value of a declaration's code, which sees none of the loop's
        names: evaluated once, and not known while it is being evaluated.
        One that leads too deep is not known, which says nothing about the
        declarations on the way."""
        at = nodes[0].id if nodes else 0
        if not nodes or at in self.asked:
            return None
        if at not in self.known and len(self.asked) >= _NESTED:
            raise _TooDeep
        if at not in self.known:
            bound, key, self.bound, self.key = self.bound, self.key, {}, ""
            self.asked.add(at)
            try:
                self.known[at] = self.value(nodes)
            except _TooDeep:
                if len(self.asked) > 1:
                    raise
                self.known[at] = None
            finally:
                self.asked.discard(at)
                self.bound, self.key = bound, key
        return self.known[at]

    def entry_named(self, nodes: list[Node]) -> tuple[str, str] | None:
        """The entry an operand is for certain."""
        text = "".join(_text(n) for n in unwrapped(nodes))
        if text and text == self.key:
            return "entry", self.entry.name
        owner, _, name = text.partition(".")
        if owner != self.entry.owner or name != self.entry.name and name not in dea._other_entries(self.ctx, self.entry):
            return None
        return ("entry", self.entry.name) if name == self.entry.name else ("another entry", "")

    def compared(self, nodes: list[Node], depth: int) -> tuple[str, str] | None:
        nodes = unwrapped(nodes)
        if len(nodes) == 1 and nodes[0].type in _COMPARED:
            text = _string(nodes) if nodes[0].type == "string_literal" else _text(nodes[0])
            return None if text is None else (nodes[0].type, text)
        answer = self.value(nodes, depth + 1)
        return None if answer is None else ("bool", answer)

    def chain(self, nodes: list[Node]) -> str | None:
        """``a.b``, ``a[b]``, ``f(x)`` and ``a.f(x)``."""
        before, last = nodes[:-1], nodes[-1]
        key = _index(last)
        if key is not None:
            return self.looked_up(before, key)
        name = _member(last)
        if name is not None:
            if self.is_entry(before):
                return self.entry_member(name)
            return self.answer(before, name, call=False)
        arguments = _call(last)
        if arguments is None:
            return None
        if len(before) == 1:
            return self.answer(None, _text(before[0]), call=True, at=before[0]) if before[0].type == "identifier" else None
        name = _member(before[-1])
        if name in ("parse", "tryParse") and [_text(n) for n in before[:-1]] == ["bool"] and arguments:
            text = _string(_named(arguments[0]))
            return text if text in _LITERAL else None
        return None if name is None else self.answer(before[:-1], name, call=True)

    def answer(self, receiver: list[Node] | None, name: str, *, call: bool, at: Node | None = None) -> str | None:
        """What ``receiver.name``, ``receiver.name(…)`` or ``name(…)`` always
        answers: every production declaration it can reach says the same."""
        if receiver is None:
            holder = self.holder(at)
            found = self.declarations(name)
            if found is None or self.is_bound(at):
                return None
            members = [d for d in found if holder is not None and d[1] is not None and d[1].id == holder.id]
            found = self.reached(dea._name_of(holder) or "", name) if members else self.imported(at, name)
        elif len(receiver) == 1 and receiver[0].type == "identifier" and not self.is_bound(receiver[0]) and self.is_prefix(receiver[0]):
            found = self.imported(receiver[0], name, _text(receiver[0]))
        elif len(receiver) == 1 and receiver[0].type == "identifier" and self.holds_static(receiver[0], name):
            found = [d for d in self.declarations(name) or [] if d[1] is not None and dea._name_of(d[1]) == _text(receiver[0])]
        else:
            type_name = self.type_of(receiver)
            found = None if type_name is None else self.reached(type_name, name)
        if not found or any(kind != ("function" if call else "value") for kind, _holder, _node in found):
            return None
        answers = {self.result(kind, node) for kind, _holder, node in found}
        return answers.pop() if len(answers) == 1 else None

    def result(self, kind: str, node: dea._Decl | Node) -> str | None:
        """The one value a function, a getter or a constant answers."""
        if kind == "function":
            body = node.body
        elif node.type == "getter_signature":
            body = dea._body_after(node)[0]
        else:
            value = self.fixed(node)
            return None if value is None else self.elsewhere(value)
        if body is None or any(c.type in ("async", "async*", "sync*") for c in body.children):
            return None
        if body.children and body.children[0].type == "=>":
            return self.elsewhere(_named(body))
        block = _named(body)
        returned = _named(block[0]) if len(block) == 1 and block[0].type == "block" else []
        return self.elsewhere(_named(returned[0])) if len(returned) == 1 and returned[0].type == "return_statement" else None

    def entry_member(self, name: str) -> str | None:
        """What the entry's field or getter ``name`` answers."""
        declared = dea._type_declarations(self.ctx, self.entry.owner) or []
        enum = declared[0].parent if len(declared) == 1 else None
        body = next((c for c in _named(enum) if c.type == "enum_body"), None) if enum is not None else None
        if body is None:
            return None
        constant = next((c for c in _named(body) if c.type == "enum_constant" and _text(_named(c)[0]) == self.entry.name), None)
        found = [d for d in self.declarations(name) or [] if d[1] is not None and d[1].id == enum.id]
        if constant is None or len(found) != 1 or found[0][0] != "value":
            return None
        answer = self.result("value", found[0][2])
        if answer is not None or found[0][2].type == "getter_signature":
            return answer
        constructors = [c for c in dea._walk(body) if c.type in ("constant_constructor_signature", "constructor_signature")]
        if len(constructors) != 1:
            return None
        formals = next((c for c in _named(constructors[0]) if c.type == "formal_parameter_list"), None)
        arguments = [a for n in _named(constant) if n.type == "argument_part" for c in _named(n) if c.type == "arguments" for a in _named(c)]
        positional = [_named(a) for a in arguments if a.type == "argument"]
        labelled = {_text(_named(_named(a)[0])[0]): _named(a)[1:] for a in arguments if a.type == "named_argument"}
        at = 0
        for group in _named(formals) if formals is not None else ():
            optional = _named(group) if group.type == "optional_formal_parameters" else [group]
            for i, formal in enumerate(optional):
                if formal.type != "formal_parameter":
                    continue
                named = [n for n in dea._walk(formal) if n.type == "identifier"]
                if named and _text(named[-1]) == name and any(n.type == "constructor_param" for n in dea._walk(formal)):
                    given = labelled.get(name) or (positional[at] if at < len(positional) and "{" not in _text(group)[:1] else None)
                    default = optional[i + 1:i + 2] if i + 1 < len(optional) and optional[i + 1].type != "formal_parameter" else None
                    nodes = given or default
                    return self.elsewhere(nodes) if nodes else None
                at += 1
        return None

    def looked_up(self, source: list[Node], key: list[Node]) -> str | None:
        """``map[key]`` of a literal that nothing writes, or of ``jsonDecode('…')``."""
        source = self.literal_of(source)
        if len(source) == 1 and source[0].type == "type_cast_expression":
            source = unwrapped(_named(source[0])[:-1])
        if len(source) == 2 and _text(source[0]) == "jsonDecode" and (arguments := _call(source[1])):
            text = re.fullmatch(r"'([^'\\$]*)'|\"\"", _text(arguments[0]))
            wanted = _string(key)
            if wanted is None and len(key) > 1 and _member(key[-1]) == "name" and self.is_entry(key[:-1]):
                wanted = self.entry.name
            try:
                held = json.loads(text.group(1)) if text is not None and text.group(1) else None
            except ValueError:
                return None
            if not isinstance(held, dict) or wanted is None:
                return None
            return "null" if held.get(wanted) is None else str(held[wanted]).lower() if isinstance(held[wanted], bool) else None
        if len(source) != 1 or source[0].type != "set_or_map_literal" or not self.is_entry(key):
            return None
        parts = [c for c in _named(source[0]) if c.type not in ("type_arguments", "const_builtin")]
        if any(p.type != "pair" for p in parts):
            return None
        held = [around(p, ":")[1] for p in parts if self.is_entry(around(p, ":")[0])]
        return "null" if not held else self.elsewhere(held[0]) if len(held) == 1 else None

    # -- names --------------------------------------------------------------

    def substituted(self, nodes: list[Node]) -> list[Node]:
        """``nodes`` with a loop's name replaced by what it stands for."""
        if not nodes or nodes[0].type != "identifier" or _text(nodes[0]) not in self.bound:
            return nodes
        kind, held = self.bound[_text(nodes[0])]
        if kind == "value":
            if len(held[0]) == 1 and held[0][0].type == "record_literal":
                kind, held = "record", [_named(f) for f in _named(held[0][0])]
            else:
                return held[0] + nodes[1:]
        member = _member(nodes[1]) if len(nodes) > 1 else None
        places = {"key": 0, "value": 1} if kind == "pair" else {f"${i + 1}": i for i in range(len(held))}
        return held[places[member]] + nodes[2:] if member in places else nodes

    def environments(self, node: Node) -> list[dict[str, Bound]]:
        """What the names of the loop (or the closure) around ``node`` stand
        for, once per element of the list or map literal it runs over."""
        child, current = node, node.parent
        while current is not None and current.type not in ("for_element", "for_statement", "function_expression"):
            child, current = current, current.parent
        if current is None:
            return []
        return self.once(
            ("environments", current.id, child.type == "for_loop_parts"), lambda: list(self.loops(child, current))
        )

    def loops(self, child: Node, current: Node | None) -> Iterator[dict[str, Bound]]:
        while current is not None:
            if current.type in ("for_element", "for_statement"):
                parts = next((c for c in current.children if c.type == "for_loop_parts"), None)
                variable, over = ([], []) if parts is None else around(parts, "in")
                if parts is not None and parts.id != child.id and variable:
                    names = [_text(n) for n in dea._walk(variable[-1]) if n.type == "identifier"]
                    for element in self.elements(over):
                        if len(names) == 1 and variable[-1].type == "identifier":
                            yield {names[0]: element}
                        elif variable[-1].type == "record_pattern":
                            fields = _named(element[1][0][0]) if element[0] == "value" and element[1][0][0].type == "record_literal" else []
                            if len(fields) == len(names):
                                yield {n: ("value", [_named(f)]) for n, f in zip(names, fields)}
                    return
            if current.type == "function_expression" and current.parent is not None and current.parent.type == "argument":
                formals = next((c for c in current.children if c.type == "formal_parameter_list"), None)
                names = [_text(_named(p)[-1]) for p in _named(formals) if p.type == "formal_parameter"] if formals is not None else []
                call = current.parent.parent.parent
                chain = _before(call.parent) if call is not None and call.parent is not None and call.parent.type == "selector" else []
                method = _member(chain[-1]) if len(chain) > 1 else None
                if method in ("map", "forEach"):
                    for kind, held in self.elements(chain[:-1], pairs=len(names) == 2):
                        if len(names) == 2 and kind == "pair":
                            yield {n: ("value", [h]) for n, h in zip(names, held)}
                        elif len(names) == 1:
                            yield {names[0]: (kind, held)}
                    return
            child, current = current, current.parent

    def elements(self, over: list[Node], *, pairs: bool = False) -> list[Bound]:
        key = ("elements", over[0].id if over else 0, len(over), pairs)
        return self.once(key, lambda: self.held(over, pairs))

    def held(self, over: list[Node], pairs: bool) -> list[Bound]:
        entries = len(over) > 1 and _member(over[-1]) == "entries"
        literal = self.literal_of(over[:-1] if entries else over)
        if len(literal) != 1:
            return []
        if literal[0].type == "list_literal" and not entries:
            return [("value", [i]) for i in _items(literal[0])]
        if literal[0].type == "set_or_map_literal" and (entries or pairs):
            return [("pair", list(around(p, ":"))) for p in _named(literal[0]) if p.type == "pair"]
        return []

    def literal_of(self, nodes: list[Node]) -> list[Node]:
        """``nodes``, or the literal the name they are always holds."""
        nodes = unwrapped(nodes)
        name = nodes[0] if len(nodes) == 1 and nodes[0].type == "identifier" else None
        if len(nodes) == 2 and nodes[0].type == "identifier" and _member(nodes[1]) and self.holds_static(nodes[0], _member(nodes[1])):
            found = [d[2] for d in self.declarations(_member(nodes[1])) or [] if d[1] is not None and dea._name_of(d[1]) == _text(nodes[0])]
            value = self.fixed(found[0]) if len(found) == 1 and isinstance(found[0], Node) else None
        elif name is not None:
            declared = self.declared(name)
            value = None if declared is None or declared.value is None else list(declared.value)
        else:
            return nodes
        if value is None or len(value) == 1 and value[0].type in ("set_or_map_literal", "list_literal") and not self.unwritten(nodes, value[0]):
            return []
        return unwrapped(value)

    def unwritten(self, nodes: list[Node], literal: Node) -> bool:
        """Whether nothing can change the collection a name holds: it is
        ``const``, or every other mention only reads it."""
        above = literal.parent
        while above is not None and above.type in (*_VALUES, "static_final_declaration_list", "initialized_identifier_list"):
            above = above.parent
        declaration = literal.parent
        if any(c.type == "const_builtin" for n in (literal, declaration, above) if n is not None for c in n.children):
            return True
        if above is not None and above.type == "program":
            before = declaration.parent.prev_sibling
            while before is not None and before.type in ("type_identifier", "type_arguments"):
                before = before.prev_sibling
            if before is not None and before.type == "const_builtin":
                return True
        name = _text(nodes[0]) if len(nodes) == 1 else _member(nodes[1])
        spelled = dea._spellings(self.ctx, name)
        if spelled is None:
            return False
        for _path, node in spelled:
            if node.parent is not None and node.parent.type in _VALUES and around(node.parent, "=")[0][-1:] == [node]:
                continue
            following = node.next_named_sibling
            if following is None and node.parent.type in _INDEXED:
                following = node.parent.parent.next_named_sibling
            read = following is not None and node.parent.type != "assignable_expression" and (
                _index(following) is not None or _member(following) in ("entries", "keys", "values", "length", "isEmpty", "isNotEmpty", "containsKey", "map", "forEach")
            )
            if not read and not (node.parent.type == "for_loop_parts" and following is None):
                return False
        return True

    @staticmethod
    def holder(node: Node | None) -> Node | None:
        """The type whose body ``node`` stands in."""
        while node is not None:
            if node.type in dea._BODIES:
                return node.parent
            node = node.parent
        return None

    def is_bound(self, node: Node) -> bool:
        """Whether anything in the member around ``node`` declares its name."""
        return _text(node) in self.binders(node)

    def binders(self, node: Node) -> dict[str, list[Node]]:
        """Where the member (or top-level declaration) around ``node``
        declares each name: parameters, locals, patterns, ``catch``."""
        member = node
        while member.parent is not None and member.parent.type not in (*dea._BODIES, "program"):
            member = member.parent
        key = ("binders", member.id)
        if key not in self.memo:
            parts = [member]
            if member.type == "function_body" and member.prev_named_sibling is not None:
                parts.append(member.prev_named_sibling)
            found = defaultdict(list)
            for name in (n for part in parts for n in dea._walk(part) if n.type == "identifier"):
                if (name.parent.type == "constructor_param" or dea._declares(name)) and not self.is_member_name(name):
                    found[_text(name)].append(name)
            self.memo[key] = dict(found)
        return self.memo[key]

    @staticmethod
    def is_member_name(node: Node) -> bool:
        """Whether ``node`` names a member or a top-level declaration, which
        is no name bound inside one."""
        kind = node.parent.type
        if kind not in (*dea._SIGNATURES, "initialized_identifier", "static_final_declaration", "identifier_list"):
            return False
        return dea._holder_of(node.parent)[0]

    def local(self, node: Node, name: Node) -> _Declared:
        """What the local or parameter ``name`` declares, seen from ``node``."""
        declaration = name.parent
        if declaration.type == "initialized_variable_definition":
            block = declaration.parent.parent
            if block.type == "block" and name.end_byte <= node.start_byte < block.end_byte:
                assigned = any(c.type == "=" for c in declaration.children)
                return self.described(*(around(declaration, "=") if assigned else (_named(declaration), [])))
        elif declaration.type == "formal_parameter":
            nested = ("function_expression", "local_function_declaration")
            owner = declaration
            while owner.type not in nested and owner.parent.type not in (*dea._BODIES, "program"):
                owner = owner.parent
            if owner.type not in nested or owner.start_byte <= node.start_byte < owner.end_byte:
                return _Declared(next((self.type_at(n) for n in _named(declaration) if n.type == "type_identifier"), None))
        return _Declared()

    def described(self, before: list[Node], value: list[Node]) -> _Declared:
        constant = any(n.type in ("final_builtin", "const_builtin") for n in before)
        written = next((self.type_at(n) for n in before if n.type == "type_identifier"), None)
        return _Declared(written or self.created(value), tuple(value) if constant and value else None)

    def declared(self, node: Node) -> _Declared | None:
        """What a bare name stands for: a local, a member of the type around
        it, or the only top-level declaration of the name."""
        bound = self.binders(node).get(_text(node))
        if bound:
            return self.local(node, bound[0]) if len(bound) == 1 else _Declared()
        found = self.declarations(_text(node))
        holder = self.holder(node)
        members = [d for d in found or [] if holder is not None and d[1] is not None and d[1].id == holder.id]
        chosen = members or self.imported(node, _text(node)) or []
        if len(chosen) != 1 or chosen[0][0] != "value":
            return None
        declaration = chosen[0][2]
        answers = self.reached(dea._name_of(holder) or "", _text(node)) if members else chosen
        alone = answers is not None and len(answers) == 1  # no subclass overrides it
        if declaration.type == "getter_signature":
            body = dea._body_after(declaration)[0] if alone else None
            arrow = body is not None and body.children and body.children[0].type == "=>"
            return _Declared(next((self.type_at(n) for n in _named(declaration) if n.type == "type_identifier"), None), tuple(_named(body)) if arrow else None)
        value = around(declaration, "=")[1]
        fixed = self.fixed(declaration) if alone else None
        return _Declared(self.written_type(declaration) or self.created(value), None if fixed is None else tuple(fixed))

    def written_type(self, declaration: Node) -> str | None:
        """The type written before a field or top-level variable."""
        before = declaration.parent.prev_named_sibling if declaration.parent is not None else None
        return self.type_at(before) if before is not None and before.type == "type_identifier" else None

    def created(self, value: list[Node]) -> str | None:
        """The type of a value that is ``T(…)``, ``new T(…)`` or ``const T(…)``."""
        value = unwrapped(value)
        if len(value) == 1 and value[0].type in ("const_object_expression", "new_expression"):
            return next((self.type_at(n) for n in _named(value[0]) if n.type == "type_identifier"), None)
        if len(value) == 2 and value[0].type == "identifier" and _call(value[1]) is not None and re.match(r"_*[A-Z]", _text(value[0])):
            return self.type_at(value[0])
        return None

    @staticmethod
    def fixed(declaration: Node) -> list[Node] | None:
        """The value of a ``final`` or ``const`` declared with one."""
        value = around(declaration, "=")[1]
        if not value:
            return None
        if declaration.type == "static_final_declaration":
            return value
        above = declaration.parent.parent if declaration.parent is not None else None
        constant = above is not None and above.type == "declaration" and any(c.type in ("final_builtin", "const_builtin") for c in above.children)
        return value if constant else None

    # -- types ----------------------------------------------------------------

    def declarations(self, name: str) -> list[tuple[str, Node | None, dea._Decl | Node]] | None:
        """Production's ``(kind, type declaring it, declaration)`` of a name."""
        return self.once(("declarations", name), lambda: self.declared_in_production(name))

    def declared_in_production(self, name: str) -> list[tuple[str, Node | None, dea._Decl | Node]] | None:
        found = dea._declarations(self.ctx, name)
        if found is None:
            return None
        paths = {}
        for path, node in dea._spellings(self.ctx, name) or ():
            paths[node.parent.id] = path
        result = []
        for kind, declared in found:
            signature = declared.signature if isinstance(declared, dea._Decl) else declared
            if self.is_production(paths.get(signature.id, "")):
                result.append((kind, dea._holder_of(signature)[1], declared))
        return result

    # -- libraries ----------------------------------------------------------

    def path_of(self, node: Node) -> str:
        while node.parent is not None:
            node = node.parent
        if ("path", node.id) not in self.memo:
            for key, program in self.ctx.memo.items():
                if isinstance(key, tuple) and key[0] == "parse":
                    self.memo["path", program.id] = key[1]
        return self.memo.get(("path", node.id), "")

    def library(self, path: str) -> str:
        """The library file ``path`` belongs to: itself, unless a part."""
        key = ("library", path)
        if key not in self.memo:
            program = self.ctx.memo.get(("parse", path))
            self.memo[key] = (program is not None and dea._part_library(self.ctx, path, program)) or path
        return self.memo[key]

    def imports(self, path: str) -> list[tuple[Path | None, str, list[tuple[bool, set[str]]]]]:
        """``(library, prefix, combinators)`` of every import of ``path``'s
        library; ``combinators`` as ``(whether it is a show, names)``."""
        library = self.library(path)
        key = ("imports", library)
        if key in self.memo:
            return self.memo[key]
        data = next((d for p, d in dea._texts(self.ctx) or () if p == library), b"")
        root = Path(source_index.checkout_root(self.ctx.repo_dir))
        found = []
        for child in dea._parse(self.ctx, library, data).named_children:
            spec = next((n for n in dea._walk(child) if n.type == "import_specification"), None) if child.type == "import_or_export" else None
            if spec is None:
                continue
            uris = [dart_namespace.uri_text(n) for n in dea._walk(spec) if n.type == "uri"]
            target = dart_namespace.locate(uris[0], Path(library), root) if len(uris) == 1 and uris[0] else None
            prefix = next((_text(c) for c in spec.named_children if c.type == "identifier"), "")
            combinators = [
                (c.children[0].type == "show", {_text(n) for n in _named(c) if n.type == "identifier"})
                for c in spec.named_children if c.type == "combinator"
            ]
            found.append((target, prefix, combinators))
        self.memo[key] = found
        return found

    def is_prefix(self, node: Node) -> bool:
        return any(prefix == _text(node) for _target, prefix, _shown in self.imports(self.path_of(node)))

    def sees(self, node: Node, name: str, path: str, prefix: str = "") -> bool:
        """Whether ``name`` (``prefix.name``) at ``node`` can be what the file
        ``path`` declares at its top level."""
        home, there = self.library(self.path_of(node)), self.library(path)
        if home == there:
            return not prefix
        key = ("sees", home, name, there, prefix)
        if key not in self.memo:
            root = Path(source_index.checkout_root(self.ctx.repo_dir))
            self.memo[key] = not name.startswith("_") and any(
                target is not None and spelled == prefix and all((name in names) == shown for shown, names in combinators)
                and (target == Path(there).resolve() or dart_namespace.may_export(target, root, name, Path(there).resolve()) is True)
                for target, spelled, combinators in self.imports(home)
            )
        return self.memo[key]

    def imported(self, node: Node, name: str, prefix: str = "") -> list[tuple[str, Node | None, dea._Decl | Node]] | None:
        """The one top-level declaration a name at ``node`` can mean: its own
        library's, before an imported one."""
        found = []
        for declared in self.declarations(name) or ():
            at = declared[2].signature if isinstance(declared[2], dea._Decl) else declared[2]
            if declared[1] is None and self.sees(node, name, self.path_of(at), prefix):
                found.append(declared)
        home = self.library(self.path_of(node))
        own = [d for d in found if self.library(self.path_of(d[2].signature if isinstance(d[2], dea._Decl) else d[2])) == home]
        found = own or found
        return found if len(found) == 1 else None

    def type_at(self, node: Node) -> str | None:
        """The type a name at ``node`` means: its text, unless the repository
        declares one of that name which the file does not import."""
        name = _text(node)
        types = dea._type_declarations(self.ctx, name)
        if types is None or any(not self.sees(node, name, dea._path_of(self.ctx, t) or "") for t in types):
            return None
        return name

    def holds_static(self, at: Node, name: str) -> bool:
        """Whether ``T.name`` is a member the repository's type ``T`` declares."""
        type_name = _text(at)
        types = dea._type_declarations(self.ctx, type_name)
        return bool(types) and len(types) == 1 and self.type_at(at) is not None and any(
            d[1] is not None and dea._name_of(d[1]) == type_name for d in self.declarations(name) or []
        )

    def type_of(self, nodes: list[Node]) -> str | None:
        nodes = unwrapped(nodes)
        if len(nodes) == 2 and nodes[0].type == "this" and _member(nodes[1]):
            holder = self.holder(nodes[0])
            found = [d for d in self.declarations(_member(nodes[1])) or [] if d[1] is not None and holder is not None and d[1].id == holder.id]
            if len(found) != 1 or found[0][0] != "value" or found[0][2].type == "getter_signature":
                return None
            return self.written_type(found[0][2]) or self.created(around(found[0][2], "=")[1])
        if len(nodes) == 1 and nodes[0].type == "identifier":
            declared = self.declared(nodes[0])
            return None if declared is None else declared.type
        return self.created(nodes)

    def reached(self, type_name: str, name: str) -> list[tuple[str, Node | None, dea._Decl | Node]] | None:
        """The declarations of ``name`` a value of ``type_name`` can run: the
        type's, its subtypes', or an extension's on it. ``None`` when a type
        from outside may answer instead."""
        found = self.declarations(name)
        types = dea._type_declarations(self.ctx, type_name)
        subtypes = dea._subtypes(self.ctx, type_name)
        if found is None or types is None or subtypes is None or len(types) > 1:
            return None
        holders = {t.parent.id for t in types} | {h.id for path, h in subtypes if self.is_production(path)}
        answers = [d for d in found if d[1] is not None and d[1].id in holders]
        answers = [d for d in answers if not isinstance(d[2], dea._Decl) or d[2].body is not None]
        if answers:
            # A type from outside: only when nothing here makes one of its own.
            made = re.compile(rb"(?<![\w$])" + re.escape(type_name.encode()) + rb"\s*[(.]")
            if not types and any(made.search(data) for path, data in dea._texts(self.ctx) or [] if self.is_production(path)):
                return None
            return answers
        extensions = [
            d for d in found
            if d[1] is not None and d[1].type == "extension_declaration"
            and [_text(c) for c in _named(d[1]) if c.type == "type_identifier"][-1:] == [type_name]
        ]
        return extensions if len(extensions) == 1 else None


def _before(selector: Node) -> list[Node]:
    """The parts of the chain a selector ends."""
    chain: list[Node] = []
    previous = selector.prev_named_sibling
    while previous is not None:
        chain.insert(0, previous)
        if previous.type != "selector":
            break
        previous = previous.prev_named_sibling
    return chain
