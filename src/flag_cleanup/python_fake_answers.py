"""What a function that stands in for the flag accessor answers.

:func:`answers` reads the body of such a function once for each of two cases: the flag it is asked
for is one the caller of the test helper handed over, or it is not. ``if name in names``,
``names.get(name)``, ``try: names[name]`` and ``name == wanted`` are all decided by that, so no
list of accepted shapes is needed. ``name == "banner"`` is decided by the key of the flag.

A flag that was *not* handed over decides whether a removal is safe, so that reading is strict:
every path is followed, and any statement, expression or call not named here ends it with "cannot
tell". A flag that *was* handed over only decides whether a test is listed; there an unknown call
gives an unknown value, and a plain function of the same file is followed, one level deep.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass, field

from tree_sitter import Node

from flag_cleanup import mock_stubs, python_accessor_patches as patches, python_patches

_text = patches._text
#: What may be asked of the names handed over without changing them, and what only reads its arguments.
_READING = frozenset({"get", "items", "keys", "values", "copy"})
_COPIES = {"dict", "set", "frozenset", "list", "tuple", "sorted"}
_READERS = _COPIES | {"isinstance", "len", "print", "repr", "str", "bool", "dict.fromkeys"}
_LOGS = frozenset({"debug", "info", "warning", "error", "exception", "critical", "log"})
_LOGGERS = frozenset({"log", "logger", "logging", "_log", "_logger", "LOG", "LOGGER"})
_CATCHES_KEY = frozenset({"KeyError", "LookupError", "Exception", "BaseException"})
_EMPTY = frozenset({"()", "[]", "{}", "None", "True", "False", '""', "''"})
_PATHS = 64

#: A value: what is known of it, or ``None`` when nothing is.
Value = tuple[str, object] | None
ASKED: Value = ("asked", None)
REAL: Value = ("real", None)
#: The value the flag was handed over with.
HELD: Value = ("held", None)
_NONE: Value = ("const", None)
#: Set once the real accessor raised: a flag it doesn't know has no answer to compare.
_LOST = ""


class CannotTell(Exception):
    """The function does something this does not read."""


class _NoKey(Exception):
    """``names[asked]`` of a flag that was not handed over."""


@dataclass(frozen=True)
class Given:
    """A variable that holds what the caller of the helper handed over, and nothing else."""

    function: Node
    parameter: str
    #: What ``{names: True}`` makes of a flag handed over by its name alone.
    bare: frozenset[bool] = frozenset()
    #: Whether a flag may have another value here than it was handed over with.
    altered: bool = False
    #: The value every flag has here, whatever it was handed over with.
    pinned: bool | None = None


def statements(block: Node | None) -> list[Node]:
    return [] if block is None else [c for c in block.named_children if c.type != "comment"]


def functions_around(node: Node) -> Iterator[Node]:
    at = node.parent
    while at is not None:
        if at.type == "function_definition":
            yield at
        at = at.parent


def names_of(node: Node, name: str) -> Iterator[Node]:
    """The identifiers in ``node`` that read or bind the variable ``name``."""
    for n in mock_stubs._walk(node):
        if n.type == "identifier" and _text(n) == name and patches._is_head(n):
            yield n


def parameters(function: Node) -> list[tuple[str, str, Node | None]] | None:
    """``(kind, name, default)`` of each parameter: ``""``, ``"*"`` or ``"**"``; ``"="`` after a ``*``."""
    found: list[tuple[str, str, Node | None]] = []
    only = False
    for child in statements(function.child_by_field_name("parameters")):
        if child.type in ("keyword_separator", "positional_separator"):
            only = only or child.type == "keyword_separator"
            continue
        default = child.child_by_field_name("value")
        if child.type in ("typed_parameter", "typed_default_parameter", "default_parameter"):
            child = child.child_by_field_name("name") or child.named_children[0]
        stars = {"list_splat_pattern": "*", "dictionary_splat_pattern": "**"}.get(child.type, "")
        if stars:
            child = child.named_children[0]
        if child.type != "identifier":
            return None
        found.append((stars or ("=" if only else ""), _text(child), default))
        only = only or stars == "*"
    return found


# --- what the caller handed over ------------------------------------------------------------


def only_read(use: Node, inside: Node | None = None) -> bool:
    """Whether the variable read at ``use`` keeps what it holds there. ``inside`` is the
    function that may answer it."""
    node, parent = use, use.parent
    while parent.type in ("conditional_expression", "boolean_operator", "parenthesized_expression", "not_operator") or _is_cast(parent.parent):
        node = parent if parent.type != "argument_list" else parent.parent  # a cast gives the same object
        parent = node.parent
    kind = parent.type
    if kind == "attribute":
        return _text(parent.child_by_field_name("attribute")) in _READING
    if kind == "argument_list":
        callee = parent.parent.child_by_field_name("function")
        return _text(callee) in _READERS or _is_log(callee)
    if kind == "subscript":
        above = parent.parent
        return above.type != "delete_statement" and above.child_by_field_name("left") != parent
    if kind == "return_statement":
        return inside is not None and inside.start_byte <= use.start_byte < inside.end_byte
    if kind == "expression_statement":
        return node != use  # `cast(dict, names)` on a line of its own
    if kind in ("for_statement", "for_in_clause"):
        return parent.child_by_field_name("right") == node
    if kind == "pair":
        return parent.child_by_field_name("key") == node
    return kind in (
        "comparison_operator", "dictionary_splat", "list_splat", "list", "tuple", "set", "if_statement", "elif_clause",
        "interpolation",
    )


def _is_cast(call: Node | None) -> bool:
    return call is not None and call.type == "call" and _text(call.child_by_field_name("function")).rpartition(".")[2] == "cast"


def _is_log(function: Node) -> bool:
    if function.type != "attribute" or _text(function.child_by_field_name("attribute")) not in _LOGS:
        return False
    return _text(function.child_by_field_name("object")).rpartition(".")[2] in _LOGGERS


_Shape = tuple[frozenset[bool], bool]


def _reshaped(value: Node, name: str) -> _Shape | None:
    """What ``value`` makes of the variable ``name``: the values it gives to flags handed over by
    their name alone, and whether it may give a flag another one than was handed over. ``None``
    when it may name another flag."""
    kind = value.type
    if kind == "identifier":
        return (frozenset(), False) if _text(value) == name else None
    if _text(value) in ("()", "[]", "{}"):
        return frozenset(), True
    if kind == "parenthesized_expression":
        return _reshaped(value.named_children[0], name)
    if kind in ("conditional_expression", "boolean_operator"):
        parts = value.named_children[::2] if kind == "conditional_expression" else value.named_children
        shapes = [_reshaped(c, name) for c in parts if _text(c) not in ("()", "[]", "{}")]
        if None in shapes or not shapes:
            return None
        return frozenset().union(*(s[0] for s in shapes)), any(s[1] for s in shapes)
    if kind == "call":
        callee = _text(value.child_by_field_name("function"))
        positional, keywords = python_patches._arguments(value)
        if keywords or callee == f"{name}.copy":
            return None if keywords or positional else (frozenset(), False)
        if callee == "dict.fromkeys" and len(positional) == 2 and _text(positional[0]) == name:
            return _to_all(positional[1])
        return _reshaped(positional[0], name) if callee in _COPIES and len(positional) == 1 else None
    first = value.named_children[0] if value.named_children else None
    if kind in ("list", "tuple", "set", "dictionary") and value.named_child_count == 1:
        if first.type == "pair":
            return _to_all(first.child_by_field_name("value")) if _text(first.child_by_field_name("key")) == name else None
        spread = first.named_children[0] if first.type in ("dictionary_splat", "list_splat") else first
        return (frozenset(), False) if _text(spread) == name else None
    clauses = [n for n in value.named_children if n.type == "for_in_clause"]
    if len(clauses) != 1 or kind not in ("dictionary_comprehension", "list_comprehension", "set_comprehension"):
        return None
    left, right = (_text(clauses[0].child_by_field_name(f)) for f in ("left", "right"))
    pair = first.type == "pair"
    if right != name or _text(first.child_by_field_name("key") if pair else first) != left:
        return None
    bare, altered = _to_all(first.child_by_field_name("value")) if pair else (frozenset(), False)
    return bare, altered or value.named_child_count != 2


def _is_for_no_dictionary(value: Node) -> bool:
    """Whether ``value`` is only made where a condition looked whether a dictionary was handed over."""
    at = value.parent
    while at is not None and at.type != "function_definition":
        condition = _text(at.child_by_field_name("condition")) if at.type in ("if_statement", "elif_clause") else ""
        if "isinstance" in condition and ("dict" in condition or "Mapping" in condition):
            return True
        at = at.parent
    return False


def _to_all(answer: Node) -> _Shape:
    value = patches._LITERALS.get(answer.type)
    return (frozenset(), True) if value is None else (frozenset({value}), False)


def given(node: Node, fake: Node) -> Given | None:
    """What the caller handed over, when the name, or the ``self.<name>``, at ``node`` holds that alone."""
    if node.type == "attribute":
        return _given_attribute(node, fake)
    name = _text(node)
    for around in functions_around(node):
        if name in patches._scope_names(around):
            return None if around.start_byte >= fake.start_byte else _given_name(name, around, fake)
    return None


def _given_name(name: str, function: Node, fake: Node, stored: Node | None = None) -> Given | None:
    """:func:`given` for a parameter of ``function``, or a variable made of one. ``stored`` is the
    assignment that may keep it in an attribute."""
    taken = {n: default for _, n, default in parameters(function) or ()}
    source = name if name in taken else None
    held = Given(function, name)
    for use in names_of(function.child_by_field_name("body"), name):
        parent = use.parent
        if parent.type != "assignment" or parent.child_by_field_name("left") != use:
            while parent.type in ("conditional_expression", "boolean_operator", "parenthesized_expression"):
                parent = parent.parent
            own = parent.type == "assignment" and _text(parent.child_by_field_name("left")) == name  # `names = names or {}`
            if not (own or only_read(use, fake) or stored is not None and use.parent == stored):
                return None
            continue
        value = parent.child_by_field_name("right")
        if value is None or source is not None and name not in taken:
            return None
        if source is None:  # `wanted = set(names)`
            source = next((p for p in taken if _reshaped(value, p) is not None), None)
            made = _given_name(source, function, fake) if source is not None and _text(value) != source else None
            if made is None:
                return None
            held = made
        shape = _reshaped(value, source)
        if shape is None:
            return None
        # Made of a dictionary's keys, every flag gets the one value.
        over = [n for n in mock_stubs._walk(value) if n.type == "dictionary_comprehension" or _text(n).startswith("dict.fromkeys(")]
        over = [] if _is_for_no_dictionary(value) or not shape[0] else over
        pinned = next(iter(shape[0])) if value in over else held.pinned
        held = Given(function, source, held.bare | shape[0], held.altered or shape[1] or bool(over) and value not in over, pinned)
    # A default hands over flags that no caller names.
    if source is None or taken[source] is not None and _text(taken[source]) not in _EMPTY:
        return None
    return held


def _given_attribute(node: Node, fake: Node) -> Given | None:
    """``self.names``, set once, by ``__init__``, to what it was handed."""
    owner = node
    while owner is not None and owner.type != "class_definition":
        owner = owner.parent
    if owner is None or _text(node.child_by_field_name("object")) != "self":
        return None
    member, stores = _text(node.child_by_field_name("attribute")), []
    for use in mock_stubs._walk(owner):
        if use.type == "identifier" and _text(use) == member and use.parent.type == "function_definition":
            return None  # a property, or a method
        if use.type != "attribute" or _text(use.child_by_field_name("attribute")) != member:
            continue
        if use.parent.type == "assignment" and use.parent.child_by_field_name("left") == use:
            stores.append(use.parent)
        elif not only_read(use, fake):
            return None
    maker = next(functions_around(stores[0]), None) if len(stores) == 1 else None
    if maker is None or _text(maker.child_by_field_name("name")) != "__init__":
        return None
    value = stores[0].child_by_field_name("right")
    if value is None or _text(stores[0].child_by_field_name("left")) != f"self.{member}" or stores[0].parent.parent != maker.child_by_field_name("body"):
        return None
    source = next((n for _, n, _ in parameters(maker) or () if _reshaped(value, n) is not None), None)
    held = _given_name(source, maker, fake, stores[0]) if source is not None else None
    if held is None:
        return None
    bare, altered = _reshaped(value, source)
    return Given(maker, source, held.bare | bare, held.altered or altered or bool(bare), held.pinned)


# --- what the function answers ----------------------------------------------------------------

_Env = dict[str, Value]
_Ends = list[tuple[str, Value, _Env]]


@dataclass
class _Reader:
    fake: Node
    is_real: Callable[[Node], bool]
    #: Whether the flag asked for was handed over. The reading is strict when it was not.
    named: bool
    key: str
    #: The string a constant always is, when that is proven.
    string: Callable[[Node], str | None]
    #: What was asked about the flag.
    asked: set[Given] = field(default_factory=set)
    #: Whether it was compared with the one name handed over.
    compares: bool = False
    #: Whether it logs or prints anything, where a test can see that the flag was asked for.
    tells: bool = False
    #: How many unknown calls were read. For a flag that was handed over, only those may raise.
    raising: int = 0
    depth: int = 1

    def unknown(self) -> Value:
        """Something this does not read."""
        if not self.named:
            raise CannotTell
        self.raising += 1
        return None

    def look_up(self, holder: Given) -> Value:
        self.asked.add(holder)
        if not self.named:
            raise _NoKey
        return None if holder.altered else HELD if holder.pinned is None else ("const", holder.pinned)

    def perhaps(self, node: Node, env: _Env) -> Value:
        """The value of an expression that may not be run."""
        known = dict(env)
        try:
            value = self.value(node, env)
        except _NoKey:
            raise CannotTell from None
        if env != known:
            raise CannotTell
        return value

    def value(self, node: Node, env: _Env) -> Value:
        kind = node.type
        if kind == "parenthesized_expression" and node.named_child_count == 1:
            return self.value(node.named_children[0], env)
        if kind in patches._LITERALS or kind == "none":
            return "const", patches._LITERALS.get(kind)
        if kind in ("integer", "float"):
            return None
        if kind in ("string", "concatenated_string", "list", "tuple", "set", "binary_operator", "list_splat", "dictionary_splat"):
            if kind == "string" and (_text(node)[:1] in "bB" or any(n.type == "escape_sequence" for n in mock_stubs._walk(node))):
                return None  # not the text it is written as
            texts, literal = [], python_patches._string(node)
            if literal is not None:
                return "text", literal
            for child in node.named_children:
                if child.type == "interpolation":
                    child = child.child_by_field_name("expression")
                if not child.type.startswith(("string", "escape", "comment")) or child.type == "string":
                    texts.append(self.value(child, env))
            plain = kind in ("list", "tuple", "set") and all(t is not None and t[0] == "text" for t in texts)
            return ("texts", frozenset(t[1] for t in texts)) if plain else None
        if kind == "identifier" and _text(node) in env:
            return env[_text(node)]
        if kind in ("identifier", "attribute"):
            if kind == "identifier" and _is_local(node, self.fake):
                raise CannotTell  # not set on this path
            held = given(node, self.fake)
            if held is not None:
                return "given", held
            return ("name", _text(node)) if kind == "identifier" else self.unknown()
        if kind == "named_expression":
            value = self.value(node.child_by_field_name("value"), env)
            self.bind(node.child_by_field_name("name"), value, env)
            return value
        if kind == "subscript":
            holder = self.value(node.child_by_field_name("value"), env)
            index = node.children_by_field_name("subscript")
            if holder is not None and holder[0] == "given" and len(index) == 1 and self.value(index[0], env) == ASKED:
                return self.look_up(holder[1])
            return self.unknown()
        if kind == "comparison_operator" and node.named_child_count == 2:
            return self.compared(node, env)
        if kind == "not_operator":
            truth = _truth(self.value(node.named_children[0], env))
            return None if truth is None else ("const", not truth)
        if kind == "boolean_operator":
            left = self.value(node.child_by_field_name("left"), env)
            truth, both = _truth(left), _text(node.child_by_field_name("operator")) == "and"
            if truth is None:
                right = self.perhaps(node.child_by_field_name("right"), env)
                return left if left == right else None
            return self.value(node.child_by_field_name("right"), env) if truth is both else left  # identity: bools
        if kind == "conditional_expression":
            first, condition, other = node.named_children
            truth = _truth(self.value(condition, env))
            if truth is not None:
                return self.value(first if truth else other, env)
            left, right = self.perhaps(first, env), self.perhaps(other, env)
            return left if left == right else None
        return self.called(node, env) if kind == "call" else self.unknown()

    def compared(self, node: Node, env: _Env) -> Value:
        operator = " ".join(_text(c) for c in node.children if not c.is_named)
        told = [self.spelled(c, env) if operator in ("in", "not in", "==", "!=") else None for c in node.named_children]
        left, right = (self.value(c, env) if t is None else t for c, t in zip(node.named_children, told))
        if operator in ("==", "!=") and right == ASKED:
            left, right = right, left
        if left == ASKED and right is not None and right[0] == "given" and operator in ("in", "not in", "==", "!="):
            self.asked.add(right[1])
            self.compares = self.compares or operator in ("==", "!=")
            return "const", self.named is (operator in ("in", "=="))  # identity: bools
        if left == ASKED and right is not None and (
            right[0] == "text" and operator in ("in", "not in", "==", "!=") or right[0] == "texts" and operator in ("in", "not in")
        ):
            holds = self.key == right[1] if operator in ("==", "!=") else self.key in right[1]
            return "const", holds is (operator in ("in", "=="))  # identity: bools
        if operator in ("is", "is not") and left is not None and right is not None:
            same = None
            if left == right and left[0] in ("const", "name"):
                same = True
            elif {left[0], right[0]} == {"const"} or left == HELD and right in (_NONE, ("name", right[1])):
                same = False  # a flag isn't handed over as `None`, nor as the marker of a look-up
            return None if same is None else ("const", same is (operator == "is"))  # identity: bools
        return None

    def spelled(self, node: Node, env: _Env) -> Value:
        """The strings that constants name: ``BANNER``, ``features.BANNER``, ``(BANNER, "other")``."""
        while node.type == "parenthesized_expression" and node.named_child_count == 1:
            node = node.named_children[0]
        if node.type in ("list", "tuple", "set"):
            parts = [self.spelled(c, env) or (self.value(c, env) if c.type == "string" else None) for c in statements(node)]
            return ("texts", frozenset(p[1] for p in parts)) if all(p is not None and p[0] == "text" for p in parts) else None
        if node.type not in ("identifier", "attribute") or _text(node) in env or node.type == "identifier" and _is_local(node, self.fake):
            return None
        text = self.string(node) if given(node, self.fake) is None else None
        return ("text", text) if text is not None else None

    def called(self, node: Node, env: _Env) -> Value:
        if self.is_real(node):
            self.raising += 1
            return REAL
        function = node.child_by_field_name("function")
        positional, keywords = python_patches._arguments(node)
        name = _text(function)
        if function.type == "attribute" and not _is_log(function) and name != "typing.cast":
            holder, member = function.child_by_field_name("object"), _text(function.child_by_field_name("attribute"))
            held = given(holder, self.fake) if holder.type in ("identifier", "attribute") and _text(holder) not in env else None
            if held is None or keywords or member not in _READING:
                return self.unknown()
            if member == "keys":
                return "given", held
            if member != "get" or not positional or self.value(positional[0], env) != ASKED:
                return None
            default = self.value(positional[1], env) if len(positional) > 1 else _NONE
            self.asked.add(held)
            return self.look_up(held) if self.named else default
        values = [self.value(a, env) for a in (*positional, *keywords.values())]
        self.tells = self.tells or function.type == "attribute" and _is_log(function) or name in _READERS
        if function.type == "attribute" and _is_log(function):
            return _NONE
        if name in ("cast", "typing.cast") and len(values) == 2:
            return values[1] if patches._canonical(node, patches._bindings(_root(node))) == "typing.cast" else self.unknown()
        if function.type == "identifier" and name in _READERS and name not in env and _is_builtin(function):
            if name == "bool" and values == [HELD]:
                return HELD
            if name == "isinstance" and len(values) == 2 and values[0] == HELD:
                kinds = {_text(n) for n in mock_stubs._walk(positional[1]) if n.type == "identifier"}
                if kinds <= {"bool", "list", "dict", "set", "tuple", "str"}:
                    return "const", "bool" in kinds
            return None
        return self.followed(function, values, env) if self.named and not keywords else self.unknown()

    def followed(self, function: Node, values: list[Value], env: _Env) -> Value:
        """What a plain function of the same file answers."""
        inner = patches._function(function) if function.type == "identifier" and _text(function) not in env and self.depth else None
        taken = parameters(inner) if inner is not None and inner != self.fake else None
        if taken is None or [k for k, *_ in taken] != [""] * len(values):
            return self.unknown()
        self.depth -= 1
        try:
            ends = self.run(statements(inner.child_by_field_name("body")), {n: v for (_, n, _), v in zip(taken, values)})
        except CannotTell:
            return self.unknown()
        finally:
            self.depth += 1
        self.raising += 1
        found = {value for how, value, _ in ends if how == "return"}
        return found.pop() if len(found) == 1 else None

    def bind(self, name: Node, value: Value, env: _Env) -> None:
        if name.type != "identifier" or env.get(_text(name)) in (ASKED, ("own", None)):
            raise CannotTell  # the real accessor would get something else
        env[_text(name)] = value

    def run(self, body: list[Node], env: _Env) -> _Ends:
        """How ``body`` can end: ``return``, ``raise``, or ``no key`` for a look-up that finds none."""
        ends: _Ends = []
        return ends + [("return", _NONE, e) for e in self.block(body, env, ends)]

    def lone(self, body: Node, env: _Env) -> _Ends:
        """How a lambda ends."""
        try:
            return [("return", self.value(body, env), env)]
        except _NoKey:
            return [("no key", None, env)]

    def block(self, body: list[Node], env: _Env, ends: _Ends) -> list[_Env]:
        """Runs ``body``, and gives what the names hold after it on each path that goes on."""
        envs = [dict(env)]
        for statement in body:
            after: list[_Env] = []
            for env in envs:
                try:
                    after += self.statement(statement, env, ends)
                except _NoKey:
                    ends.append(("no key", None, env))
            envs = after
            if len(envs) + len(ends) > _PATHS:
                raise CannotTell
        return envs

    def statement(self, node: Node, env: _Env, ends: _Ends) -> list[_Env]:
        kind, inner = node.type, node.named_children[0] if node.named_children else None
        if kind == "pass_statement":
            return [env]
        if kind in ("return_statement", "raise_statement"):
            value = self.value(inner, env) if inner is not None and kind == "return_statement" else _NONE
            ends.append((kind.partition("_")[0], value, env))
            return []
        if kind == "expression_statement" and inner.type == "assignment":
            if inner.child_by_field_name("right") is not None:
                self.bind(inner.child_by_field_name("left"), self.value(inner.child_by_field_name("right"), env), env)
            return [env]
        if kind == "expression_statement" and node.named_child_count == 1:
            self.value(inner, env)
            return [env]
        if kind in ("if_statement", "try_statement"):
            return (self.branches if kind == "if_statement" else self.tried)(node, env, ends)
        raise CannotTell

    def branches(self, node: Node, env: _Env, ends: _Ends) -> list[_Env]:
        after: list[_Env] = []
        for part in [node, *node.children_by_field_name("alternative")]:
            if part.type == "else_clause":
                return after + self.block(statements(part.child_by_field_name("body")), env, ends)
            try:
                truth = _truth(self.value(part.child_by_field_name("condition"), env))
            except _NoKey:
                return ends.append(("no key", None, env)) or after
            if truth is not False:
                after += self.block(statements(part.child_by_field_name("consequence")), env, ends)
            if truth:
                return after
        return [*after, env]

    def tried(self, node: Node, env: _Env, ends: _Ends) -> list[_Env]:
        """Anything in the body may raise anything, at any point, so every handler is a path of
        its own, on which a name the body binds may hold anything."""
        body = statements(node.child_by_field_name("body"))
        clauses = [c for c in node.named_children if c.type not in ("block", "comment")]
        if any(c.type != "except_clause" for c in clauses):
            raise CannotTell
        inside: _Ends = []
        raising = self.raising
        going = self.block(body, env, inside)
        caught = any(self.catches_key(c) for c in clauses)
        ends += [end for end in inside if end[0] != "no key" or not caught]
        # What the real accessor raises is no answer to compare.
        start = {**env, _LOST: REAL} if self.is_only_real(body) else dict(env)
        for n in mock_stubs._walk(node.child_by_field_name("body")):
            if n.type == "identifier" and n.parent.type in ("assignment", "named_expression") and n.parent.named_children[0] == n:
                self.bind(n, None, start)
        if not self.named or self.raising != raising:
            for clause in clauses:
                at = dict(start)
                for n in clause.named_children[:-1]:
                    if n.type == "as_pattern":
                        self.bind(n.child_by_field_name("alias").named_children[0], None, at)
                going += self.block(statements(clause.named_children[-1]), at, ends)
        return going

    def is_only_real(self, body: list[Node]) -> bool:
        inner = body[0].named_children[0] if len(body) == 1 and body[0].named_children else None
        inner = inner.child_by_field_name("right") if inner is not None and inner.type == "assignment" else inner
        return inner is not None and inner.type == "call" and self.is_real(inner)

    @staticmethod
    def catches_key(clause: Node) -> bool:
        """Whether a missing key surely gets to ``clause``; where it may not, the look-up raises."""
        names = [n for c in clause.named_children[:-1] for n in mock_stubs._walk(c) if n.type == "identifier"]
        return clause.named_child_count == 1 or any(_text(n) in _CATCHES_KEY and _is_builtin(n) for n in names)


def _root(node: Node) -> Node:
    while node.parent is not None:
        node = node.parent
    return node


def _is_local(name: Node, fake: Node) -> bool:
    """Whether the function around ``name`` binds it."""
    inside = fake.type == "lambda" and fake.start_byte <= name.start_byte < fake.end_byte
    around = fake if inside else next(functions_around(name))
    return not inside and _text(name) in patches._scope_names(around) or any(
        n.parent.type == "named_expression" and n.parent.child_by_field_name("name") == n for n in names_of(around, _text(name))
    )


def _is_builtin(name: Node) -> bool:
    """Whether nothing in the file gives the name of a builtin to anything else."""
    root = _root(name)
    return _text(name) not in patches._bindings(root) and not any(
        n.parent.type in ("assignment", "named_expression", "function_definition", "class_definition", "parameters", "as_pattern_target")
        and n.parent.child_by_field_name("right") != n and n.parent.child_by_field_name("value") != n
        for n in names_of(root, _text(name))
    )


def _truth(value: Value) -> bool | None:
    if value == ASKED:
        return True
    return bool(value[1]) if value is not None and value[0] == "const" else None


def answers(
    fake: Node, is_real: Callable[[Node], bool], named: bool, key: str, string: Callable[[Node], str | None] = lambda _: None
) -> tuple[set[Value], set[Given], bool, bool] | None:
    """What ``fake`` answers for the flag ``key``, its first argument, when that was handed over
    (``named``) or was not, what it asked of the names handed over, whether it compared it with one
    name, and whether it logs or prints. ``string`` reads a constant. ``None`` when that cannot be told. An answer given after the real accessor raised is left out."""
    taken = parameters(fake)
    if not taken or taken[0][0] or fake.children[0].type == "async" or any(n.type in ("yield", "await") for n in mock_stubs._walk(fake)):
        return None
    body = fake.child_by_field_name("body")
    handed = ("argument_list", "list_splat", "dictionary_splat", "keyword_argument")
    if any(not only_read(use) and use.parent.type not in handed for _, name, _ in taken[1:] for use in names_of(body, name)):
        return None
    reader = _Reader(fake, is_real, named, key, string)
    env: _Env = {name: ("own", None) for _, name, _ in taken}
    env[taken[0][1]] = ASKED
    try:
        ends = reader.lone(body, env) if fake.type == "lambda" else reader.run(statements(body), env)
    except CannotTell:
        return None
    kept = [(how, value) for how, value, at in ends if named or _LOST not in at]
    if not named and any(how != "return" for how, _ in kept):
        return None
    return {value for how, value in kept if how == "return"}, reader.asked, reader.compares, reader.tells
