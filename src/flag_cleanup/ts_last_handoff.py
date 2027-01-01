"""A shared value a test hands to a setter once it has asserted everything.

``setFlags(FLAGS_ON);`` as the end of a test decides none of its assertions,
so the test does not depend on the value (:mod:`flag_cleanup.ts_shared_pins`).
That holds only where the order is certain, so
:meth:`Handoffs.after_every_assertion` answers yes only when all of it is known, and no otherwise:

* the test is a plain one (not ``.each``), and the value is the sole argument
  of a setter called as a statement of the test's own body, alone or as the
  whole body of an ``act`` from Testing Library or React;
* every later statement is another such call, ``cleanup()`` from
  Testing Library, or a call on ``vi``/``jest``;
* nothing before it can assert later: the file asserts nowhere but directly in
  tests, or in the callback of a ``waitFor`` that is awaited; ``waitFor``,
  ``findBy…``, ``.then`` and ``.resolves``/``.rejects`` are awaited, and so is
  every call to something this file does not show;
* an ``afterEach``/``afterAll`` calls only what a later statement may, and no
  other hook can return a clean-up of its own;
* no ``async`` function runs unawaited before it;
* no later test sees the value: each variable the setter writes is declared in
  the test, or a ``beforeEach`` that runs for the test gives it a new value.

A setter is a name ``set…`` the file declares, and every value it is given is
a function that only assigns plain names and calls setters, the second name of
a ``useState`` pair, or another setter.
"""

from __future__ import annotations

import re

from tree_sitter import Node

from flag_cleanup import ts_shared_pins, ts_tests
from flag_cleanup.ts_syntax import _walk

_FUNCTIONS = frozenset(
    {"arrow_function", "function_expression", "function", "function_declaration", "method_definition",
     "generator_function", "generator_function_declaration"}
)
_SETTER = re.compile(r"^set[A-Z]\w*$")
_ASSERTS = re.compile(r"^(?:expect|assert)")
#: Members and functions whose promise has to be awaited before the next line.
_WAITS = re.compile(r"^(?:waitFor\w*|find(?:All)?By\w+|then|catch|finally|resolves|rejects)$")
_RUNNERS = frozenset({"vi", "jest"})
#: What a setter does not do: it would run code this file does not show, or
#: write to an object whose own accessor does.
_NOT_IN_A_SETTER = frozenset(
    {"new_expression", "await_expression", "yield_expression", "throw_statement", "member_expression",
     "subscript_expression", "augmented_assignment_expression", "update_expression"}
)
_BUILTINS = frozenset({"Object", "Array", "JSON", "Math", "String", "Number", "Boolean", "Promise", "Symbol"})


class _Names:
    """What the file says about the names it calls."""

    def __init__(self, root: Node, data: bytes) -> None:
        self.root, self.data = root, data
        self.scopes = ts_shared_pins.Scopes(root, data)
        self._setters: dict[str, bool] = {}
        self._written: dict[str, set[tuple[str, int]] | None] = {}
        self.homes: dict[int, Node] = {}  # the blocks `written` names
        self.library: set[str] = set()  # Testing Library's names
        self.react: set[str] = set()
        self.imported: set[str] = set()
        self.parameters: set[str] = set()
        self.states: set[str] = set()  # `useState` setters
        self.values: dict[str, list[Node | None]] = {}  # None: a value not read here
        # Imports first: the walk is not in source order.
        for node in _walk(root):
            if node.type == "import_statement":
                source = node.child_by_field_name("source")
                module = ts_tests._literal_text(source, data) if source is not None else None
                for spec in _walk(node):
                    if spec.type != "import_specifier":
                        if spec.type == "identifier" and spec.parent.type != "import_specifier":
                            self.imported.add(self.text(spec))
                        continue
                    alias = spec.child_by_field_name("alias")
                    name = self.text(spec.child_by_field_name("name"))
                    self.imported.add(self.text(alias) if alias is not None else name)
                    if alias is None and module is not None:
                        if module.startswith("@testing-library/"):
                            self.library.add(name)
                        elif module == "react":
                            self.react.add(name)
        for node in _walk(root):
            if node.type in _FUNCTIONS:
                for part in ("parameters", "parameter"):
                    held = node.child_by_field_name(part)
                    if held is not None:
                        self.parameters |= self.bound(held)
                name = node.child_by_field_name("name")
                if node.type == "function_declaration" and name is not None:
                    self.values.setdefault(self.text(name), []).append(node)
            elif node.type == "variable_declarator":
                target, value = node.child_by_field_name("name"), node.child_by_field_name("value")
                if target is None:
                    continue
                if target.type == "identifier":
                    if value is not None:
                        self.values.setdefault(self.text(target), []).append(value)
                    continue
                state = self.state_setter(target, value)
                for name in self.bound(target):
                    if name != state:
                        self.values.setdefault(name, []).append(None)
                if state is not None:
                    self.values.setdefault(state, [])
                    self.states.add(state)
            elif node.type in ("assignment_expression", "augmented_assignment_expression"):
                target = node.child_by_field_name("left")
                plain = node.type == "assignment_expression" and target is not None and target.type == "identifier"
                if plain:
                    self.values.setdefault(self.text(target), []).append(node.child_by_field_name("right"))
                elif target is not None and target.type != "member_expression":
                    for name in self.bound(target):
                        self.values.setdefault(name, []).append(None)

    def text(self, node: Node) -> str:
        return ts_tests._text(node, self.data)

    def bound(self, node: Node) -> set[str]:
        return {
            self.text(n) for n in _walk(node) if n.type in ("identifier", "shorthand_property_identifier_pattern")
        }

    def state_setter(self, target: Node, value: Node | None) -> str | None:
        """``set`` of ``const [state, set] = useState(…)``, ``useState`` React's."""
        if target.type != "array_pattern" or value is None or value.type != "call_expression":
            return None
        callee = value.child_by_field_name("function")
        names = target.named_children
        if (
            callee is None or self.text(callee) != "useState" or "useState" not in self.react
            or len(names) != 2 or names[1].type != "identifier"
        ):
            return None
        return self.text(names[1])

    def setter(self, name: str) -> bool:
        """Calling ``name`` runs nothing that asserts, as the file shows."""
        if name not in self._setters:
            self._setters[name] = self._is_setter(name, frozenset())
        return self._setters[name]

    def _is_setter(self, name: str, seen: frozenset[str]) -> bool:
        if name in seen:
            return True
        if name in self.imported or name in self.parameters:
            return False
        values = self.values.get(name)
        if values is None or not values and name not in self.states:
            return False
        for value in values:
            if value is None:
                return False
            if value.type == "identifier":
                if not self._is_setter(self.text(value), seen | {name}):
                    return False
            elif value.type in _FUNCTIONS:
                for node in _walk(value):
                    if node.type in _NOT_IN_A_SETTER:
                        return False
                    if node.type == "assignment_expression" and node.child_by_field_name("left").type != "identifier":
                        return False
                    if node.type != "call_expression":
                        continue
                    callee = node.child_by_field_name("function")
                    if (
                        callee is None or callee.type != "identifier"
                        or not self._is_setter(self.text(callee), seen | {name})
                    ):
                        return False
            else:
                return False
        return True

    def written(self, name: str) -> set[tuple[str, int]] | None:
        """The variables, by name and declaring block, that calling the setter
        ``name`` writes; ``None`` when one is not declared in this file."""
        if name not in self._written:
            self._written[name] = self._writes(name, frozenset())
        return self._written[name]

    def _writes(self, name: str, seen: frozenset[str]) -> set[tuple[str, int]] | None:
        found: set[tuple[str, int]] = set()
        for value in self.values.get(name, ()) if name not in seen else ():
            inner = [self.text(value)] if value.type == "identifier" else []
            for node in _walk(value) if value.type in _FUNCTIONS else ():
                if node.type == "call_expression":
                    inner.append(self.text(node.child_by_field_name("function")))
                if node.type != "assignment_expression":
                    continue
                target = self.text(node.child_by_field_name("left"))
                home = self.scopes.home(target, node)
                if home is None:
                    return None
                if not ts_tests._contains(value, home):
                    self.homes[home.id] = home
                    found.add((target, home.id))
            for other in inner:
                more = self._writes(other, seen | {name})
                if more is None:
                    return None
                found |= more
        return found

    def runs_async(self, node: Node) -> bool:
        """``node``, called or handed over, is or names an ``async`` function."""
        if node.type == "identifier":
            return any(v is not None and v.type in _FUNCTIONS and _async(v) for v in self.values.get(self.text(node), ()))
        return node.type in _FUNCTIONS and _async(node)


def _async(function: Node) -> bool:
    return any(child.type == "async" for child in function.children)


def _plain(node: Node) -> list[Node]:
    return [c for c in node.named_children if c.type != "comment"]


def _statement_call(statement: Node) -> Node | None:
    """The call ``statement`` is, awaited or not."""
    if statement.type != "expression_statement" or len(_plain(statement)) != 1:
        return None
    inner = _plain(statement)[0]
    if inner.type == "await_expression" and _plain(inner):
        inner = _plain(inner)[0]
    return inner if inner.type == "call_expression" else None


def _setter_call(call: Node | None, names: _Names) -> Node | None:
    """The sole argument of ``set…(x)``, alone or as all an ``act`` runs."""
    if call is None:
        return None
    callee, arguments = call.child_by_field_name("function"), call.child_by_field_name("arguments")
    if callee is None or callee.type != "identifier" or arguments is None or len(_plain(arguments)) != 1:
        return None
    name, argument = names.text(callee), _plain(arguments)[0]
    if name == "act" and name in names.library | names.react:
        body = argument.child_by_field_name("body") if argument.type == "arrow_function" else None
        if body is not None and body.type == "statement_block":
            inside = _plain(body)
            return _setter_call(_statement_call(inside[0]), names) if len(inside) == 1 else None
        return _setter_call(body, names) if body is not None and body.type == "call_expression" else None
    if not _SETTER.match(name) or not names.setter(name):
        return None
    return argument if not any(n.type in ("call_expression", "new_expression") for n in _walk(argument)) else None


def _harmless(statement: Node, names: _Names) -> bool:
    """A statement that asserts nothing: a setter's call, a clean-up, or a
    call on the test runner's own object."""
    call = _statement_call(statement)
    if call is None:
        return False
    if _setter_call(call, names) is not None:
        return True
    callee, arguments = call.child_by_field_name("function"), call.child_by_field_name("arguments")
    if callee is None or arguments is None or _plain(arguments):
        return False
    if callee.type == "identifier":
        return names.text(callee) in ({"cleanup"} & names.library)
    owner = callee.child_by_field_name("object") if callee.type == "member_expression" else None
    return owner is not None and names.text(owner) in _RUNNERS and names.text(owner) not in names.values


def _awaited(node: Node) -> bool:
    """The promise ``node`` gives is awaited where it is made: nothing but the
    rest of its member and call chain stands between it and the ``await``."""
    child, up = node, node.parent
    while up is not None:
        if up.type == "await_expression":
            return True
        chained = (
            up.type == "member_expression" and up.child_by_field_name("object") == child
            or up.type == "call_expression" and up.child_by_field_name("function") == child
            or up.type == "parenthesized_expression"
        )
        if not chained:
            return False
        child, up = up, up.parent
    return False


def _owner(callee: Node) -> Node:
    """The name a chain of members and calls starts from."""
    while True:
        inner = callee.child_by_field_name("object") or callee.child_by_field_name("function")
        if inner is None and callee.type in ("parenthesized_expression", "await_expression", "non_null_expression"):
            inner = _plain(callee)[0] if _plain(callee) else None
        if inner is None:
            return callee
        callee = inner


def _asserts_in_order(root: Node, names: _Names, tests: list[Node]) -> bool:
    """Every assertion of the file runs where its test reaches it: directly
    in the test's body, or in the callback of a ``waitFor`` awaited there."""
    bodies = {b.id for t in tests for b in _walk(t.child_by_field_name("arguments")) if b.parent.type in _FUNCTIONS
              and b.parent.parent == t.child_by_field_name("arguments")}
    for node in _walk(root):
        if node.type != "call_expression":
            continue
        callee = node.child_by_field_name("function")
        if callee is None or not _ASSERTS.match(names.text(_owner(callee))):
            continue
        up = node.parent
        while up is not None and up.id not in bodies:
            if up.type in _FUNCTIONS:
                call = up.parent.parent if up.parent is not None and up.parent.type == "arguments" else None
                called = call.child_by_field_name("function") if call is not None else None
                if (
                    called is None or names.text(called) != "waitFor" or "waitFor" not in names.library
                    or not _awaited(call)
                ):
                    return False
            up = up.parent
        if up is None:
            return False
    return True


def _settled(scope: Node, names: _Names, seen: set[int]) -> bool:
    """Nothing ``scope`` calls can still be running once its line is done."""
    for node in _walk(scope):
        if node.type == "member_expression":
            prop = node.child_by_field_name("property")
            if prop is not None and _WAITS.match(names.text(prop)) and not _awaited(node):
                return False
        if node.type not in ("call_expression", "new_expression"):
            continue
        callee = node.child_by_field_name("function") or node.child_by_field_name("constructor")
        if callee is None:
            return False
        start = _owner(callee)
        name = names.text(start)
        values = names.values.get(name) if start.type == "identifier" else None
        shown = bool(values) and None not in values and name not in names.imported | names.parameters
        if _awaited(node):
            # What an awaited function of this file starts can outlive it.
            if shown and not _values_settled(values, names, seen):
                return False
            continue
        arguments = node.child_by_field_name("arguments")
        if arguments is not None and any(names.runs_async(argument) for argument in _plain(arguments)):
            return False
        if start.type != "identifier":
            # A method of a literal (`[1].map`) runs a callback judged on its own.
            if start.type not in ("array", "string", "template_string", "object", "number", "regex"):
                return False
            continue
        if _WAITS.match(name):
            return False
        if name in names.library | names.react | names.states or name in _RUNNERS | _BUILTINS or name == "expect":
            continue
        if not shown:
            return False
        # `api.load()`: whichever of the object's functions it calls.
        if any(n.type in _FUNCTIONS and _async(n) for v in values for n in (_walk(v) if callee != start else [v])):
            return False
        if not _values_settled(values, names, seen):
            return False
    return True


def _values_settled(values: list[Node], names: _Names, seen: set[int]) -> bool:
    for value in values:
        if value.id not in seen:
            seen.add(value.id)
            if not _settled(value, names, seen):
                return False
    return True


class Handoffs:
    """:meth:`after_every_assertion` for the reads of one file. What depends
    on the file alone is worked out once, when first asked."""

    def __init__(self, root: Node, data: bytes) -> None:
        self.root, self.data = root, data
        self._names: _Names | None = None
        self._ordered: bool | None = None
        self._hooks: list[Node] = []
        self._known: set[int] = set()  # functions found settled

    def after_every_assertion(self, read: Node, test: Node) -> bool:
        """Whether ``read``, inside ``test``, is handed to a setter after every
        assertion the test makes or can still make, and seen by no later test."""
        callee = test.child_by_field_name("function")
        if callee is None or not ts_tests._is_test_callee(callee, self.data):
            return False
        from flag_cleanup.ts_branch_tests import _body_statements

        statements = [s for s in _body_statements(test) or [] if s.type != "comment"]
        at = next((n for n, s in enumerate(statements) if ts_tests._contains(s, read)), None)
        call = _statement_call(statements[at]) if at is not None else None
        if call is None:
            return False
        if self._names is None:
            self._names = _Names(self.root, self.data)
        names = self._names
        if _setter_call(call, names) != read or not all(_harmless(s, names) for s in statements[at + 1 :]):
            return False
        if self._ordered is None:
            self._ordered = self._file_in_order(names)
        if not self._ordered or not self._contained(read, test, names):
            return False
        seen = set(self._known)
        if not all(_settled(s, names, seen) for s in statements[:at]):
            return False
        self._known = seen
        return True

    def _file_in_order(self, names: _Names) -> bool:
        """Every assertion of the file runs where its test reaches it, and no
        hook asserts, starts something it does not wait for, or returns a
        clean-up."""
        titled = [
            node for node, callee, _t in ts_tests._titled_tests(self.root, self.data, parametrised=True)
            if "describe" not in callee.split(".")[0]
        ]
        if not _asserts_in_order(self.root, names, titled):
            return False
        for node in _walk(self.root):
            if node.type != "call_expression" or not ts_tests._is_hook(node, self.data):
                continue
            arguments = _plain(node.child_by_field_name("arguments"))
            body = arguments[0].child_by_field_name("body") if arguments and arguments[0].type in _FUNCTIONS else None
            if body is None:
                return False
            self._hooks.append(node)
            if names.text(node.child_by_field_name("function")).split(".")[-1].startswith("after"):
                asserts_none = (
                    all(_harmless(s, names) for s in _plain(body)) if body.type == "statement_block"
                    else _harmless_call(body, names)
                )
                if not asserts_none:
                    return False
            elif not _settled(body, names, set()) or _returns_a_cleanup(body, names):
                return False
        return True

    def _contained(self, read: Node, test: Node, names: _Names) -> bool:
        """The next test cannot see what the setter around ``read`` wrote."""
        call = read.parent
        while call.type != "call_expression":
            call = call.parent
        written = names.written(names.text(call.child_by_field_name("function")))
        if written is None:
            return False
        left = {(name, home) for name, home in written if not ts_tests._contains(test, names.homes[home])}
        for hook in self._hooks if left else ():
            if names.text(hook.child_by_field_name("function")) != "beforeEach":
                continue
            group = hook.parent.parent if hook.parent is not None else None
            if hook.parent.type != "expression_statement" or group is None or not ts_tests._contains(group, test):
                continue
            if group.type != "program" and not _group_body(group, self.data):
                continue
            body = _plain(hook.child_by_field_name("arguments"))[0].child_by_field_name("body")
            for statement in _plain(body) if body.type == "statement_block" else [body]:
                left -= self._reset(statement, names)
        return not left

    def _reset(self, statement: Node, names: _Names) -> set[tuple[str, int]]:
        """The variables a hook's ``flags = {};`` or ``setFlags({});`` gives a
        value that does not depend on the one before."""
        inner = _plain(statement)[0] if statement.type == "expression_statement" else statement
        if inner.type == "assignment_expression":
            target, value = inner.child_by_field_name("left"), inner.child_by_field_name("right")
            home = names.scopes.home(names.text(target), inner) if target.type == "identifier" else None
            written = {(names.text(target), home.id)} if home is not None else set()
        elif inner.type == "call_expression" and (value := _setter_call(inner, names)) is not None:
            callee = inner.child_by_field_name("function")
            written = names.written(names.text(callee)) or set() if names.text(callee) != "act" else set()
        else:
            return set()
        used = {names.text(n) for n in _walk(value) if n.type in ("identifier", "shorthand_property_identifier")}
        return {(name, home) for name, home in written if name not in used}


def _group_body(block: Node, data: bytes) -> bool:
    """``block`` is the body of a ``describe`` callback."""
    function = block.parent
    call = function.parent.parent if function is not None and function.parent is not None else None
    return function.type in _FUNCTIONS and call is not None and ts_tests._is_describe(call, data)


def _returns_a_cleanup(body: Node, names: _Names) -> bool:
    """What a hook returns can be a function, which the runner calls after the
    test: anything but a call on a library's or the runner's own object, or a
    setter given an object."""
    if body.type != "statement_block":
        returned = [body]
    else:
        returned = []
        stack = list(body.named_children)
        while stack:
            node = stack.pop()
            if node.type == "return_statement":
                returned += _plain(node)
            elif node.type not in _FUNCTIONS:
                stack.extend(node.named_children)
    for value in returned:
        if value.type == "await_expression" and _plain(value):
            value = _plain(value)[0]
        if value.type == "assignment_expression":
            value = value.child_by_field_name("right")
        if value.type in ("object", "array", "string", "number", "true", "false", "null", "undefined"):
            continue
        given = _setter_call(value, names) if value.type == "call_expression" else None
        if given is not None and given.type == "object":
            continue
        start = names.text(_owner(value.child_by_field_name("function"))) if value.type == "call_expression" else None
        if start is None or start not in names.library | _RUNNERS or start in names.values:
            return True
    return False


def _harmless_call(call: Node, names: _Names) -> bool:
    """``afterEach(() => cleanup())``."""
    if call.type != "call_expression":
        return False
    callee = call.child_by_field_name("function")
    return callee is not None and names.text(callee) in ({"cleanup"} & names.library)
