"""A test whose whole subject is the removed flag's own wrapper goes with it.

A keyless wrapper of the flag (``getFlags().isAttioWebhookDedupeEnabled(id)``,
whose body is ``client.isEnabled('attio-webhook-dedupe', …)``) has its read
folded whether the wrapper stays or goes. A unit test of the accessor package
that calls it and then asserts ``expect(unleash.isEnabled).toHaveBeenCalledWith(
'attio-webhook-dedupe', …)`` asserts the read this removal folds away, so it
would fail once the run is done. Such a test is about the removed flag and
nothing else, so it is deleted and listed, like a test of the removed branch.

The rule is a closed whitelist over one ``it``/``test`` block. It goes only
when every statement of its body is one of:

* ``vi.resetModules()``;
* ``const { a, b } = await import('<specifier>')`` (the module under test), and
  a bare call of one of those names with literal arguments (``await
  initialize()``);
* an assignment of a literal to a property of an outer name
  (``mockEnvs.NANGO_FLAG_PROVIDER = 'unleash'``);
* ``const [x] = <outer name>`` and an ``if (!x) { throw new Error('…') }``;
* a stub call on that ``x`` (``x.isEnabled.mockReturnValue(true)``), literal
  arguments;
* an assertion ``expect(<call of the wrapper>)…`` whose matchers are the plain
  ones (no snapshot), or ``expect(<member chain of x>).toHaveBeenCalledWith(
  '<the key>', <literals>)``.

It calls nothing else, so no other wrapper, flag or helper is in it: the key
and the wrapper are the whole test. A block mixing in anything (another
wrapper's call, a computed value, a helper, a second subject) is left, and
the run refuses it as before.

What the deleted test wrote outside itself must not matter to the tests that
stay, so the file must hold:

* a ``beforeEach`` or ``afterEach`` on every path to the test that assigns each
  property the test assigned (``mockEnvs.X = …``) and empties each outer array
  it reads an instance from (``arr.length = 0``);
* ``vi.resetModules()`` in such a hook, when the test imports the module;
* no ``afterAll``, no matcher the file defines (``expect.extend``), no snapshot
  matcher, and no hook that counts tests (``++``, ``+=``, a member call on
  state it did not declare);
* at least one test WITH a body left in the file (a ``todo`` does not count).

Every wrapper call must resolve, through the file's import (static, or
``import('<literal>')``, resolved the way every other TS pass resolves one), to a
module that declares or re-exports a name through which the folded wrapper's object
can be reached: a property name alone never counts. The key is a string-literal node
equal to it, never a substring. Every matcher argument is a literal. A write
the test makes must be undone for every LATER test: by an ``afterEach`` on the
deleted test's own path, or a ``beforeEach`` whose block encloses every later
test. A stub (``mockReturnValue``/``mockResolvedValue``) is reset-free only when every
push onto the array it reads from pushes one object literal (itself, or a ``const``
of its function handed out only by the push and a return) whose member is a
``vi.fn(…)`` written as a property value with no spread after it, the function
making it reads no binding of the file but imports, ``const``s bound to literals
and the array, nothing assigns to that member, and nothing calls ``.call``/
``.apply`` on a ``push``. Otherwise a hook reaching every later test must call
``resetAllMocks`` (``restoreAllMocks`` suffices only for a ``spyOn``).
``expect``/``vi`` must be the runner's. Every ``it``/``test``/``describe`` must be
the base of a call chain whose last call has an inline function, or the order of
the tests cannot be read and the test stays.

No import is followed. The names through which the folded wrapper's object can be
reached (``Prepass._prove``) are read in EVERY text file of the checkout: each
occurrence must be an import/export specifier, a call whose result is used only as the
object of a literal-name read, or a namespace member of that kind; a string naming a
module of the proof must be an import source; a file type the run does not parse that
holds a name keeps the test. A name assembled at run time is a documented limit.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field

from tree_sitter import Node

from flag_cleanup import mock_stubs, ts_isolation, ts_new, ts_scope, ts_syntax, ts_tests

logger = logging.getLogger(__name__)

#: The ``test_doubles`` kind of a test this pass deleted (reported as a deleted test).
WRAPPER_TEST = "wrapper test"

_SUFFIXES = (".ts", ".mts", ".cts", ".tsx", ".js", ".jsx", ".mjs", ".cjs")
_MATCHERS = frozenset(
    {
        "not", "resolves", "rejects", "toBe", "toEqual", "toStrictEqual", "toBeTruthy", "toBeFalsy",
        "toHaveBeenCalled", "toHaveBeenCalledTimes", "toHaveBeenCalledWith", "toHaveBeenLastCalledWith",
        "toHaveBeenNthCalledWith",
    }
)
_CALLED_WITH = frozenset({"toHaveBeenCalledWith", "toHaveBeenLastCalledWith"})
_STUBBING = frozenset({"mockReturnValue", "mockResolvedValue", "mockReturnValueOnce", "mockResolvedValueOnce"})
_HOOKS = frozenset({"beforeEach", "afterEach"})
_PLAIN = frozenset({"string", "number", "true", "false", "null", "undefined"})


def _text(node: Node | None) -> str:
    return "" if node is None else node.text.decode("utf-8", "replace")


def _walk(node: Node):
    stack = [node]
    while stack:
        current = stack.pop()
        yield current
        stack.extend(reversed(current.children))


def _named(node: Node) -> list[Node]:
    return [c for c in node.named_children if c.type != "comment"]


def _literal(node: Node | None) -> bool:
    """A literal, or an object/array of literals: no call, no name, no spread."""
    if node is None:
        return False
    if node.type in _PLAIN:
        return True
    if node.type == "template_string":
        return not any(c.type == "template_substitution" for c in node.named_children)
    if node.type == "array":
        return all(_literal(c) for c in _named(node))
    if node.type == "object":
        for pair in _named(node):
            if pair.type != "pair":
                return False
            key = pair.child_by_field_name("key")
            if key is None or key.type not in ("property_identifier", "string"):
                return False
            if not _literal(pair.child_by_field_name("value")):
                return False
        return True
    return False


def _string(node: Node | None) -> str | None:
    if node is None or node.type != "string":
        return None
    parts = node.named_children
    if not parts:
        return ""
    if len(parts) != 1 or parts[0].type != "string_fragment":
        return None
    return _text(parts[0])


def _chain(node: Node) -> tuple[Node, list[str]]:
    """``(root, member names)`` of ``a.b.c`` or a call chain ``a.b(…).c``."""
    members: list[str] = []
    while True:
        if node.type == "member_expression":
            members.append(_text(node.child_by_field_name("property")))
            obj = node.child_by_field_name("object")
            if obj is None:
                break
            node = obj
        elif node.type == "call_expression":
            fn = node.child_by_field_name("function")
            if fn is None:
                break
            node = fn
        elif node.type in ("await_expression", "parenthesized_expression", "non_null_expression"):
            inner = _named(node)
            if len(inner) != 1:
                break
            node = inner[0]
        else:
            break
    return node, members[::-1]


def _unwrap(node: Node) -> Node:
    while node.type in ("await_expression", "parenthesized_expression", "non_null_expression") and len(_named(node)) == 1:
        node = _named(node)[0]
    return node


@dataclass
class _Verdict:
    ok: bool
    reason: str = ""
    #: Outer property paths the test assigned.
    writes: set[str] = field(default_factory=set)
    #: Outer names an instance was read from.
    arrays: set[str] = field(default_factory=set)
    imports: bool = False
    #: ``(array, member)`` of each ``x.member.mockReturnValue(..)``, ``x`` read from ``array``.
    stubs: set[tuple[str, str]] = field(default_factory=set)


def _classify(
    body: Node, flag_key: str, wrappers: frozenset[str], reach, bound: dict[str, frozenset[str]]
) -> _Verdict:
    """Whether every statement of ``body`` is one the whitelist names."""
    verdict = _Verdict(True)
    modfns: dict[str, frozenset[str]] = dict(bound)
    outer_locals: dict[str, str] = {}
    subjects: set[str] = set()
    seen = {"wrapper": False, "key": False}

    def fail(why: str) -> _Verdict:
        return _Verdict(False, why)

    def wrapper_call(node: Node) -> bool:
        """``<modfn>().<wrapper>(literals)``, awaited or not."""
        node = _unwrap(node)
        if node.type != "call_expression":
            return False
        fn = node.child_by_field_name("function")
        args = node.child_by_field_name("arguments")
        if fn is None or fn.type != "member_expression" or args is None:
            return False
        if _text(fn.child_by_field_name("property")) not in wrappers:
            return False
        if not all(_literal(a) for a in _named(args)):
            return False
        obj = fn.child_by_field_name("object")
        if obj is None or obj.type != "call_expression":
            return False
        inner = obj.child_by_field_name("function")
        inner_args = obj.child_by_field_name("arguments")
        return (
            inner is not None and inner.type == "identifier" and _text(inner) in modfns
            and _text(fn.child_by_field_name("property")) in modfns[_text(inner)]
            and inner_args is not None and not _named(inner_args)
        )

    def assertion(statement: Node) -> str | None:
        top = _unwrap(_named(statement)[0])
        if top.type != "call_expression":
            return "an expression that is no call"
        root, members = _chain(top)
        if root.type != "identifier" or _text(root) != "expect":
            return "an expression that is no assertion"
        if not members or any(m not in _MATCHERS for m in members):
            return "a matcher the whitelist does not name"
        # Down the chain to the `expect(<subject>)` call.
        node = top
        while node.type in ("call_expression", "member_expression"):
            inner = node.child_by_field_name("function") if node.type == "call_expression" else node.child_by_field_name("object")
            if inner is None:
                break
            if node.type == "call_expression" and inner.type == "identifier":
                break
            node = inner
        if node.type != "call_expression":
            return "an assertion it cannot read"
        arguments = node.child_by_field_name("arguments")
        subject_args = _named(arguments) if arguments is not None else []
        if len(subject_args) != 1:
            return "an assertion it cannot read"
        subject = subject_args[0]
        chain_node = top
        while chain_node.type == "call_expression":
            fn = chain_node.child_by_field_name("function")
            if fn is None or fn.type != "member_expression":
                break
            matcher_args = chain_node.child_by_field_name("arguments")
            if matcher_args is not None and not all(_literal(a) for a in _named(matcher_args)):
                return "a matcher argument that is not a literal"
            chain_node = fn.child_by_field_name("object") or chain_node
        matcher = members[-1]
        if matcher in _CALLED_WITH or matcher == "toHaveBeenNthCalledWith":
            args = _named(top.child_by_field_name("arguments") or top)
            first = args[1] if matcher == "toHaveBeenNthCalledWith" and len(args) > 1 else (args[0] if args else None)
            if _string(first) != flag_key:
                return "a call assertion that is not about the key"
            if not all(_literal(a) for a in args if a != first):
                return "a call assertion with a value it cannot read"
            sroot, _smembers = _chain(subject)
            if sroot.type != "identifier" or _text(sroot) not in outer_locals:
                return "a call assertion on something that is not a provider stub of the test"
            seen["key"] = True
            return None
        if wrapper_call(subject):
            seen["wrapper"] = True
            return None
        inner = _unwrap(subject)
        if inner.type == "identifier" and _text(inner) in subjects:
            return None
        return "an assertion about something other than the wrapper's result or the key"

    for statement in _named(body):
        kind = statement.type
        if kind == "expression_statement":
            expr = _named(statement)[0] if _named(statement) else None
            if expr is None:
                return fail("an empty statement")
            inner = _unwrap(expr)
            if inner.type == "assignment_expression":
                left, right = inner.child_by_field_name("left"), inner.child_by_field_name("right")
                if left is None or left.type != "member_expression" or not _literal(right):
                    return fail("an assignment it cannot read")
                root, _members = _chain(left)
                if root.type != "identifier":
                    return fail("an assignment it cannot read")
                verdict.writes.add(_text(left).replace(" ", ""))
                continue
            if inner.type == "call_expression":
                root, members = _chain(inner)
                args = inner.child_by_field_name("arguments")
                literal_args = args is not None and all(_literal(a) for a in _named(args))
                if root.type == "identifier" and _text(root) == "vi" and members == ["resetModules"] and args is not None and not _named(args):
                    verdict.imports = True
                    continue
                if root.type == "identifier" and _text(root) == "expect":
                    why = assertion(statement)
                    if why is not None:
                        return fail(why)
                    continue
                if root.type == "identifier" and _text(root) in modfns and not members and literal_args:
                    continue
                if (
                    root.type == "identifier" and _text(root) in outer_locals and members
                    and members[-1] in _STUBBING and literal_args
                ):
                    verdict.stubs.add((outer_locals[_text(root)], members[0] if len(members) == 2 else ""))
                    continue
                return fail("a call that is not the wrapper, its module or a provider stub")
            return fail("a statement the whitelist does not name")
        if kind == "lexical_declaration":
            if not any(c.type == "const" for c in statement.children):
                return fail("a `let` declaration")
            for declarator in _named(statement):
                if declarator.type != "variable_declarator":
                    return fail("a declaration it cannot read")
                name, value = declarator.child_by_field_name("name"), declarator.child_by_field_name("value")
                if name is None or value is None:
                    return fail("a declaration it cannot read")
                inner = _unwrap(value)
                if name.type == "object_pattern" and value.type == "await_expression" and inner.type == "call_expression":
                    fn = inner.child_by_field_name("function")
                    args = inner.child_by_field_name("arguments")
                    if fn is not None and fn.type == "import" and args is not None and len(_named(args)) == 1 and _string(_named(args)[0]):
                        reached = reach(_string(_named(args)[0]) or "")
                        if not reached:
                            return fail("an import that does not lead to the wrapper the run folded")
                        for part in _named(name):
                            if part.type != "shorthand_property_identifier_pattern":
                                return fail("an import it cannot read")
                            modfns[_text(part)] = reached
                        verdict.imports = True
                        continue
                if name.type == "array_pattern" and inner.type == "identifier":
                    parts = _named(name)
                    if len(parts) != 1 or parts[0].type != "identifier":
                        return fail("a destructuring it cannot read")
                    outer_locals[_text(parts[0])] = _text(inner)
                    verdict.arrays.add(_text(inner))
                    continue
                if name.type == "identifier" and wrapper_call(value):
                    subjects.add(_text(name))
                    seen["wrapper"] = True
                    continue
                if name.type == "identifier" and _literal(value):
                    continue
                return fail("a declaration it cannot read")
            continue
        if kind == "if_statement":
            cond, then = statement.child_by_field_name("condition"), statement.child_by_field_name("consequence")
            if statement.child_by_field_name("alternative") is not None or cond is None or then is None:
                return fail("an `if` with an else")
            test = _unwrap(cond)
            ref = _unwrap(_named(test)[0]) if test.type == "unary_expression" and _named(test) else None
            if ref is None or ref.type != "identifier" or _text(ref) not in outer_locals:
                return fail("an `if` it cannot read")
            inside = _named(then) if then.type == "statement_block" else [then]
            if len(inside) != 1 or inside[0].type != "throw_statement":
                return fail("an `if` it cannot read")
            thrown = _named(inside[0])
            if len(thrown) != 1 or thrown[0].type != "new_expression":
                return fail("an `if` it cannot read")
            args = thrown[0].child_by_field_name("arguments")
            if args is None or not all(_literal(a) for a in _named(args)):
                return fail("an `if` it cannot read")
            continue
        return fail("a statement the whitelist does not name")
    if not (seen["wrapper"] and seen["key"]):
        return fail("it does not both call the wrapper and name the key")
    return verdict


@dataclass
class _Hook:
    kind: str
    #: The block (or program) the hook is declared in.
    container: Node
    paths: set[str] = field(default_factory=set)
    arrays: set[str] = field(default_factory=set)
    reset: bool = False
    #: ``resetAllMocks`` / ``restoreAllMocks`` (not ``clearAllMocks``).
    mocks: bool = False
    #: ``resetAllMocks`` only: it resets a ``vi.fn``; ``restoreAllMocks`` restores only spies.
    resets: bool = False
    #: Paths a direct statement of the hook assigns from literals (``a.b = 0``;
    #: ``a*`` for ``Object.assign(a, {…})``).
    direct: set[str] = field(default_factory=set)


_MOCK_RESETS = frozenset({"resetAllMocks", "restoreAllMocks"})


def _hook_facts(program: Node) -> tuple[bool, list[_Hook]]:
    """``(hazard, hooks)``: whether the file has an ``afterAll`` or a hook that
    counts tests, and every ``beforeEach``/``afterEach`` with what it undoes."""
    hazard = False
    found: list[_Hook] = []
    for node in _walk(program):
        if node.type != "call_expression":
            continue
        fn = node.child_by_field_name("function")
        if fn is None or fn.type != "identifier":
            continue
        name = _text(fn)
        if name == "afterAll":
            hazard = True
            continue
        if name not in _HOOKS:
            continue
        statement = node.parent
        container = statement.parent if statement is not None else None
        if container is None or container.type not in ("statement_block", "program"):
            hazard = True
            continue
        hook = _Hook(name, container)
        declared: set[str] = set()
        for n in _walk(node):
            if n.type == "variable_declarator":
                target = n.child_by_field_name("name")
                if target is not None:
                    declared.update(
                        _text(c) for c in _walk(target) if c.type in ("identifier", "shorthand_property_identifier_pattern")
                    )
        for n in _walk(node):
            if n.type in ("update_expression", "augmented_assignment_expression"):
                hazard = True
            elif n.type == "assignment_expression":
                left, right = n.child_by_field_name("left"), n.child_by_field_name("right")
                text = _text(left).replace(" ", "")
                if left is not None and left.type == "member_expression" and text.endswith(".length") and _text(right).strip() == "0":
                    hook.arrays.add(text[: -len(".length")])
                elif _literal(right) and left is not None and left.type in ("member_expression", "identifier"):
                    hook.paths.add(text)
                else:
                    hazard = True
            elif n.type == "call_expression":
                root, members = _chain(n)
                if root.type == "import":
                    continue
                if root.type != "identifier":
                    hazard = True
                elif _text(root) in ("vi", "jest"):
                    if members == ["resetModules"]:
                        hook.reset = True
                    elif len(members) == 1 and members[0] in _MOCK_RESETS:
                        hook.mocks = True
                        hook.resets = hook.resets or members[0] == "resetAllMocks"
                elif _text(root) == "expect" or _text(root) in declared:
                    continue
                elif _text(root) == "Object" and members == ["assign"]:
                    continue
                elif members:
                    hazard = True  # `seen.push(...)`: a member call on state the hook did not declare
        callback = _body(node) if len(_named(node.child_by_field_name("arguments") or node)) == 1 else None
        callback = callback or next(
            (c for c in _named(node.child_by_field_name("arguments") or node) if c.type in ("arrow_function", "function_expression", "function")), None
        )
        block = callback.child_by_field_name("body") if callback is not None else None
        if block is not None and block.type == "statement_block":
            for statement in _named(block):
                expr = _named(statement)[0] if statement.type == "expression_statement" and _named(statement) else None
                if expr is None:
                    continue
                if expr.type == "assignment_expression" and _literal(expr.child_by_field_name("right")):
                    hook.direct.add(_text(expr.child_by_field_name("left")).replace(" ", ""))
                elif expr.type == "call_expression":
                    root, members = _chain(expr)
                    args = _named(expr.child_by_field_name("arguments") or expr)
                    if root.type == "identifier" and _text(root) == "Object" and members == ["assign"] and len(args) == 2 and _literal(args[1]):
                        hook.direct.add(_text(args[0]).replace(" ", "") + "*")
        found.append(hook)
    return hazard, found


def _encloses(outer: Node, inner: Node) -> bool:
    return outer.start_byte <= inner.start_byte and inner.end_byte <= outer.end_byte


_FUNCTIONS = ("arrow_function", "function_expression", "function", "function_declaration", "method_definition")
_ORDER = {"fresh": 0, "spy": 1, "unknown": 2}


def _mock_kind(node: Node | None) -> str:
    """``fresh`` for an inline ``vi.fn(..)``/``jest.fn(..)``, ``spy`` for ``spyOn``."""
    if node is None or node.type != "call_expression":
        return "unknown"
    root, members = _chain(node)
    if root.type == "identifier" and _text(root) in ("vi", "jest") and len(members) == 1:
        if members[0] == "fn":
            return "fresh"
        if members[0] == "spyOn":
            return "spy"
    return "unknown"


_GLOBAL_OK = frozenset({"vi", "jest", "undefined", "NaN", "Infinity"})


def _bound_here(function: Node, name: str) -> bool:
    """Whether ``name`` is a parameter or a local of ``function``."""
    for n in _walk(function):
        if n.type in ("identifier", "shorthand_property_identifier_pattern") and _text(n) == name:
            parent = n.parent
            if parent is not None and (
                (parent.type == "variable_declarator" and parent.child_by_field_name("name") == n)
                or parent.type in ("required_parameter", "optional_parameter", "formal_parameters", "object_pattern", "array_pattern")
                or (parent.type == "arrow_function" and parent.child_by_field_name("parameter") == n)
            ):
                return True
    return False


def _top_binding(program: Node, name: str) -> Node | None:
    """The declarator or import of ``name`` anywhere in the file, or ``None`` (a global)."""
    for n in _walk(program):
        if n.type == "variable_declarator":
            target = n.child_by_field_name("name")
            if target is not None and any(
                c.type in ("identifier", "shorthand_property_identifier_pattern") and _text(c) == name for c in _walk(target)
            ):
                return n
        elif n.type in ("import_specifier", "import_clause", "namespace_import"):
            if any(c.type == "identifier" and _text(c) == name for c in _walk(n)):
                return n
        elif n.type in ("function_declaration", "class_declaration"):
            if _text(n.child_by_field_name("name")) == name:
                return n
    return None


_LOGICAL = ("&&", "||", "??")


def _outer_mutable(program: Node, function: Node, name: str, allowed: set[str]) -> bool:
    """Whether ``name`` is a binding of the file, outside ``function``, that is not an
    import, not a ``const`` bound to a literal and not allowed (a global is none)."""
    if name in _GLOBAL_OK or name in allowed or _bound_here(function, name):
        return False
    binding = _top_binding(program, name)
    if binding is None or binding.type in ("import_specifier", "import_clause", "namespace_import"):
        return False
    if binding.type == "variable_declarator":
        decl = binding.parent
        target = binding.child_by_field_name("name")
        if (
            decl is not None and any(c.type == "const" for c in decl.children) and target is not None
            and target.type == "identifier" and _literal(binding.child_by_field_name("value"))
        ):
            return False
    return True


def _mentions(node: Node, name: str) -> bool:
    return any(c.type == "identifier" and _text(c) == name for c in _walk(node))


def _has_fn_mock(node: Node) -> bool:
    for c in _walk(node):
        if c.type == "call_expression":
            root, members = _chain(c)
            if root.type == "identifier" and _text(root) in ("vi", "jest") and members and members[0] in ("fn", "spyOn"):
                return True
    return False


def _in_condition(use: Node, function: Node, instance: str) -> bool:
    """Whether ``use`` is an operand of a condition (an ``if`` test, a ternary test,
    a ``&&``/``||``/``??`` operand), the condition not naming ``instance``."""
    node = use
    while node.parent is not None and node != function:
        up = node.parent
        if up.type == "if_statement" and up.child_by_field_name("condition") == node:
            return not _mentions(node, instance)
        if up.type == "ternary_expression" and up.child_by_field_name("condition") == node:
            return not _mentions(node, instance)
        if up.type == "binary_expression" and _text(up.child_by_field_name("operator")) in _LOGICAL:
            return not _mentions(up, instance)
        if up.type in ("member_expression", "binary_expression", "unary_expression", "parenthesized_expression", "non_null_expression", "as_expression", "subscript_expression"):
            node = up
            continue
        return False
    return False


def _plain_call_argument(use: Node, function: Node, instance: str) -> bool:
    node = use
    while node.parent is not None and node.parent.type in ("member_expression", "non_null_expression", "as_expression", "parenthesized_expression"):
        if node.parent.type == "member_expression" and node.parent.child_by_field_name("object") != node:
            break
        node = node.parent
    up = node.parent
    if up is None or up.type != "arguments" or up.parent is None or up.parent.type != "call_expression":
        return False
    call = up.parent
    return not _mentions(call, instance) and not _has_fn_mock(call)


def _builds_fresh(program: Node, function: Node, instance: str, literal: Node, array: str, write_ok) -> bool:
    """The closed whitelist for the function that builds a stubbed object:

    * ``const <instance> = {…}`` is a statement of the function's own block, so
      it is built on every path that reaches a ``return`` after it;
    * ``instance`` appears only as ``return instance``, the argument of the one
      ``array.push(instance)``, the receiver of a member read or call, a
      declaration, or inside a property value of the literal itself (a closure
      of the object's own methods); never assigned, passed, spread, stored;
    * an outer mutable binding appears only as an operand of a condition, or a
      plain argument of a call that holds neither ``instance`` nor a ``vi.fn``;
    * every ``return`` of the function returns ``instance``, or a value with no
      ``vi.fn`` and no outer binding."""
    body = function.child_by_field_name("body")
    declarator = literal.parent
    if body is None or body.type != "statement_block" or declarator is None or declarator.parent is None:
        return False
    if declarator.parent.parent != body:
        return False
    values = [pair.child_by_field_name("value") for pair in _named(literal) if pair.type == "pair"]
    for n in _walk(function):
        if n.type != "identifier":
            continue
        name = _text(n)
        parent = n.parent
        if parent is None:
            continue
        if parent.type == "member_expression" and parent.child_by_field_name("property") == n:
            continue
        if parent.type == "pair" and parent.child_by_field_name("key") == n:
            continue
        if name == instance:
            if declarator.child_by_field_name("name") == n:
                continue
            nested = [f for f in _ancestors(n, function) if f.type in _FUNCTIONS]
            if nested and not any(_encloses(v, nested[0]) for v in values if v is not None):
                return False  # a closure of the call that is not one of the object's own
            if parent.type == "return_statement":
                continue
            if parent.type == "arguments" and parent.parent is not None and parent.parent.type == "call_expression":
                fn = parent.parent.child_by_field_name("function")
                if fn is not None and fn.type == "member_expression" and _text(fn.child_by_field_name("object")) == array and _text(fn.child_by_field_name("property")) == "push":
                    continue
                return False
            if parent.type in ("member_expression", "subscript_expression") and parent.child_by_field_name("object") == n:
                up = parent.parent
                if up is not None and up.type in ("assignment_expression", "augmented_assignment_expression") and up.child_by_field_name("left") == parent:
                    return False
                if up is not None and up.type == "update_expression":
                    return False
                continue
            return False
        if name == array:
            if parent.type == "member_expression" and parent.child_by_field_name("object") == n and _text(parent.child_by_field_name("property")) == "push":
                continue
            return False
        if _outer_mutable(program, function, name, {array}):
            top = n
            while top.parent is not None and top.parent.type in ("member_expression", "subscript_expression"):
                top = top.parent
            above = top.parent
            if above is not None and above.type in ("assignment_expression", "augmented_assignment_expression") and above.child_by_field_name("left") == top:
                if _literal(above.child_by_field_name("right")) and write_ok(_text(top).replace(" ", "").replace("!", "")):
                    continue
                return False
            if above is not None and above.type == "update_expression":
                return False
            if _in_condition(n, function, instance) or _plain_call_argument(n, function, instance):
                continue
            return False
    for n in _walk(function):
        if n.type == "return_statement" and _nearest_function(n) == function:
            value = _named(n)[0] if _named(n) else None
            if value is None:
                continue
            if value.type == "identifier" and _text(value) == instance:
                continue
            if _has_fn_mock(value):
                return False
            if any(
                c.type == "identifier" and (_text(c) == instance or _outer_mutable(program, function, _text(c), {array}))
                for c in _walk(value)
            ):
                return False
    return True


def _ancestors(node: Node, stop: Node):
    up = node.parent
    while up is not None and up != stop:
        yield up
        up = up.parent


def _nearest_function(node: Node) -> Node | None:
    up = node.parent
    while up is not None and up.type not in _FUNCTIONS:
        up = up.parent
    return up


def _fresh_literal(program: Node, call: Node, array: str, member: str, write_ok) -> str:
    """For one ``array.push(arg)``: ``fresh``/``spy``/``unknown`` of ``member`` of the
    pushed object (see :func:`_stub_origin` for the rule)."""
    function = _nearest_function(call)
    arguments = call.child_by_field_name("arguments")
    args = _named(arguments) if arguments is not None else []
    if function is None or len(args) != 1 or args[0].type != "identifier":
        return "unknown"
    instance = _text(args[0])
    found = [
        n for n in _walk(function)
        if n.type == "variable_declarator" and _text(n.child_by_field_name("name")) == instance and _nearest_function(n) == function
    ]
    if len(found) != 1 or found[0].parent is None or not any(c.type == "const" for c in found[0].parent.children):
        return "unknown"
    literal = found[0].child_by_field_name("value")
    if literal is None or literal.type != "object" or not _builds_fresh(program, function, instance, literal, array, write_ok):
        return "unknown"
    kind, seen = "unknown", False
    for pair in _named(literal):
        if pair.type != "pair":
            if seen:
                return "unknown"  # a spread (or a method) after the pair may replace it
            continue
        key = _text(pair.child_by_field_name("key")).strip("'\"")
        if key == member:
            kind, seen = _mock_kind(pair.child_by_field_name("value")), True
    return kind


_ARRAY_READS = frozenset(
    {"length", "at", "find", "findLast", "filter", "map", "some", "every", "slice", "includes", "indexOf", "forEach", "flat"}
)


def _stub_origin(program: Node, array: str, member: str, write_ok=lambda path: False) -> str:
    """What the object the test reads from ``array`` has as its ``member``.

    ``fresh``: reset-free, only when ALL hold: every push onto the array pushes
    one object literal (itself, or a ``const`` of its function handed out only
    by the push and a return) whose ``member`` is a ``vi.fn(…)`` written as a
    property value, no spread after it; the function making the literal reads no
    binding of the file but imports, ``const``s bound to literals and the array;
    nothing in the file assigns to ``.member`` or calls ``.call``/``.apply`` on a
    ``push``. ``spy``: the same with ``spyOn``. Anything else is ``unknown``: no
    reset is assumed, so a covering hook must call ``resetAllMocks``."""
    if not member:
        return "unknown"
    pushes: list[Node] = []
    for n in _walk(program):
        if n.type == "member_expression":
            obj = n.child_by_field_name("object")
            prop = _text(n.child_by_field_name("property"))
            if prop == member and n.parent is not None and n.parent.type in (
                "assignment_expression", "augmented_assignment_expression", "update_expression"
            ) and n.parent.child_by_field_name("left") == n:
                return "unknown"
            if prop in ("call", "apply") and obj is not None and obj.type == "member_expression" and _text(obj.child_by_field_name("property")) == "push":
                return "unknown"
            if obj is not None and obj.type == "identifier" and _text(obj) == array:
                if prop == "push" and n.parent is not None and n.parent.type == "call_expression":
                    pushes.append(n.parent)
                elif prop not in _ARRAY_READS:
                    return "unknown"
        elif n.type == "subscript_expression":
            obj = n.child_by_field_name("object")
            if (
                obj is not None and obj.type == "identifier" and _text(obj) == array and n.parent is not None
                and n.parent.type in ("assignment_expression", "augmented_assignment_expression", "update_expression")
            ):
                return "unknown"
        elif n.type == "assignment_expression":
            left = n.child_by_field_name("left")
            if left is not None and left.type == "identifier" and _text(left) == array:
                return "unknown"
    if not pushes:
        return "unknown"
    worst = "fresh"
    for call in pushes:
        kind = _fresh_literal(program, call, array, member, write_ok)
        if _ORDER[kind] > _ORDER[worst]:
            worst = kind
    return worst


def _hooks_cover(
    test: Node, later: list[Node], hooks: list[_Hook], verdict: _Verdict, program: Node | None = None
) -> str | None:
    """Whether every write the test makes is undone for EVERY later test: by an
    ``afterEach`` on the test's own path, or a ``beforeEach`` whose block
    encloses all of them. A hook in a sibling block counts for nothing."""
    covering = [
        h for h in hooks
        if (h.kind == "afterEach" and _encloses(h.container, test))
        or (h.kind == "beforeEach" and all(_encloses(h.container, t) for t in later))
    ]
    paths = set().union(*(h.paths for h in covering)) if covering else set()
    arrays = set().union(*(h.arrays for h in covering)) if covering else set()
    missing = sorted(verdict.writes - paths)
    if missing:
        return f"it writes {', '.join(missing)}, which no hook reaching every later test resets"
    unreset = sorted(verdict.arrays - arrays)
    if unreset:
        return f"it reads an instance from {', '.join(unreset)}, which no hook reaching every later test empties"
    if verdict.imports and not any(h.reset for h in covering):
        return "it imports the module under test, and no hook reaching every later test resets modules"
    shaped = _test_shaped(program) if program is not None else []
    resetting = [h for h in hooks if all(_encloses(h.container, t) for t in shaped)]
    direct = set().union(*(h.direct for h in resetting)) if resetting else set()

    def write_ok(path: str) -> bool:
        """A literal write to an outer binding is undone for every test: the path,
        or an object holding it, is re-assigned from literals by a statement of a
        hook of every test of the file (never inside a condition or loop)."""
        parts = path.split(".")
        return any(".".join(parts[:i]) in direct or ".".join(parts[:i]) + "*" in direct for i in range(1, len(parts) + 1))

    for array, member in sorted(verdict.stubs):
        origin = _stub_origin(program, array, member, write_ok) if program is not None else "unknown"
        if origin == "spy" and not any(h.mocks for h in covering):
            return "it stubs a spy, and no hook reaching every later test restores or resets all mocks"
        if origin == "unknown" and not any(h.resets for h in covering):
            return "it stubs a mock it did not create, and no hook reaching every later test calls resetAllMocks"
    return None


def _runner_is_the_runners(root: Node) -> str | None:
    """``expect`` and ``vi`` must be the runner's: not imported from elsewhere, not declared."""
    from flag_cleanup import ts_member_rows

    imports = ts_member_rows._imports(root)
    declared = ts_member_rows._top_declarations(root)
    for name in ("expect", "vi", "jest"):
        if name in imports and imports[name] not in ("vitest", "@jest/globals"):
            return f"`{name}` is imported from another module"
        if name in declared and name not in imports:
            return f"`{name}` is declared by the file"
    return None


def _runner_names_only_called(root: Node) -> str | None:
    """Why the order cannot be read, or ``None``: every ``it``/``test``/``describe``
    must be the base of a call chain (``it.only(…)``, ``it.each(t)(…)``) whose last
    call has an inline function. A named function argument, an alias, or the
    name passed as a value hides a test from the scan for later tests."""
    for n in _walk(root):
        if n.type != "identifier" or _text(n) not in ("it", "test", "describe"):
            continue
        parent = n.parent
        if parent is not None and parent.type in ("import_specifier", "export_specifier"):
            continue
        top, last_call = n, None
        while top.parent is not None:
            up = top.parent
            if up.type == "member_expression" and up.child_by_field_name("object") == top:
                top = up
            elif up.type == "call_expression" and up.child_by_field_name("function") == top:
                top, last_call = up, up
            else:
                break
        arguments = last_call.child_by_field_name("arguments") if last_call is not None else None
        if arguments is None or not any(c.type in ("arrow_function", "function_expression", "function") for c in _named(arguments)):
            return f"`{_text(n)}` is used other than as a call with an inline function"
    return None


def _test_shaped(root: Node) -> list[Node]:
    """Every call that registers a test with a body: ``it``/``test`` under any
    modifier chain (``.only``, ``.concurrent``, ``.skipIf(c)(…)``, ``.each(t)(…)``,
    ``.fails``). A ``todo`` has no function argument and is none."""
    found = []
    for n in _walk(root):
        if n.type != "call_expression":
            continue
        base, _members = _chain(n)
        if base.type != "identifier" or _text(base) not in ("it", "test"):
            continue
        arguments = n.child_by_field_name("arguments")
        if arguments is not None and any(c.type in ("arrow_function", "function_expression", "function") for c in _named(arguments)):
            found.append(n)
    return found


def _later_tests(call: Node, shaped: list[Node]) -> list[Node] | None:
    """Every test-shaped call that may run after ``call``, or ``None`` when the
    order cannot be enumerated: it sits in a loop or a helper callback, under a
    ``concurrent``/``shuffle`` suite. Inside a ``describe.each`` every test of the
    table, earlier siblings included, runs after the test (the next row)."""
    table: Node | None = None
    node = call.parent
    while node is not None:
        if node.type in ("for_statement", "for_in_statement", "while_statement", "do_statement"):
            return None
        if node.type == "call_expression":
            base, members = _chain(node)
            if base.type != "identifier" or _text(base) not in ("describe", "suite"):
                return None
            if "concurrent" in members or "shuffle" in members:
                return None
            if "each" in members or "for" in members:
                table = node
        node = node.parent
    later = [t for t in shaped if t.start_byte > call.start_byte and not _encloses(call, t)]
    if table is not None:
        later += [t for t in shaped if _encloses(table, t) and t.start_byte <= call.start_byte and not _encloses(call, t)]
        later.append(call)
    return later


def _body(call: Node) -> Node | None:
    arguments = call.child_by_field_name("arguments")
    named = _named(arguments) if arguments is not None else []
    callback = named[1] if len(named) == 2 else None
    if callback is None or callback.type not in ("arrow_function", "function_expression", "function"):
        return None
    return callback


def decide(
    source: str,
    language: str,
    flag_key: str,
    wrappers: frozenset[str],
    reach=lambda spec: frozenset(),
    static: dict[str, frozenset[str]] | None = None,
) -> tuple[list[ts_tests.PinnedTest], dict[str, str]]:
    """``(tests to delete, {title: why a test naming the flag stays})``.

    ``reach(specifier)`` is the set of wrapper names whose declaring file the
    module the specifier resolves to reaches; ``static`` binds the file's own
    static imports the same way. Any error is "nothing to delete"."""
    try:
        return _decide(source, language, flag_key, wrappers, reach, static or {})
    except Exception:  # noqa: BLE001 -- a shape the whitelist cannot read is never deleted
        return [], {}


def _decide(source, language, flag_key, wrappers, reach, static):
    if flag_key not in source or not any(w in source for w in wrappers):
        return [], {}
    if "expect.extend" in source or "Snapshot" in source:
        return [], {}
    root = ts_syntax._parse(source, language)
    data = source.encode("utf-8")
    titled = ts_tests._titled_tests(root, data)
    if not titled:
        return [], {}
    shaped = _test_shaped(root)
    unreadable = _runner_names_only_called(root)
    foreign = _runner_is_the_runners(root)
    hazard, hooks = _hook_facts(root)
    chosen: list[ts_tests.PinnedTest] = []
    stays: dict[str, str] = {}
    for call, callee, title in titled:
        if callee not in ("it", "test") or call.parent is None or call.parent.type != "expression_statement":
            continue
        callback = _body(call)
        if callback is None:
            continue
        body = callback.child_by_field_name("body")
        if body is None or body.type != "statement_block":
            continue
        text = _text(body)
        if flag_key not in text or not any(w in text for w in wrappers):
            continue
        params = callback.child_by_field_name("parameters")
        if (params is not None and _named(params)) or callback.child_by_field_name("parameter") is not None:
            stays[title] = "a parametrised or fixture-taking test"
            continue
        if foreign is not None:
            stays[title] = foreign
            continue
        verdict = _classify(body, flag_key, wrappers, reach, static)
        if not verdict.ok:
            stays[title] = verdict.reason
            continue
        if hazard:
            stays[title] = "the file has an afterAll or a hook that counts tests"
            continue
        if unreadable is not None:
            stays[title] = unreadable
            continue
        later = _later_tests(call, shaped)
        if later is None:
            stays[title] = "the order the tests run in cannot be enumerated"
            continue
        why = _hooks_cover(call, later, hooks, verdict, root)
        if why is not None:
            stays[title] = why
            continue
        chosen.append(ts_tests._identity(call, titled))
    if chosen and len(chosen) >= len(shaped):
        return [], {t.title: "it would leave the file with no test" for t in chosen}
    return chosen, stays


def _literal_text(node: Node | None) -> str | None:
    """The text of a string literal, or of a template with no substitution."""
    if node is None:
        return None
    if node.type == "string":
        return _string(node)
    if node.type == "template_string":
        if any(c.type == "template_substitution" for c in node.named_children):
            return None
        return _text(node)[1:-1]
    return None


def _binding_names(pattern: Node | None) -> set[str]:
    if pattern is None:
        return set()
    return {
        _text(n) for n in _walk(pattern)
        if n.type in ("identifier", "shorthand_property_identifier_pattern") and not (
            n.parent is not None and n.parent.type == "pair_pattern" and n.parent.child_by_field_name("key") == n
        )
    }


def _relative_bindings(root: Node, relative_only: bool = False) -> list[tuple[str, str, str]]:
    """``(specifier, imported name, local name)`` of each binding an import makes (a
    relative one only, with ``relative_only``): ``default`` and ``*`` for a default and a namespace import."""
    found: list[tuple[str, str, str]] = []
    for n in _walk(root):
        if n.type == "import_statement":
            spec = _string(n.child_by_field_name("source"))
            if spec is None or (relative_only and not spec.startswith(".")):
                continue
            for c in _walk(n):
                if c.type == "identifier" and c.parent is not None and c.parent.type == "import_clause":
                    found.append((spec, "default", _text(c)))
                elif c.type == "identifier" and c.parent is not None and c.parent.type == "namespace_import":
                    found.append((spec, "*", _text(c)))
                elif c.type == "import_specifier":
                    name = c.child_by_field_name("name")
                    alias = c.child_by_field_name("alias") or name
                    found.append((spec, _text(name), _text(alias)))
        elif n.type == "variable_declarator":
            value = n.child_by_field_name("value")
            if value is not None and value.type == "await_expression":
                inner = next((c for c in _named(value)), None)
                if inner is not None and inner.type == "call_expression":
                    fn = inner.child_by_field_name("function")
                    args = inner.child_by_field_name("arguments")
                    first = _named(args)[0] if args is not None and _named(args) else None
                    if fn is not None and fn.type == "import" and _string(first) is not None and (not relative_only or _string(first).startswith(".")):
                        found += [(_string(first) or "", "*", name) for name in _binding_names(n.child_by_field_name("name"))]
    return found


def _is_object_use(n: Node) -> bool:
    """Whether the tainted identifier ``n`` stands for the object itself where it sits, and not
    for what a method of it returned: ``x.m(…)`` and ``x(…).m(…)`` give back whatever ``m`` does
    (the file declaring the object never hands itself out, see :func:`_this_escapes`)."""
    node = n
    if _spied_other(node.parent if node.parent is not None and node.parent.type == "arguments" else None, node, ""):
        return False  # `vi.spyOn(x, 'm')` gives back the spy of one member
    if node.parent is not None and node.parent.type in ("call_expression", "new_expression") and (
        node.parent.child_by_field_name("function") == node or node.parent.child_by_field_name("constructor") == node
    ):
        node = node.parent
    if _spied_other(node.parent if node.parent is not None and node.parent.type == "arguments" else None, node, ""):
        return False
    up = node.parent
    if up is not None and up.type in ("member_expression", "subscript_expression") and up.child_by_field_name("object") == node:
        member = up.child_by_field_name("property")
        if member is not None and _object_method(_text(member)):
            return True
        return not (up.parent is not None and up.parent.type == "call_expression" and up.parent.child_by_field_name("function") == up)
    return True


def _derived(root: Node, tainted: set[str]) -> set[str]:
    """``tainted`` plus every name derived from it in this file: a ``const`` whose
    value mentions one, an assignment from one, a function or class whose body does."""
    tainted = set(tainted)
    changed = True
    while changed:
        changed = False
        for n in _walk(root):
            names: set[str] = set()
            body: Node | None = None
            if n.type == "variable_declarator":
                names, body = _binding_names(n.child_by_field_name("name")), n.child_by_field_name("value")
            elif n.type == "assignment_expression" and n.child_by_field_name("left") is not None and n.child_by_field_name("left").type == "identifier":
                names, body = {_text(n.child_by_field_name("left"))}, n.child_by_field_name("right")
            elif n.type in ("function_declaration", "class_declaration", "generator_function_declaration"):
                names, body = {_text(n.child_by_field_name("name"))}, n.child_by_field_name("body")
            if not names or body is None or names <= tainted:
                continue
            if body.type in _FUNCTIONS or n.type in ("function_declaration", "generator_function_declaration"):
                hit = _returns_mention(body, tainted)
            else:
                hit = any(c.type in ("identifier", "shorthand_property_identifier") and _text(c) in tainted and _is_object_use(c) for c in _walk(body))
            if hit:
                tainted |= names
                changed = True
    return tainted


def _returns_mention(function: Node, tainted: set[str]) -> bool:
    """Whether a function hands back (``return …`` or an arrow's expression body) something naming a tainted name."""
    fn = function
    body = fn.child_by_field_name("body") if fn.type in _FUNCTIONS else fn
    if body is None:
        return False
    if body.type != "statement_block":
        return any(c.type == "identifier" and _text(c) in tainted and _is_object_use(c) for c in _walk(body))
    for n in _walk(body):
        if n.type == "return_statement" and _nearest_function(n) == (fn if fn.type in _FUNCTIONS else fn.parent):
            if any(c.type in ("identifier", "shorthand_property_identifier") and _text(c) in tainted and _is_object_use(c) for c in _walk(n)):
                return True
    return False


def _spied_other(arguments: Node | None, node: Node, member: str | None) -> bool:
    """Whether ``node`` is the first argument of ``<x>.spyOn(node, '<literal>')`` and the
    literal is not ``member`` (the folded wrapper): a spy replaces that one member and nothing
    else of the object."""
    if member is None or arguments is None or arguments.type != "arguments":
        return False
    call = arguments.parent
    fn = call.child_by_field_name("function") if call is not None else None
    if fn is None or fn.type != "member_expression" or _text(fn.child_by_field_name("property")) != "spyOn":
        return False
    args = _named(arguments)
    if len(args) < 2 or args[0] != node:
        return False
    key = _literal_text(args[1])
    return key is not None and key != member


#: Members every object has that hand the object itself back or redefine one of its members,
#: so a call of one is a use of the object beyond a read: ``valueOf``, ``__defineGetter__``, ``__defineSetter__``.
def _object_method(name: str) -> bool:
    return name in ("valueOf", "__defineGetter__", "__defineSetter__")


def _member_read(member: Node, obj: Node, computed: bool = False) -> bool:
    """Whether ``member`` is ``obj.name`` or ``obj['name']`` (a literal name) used only as a
    READ whose value goes nowhere an object could be replaced from: called, tested, compared,
    ``typeof``d, a statement, or the argument of ``expect``. Bound to a name, passed on, written
    (``obj.name = …``, ``delete``, ``++``, a destructuring target) or computed, it is not;
    with ``computed``, ``obj[expression](…)`` as a direct call is a read too (the caller proved
    that no string of the checkout spells a member that hands the object back)."""
    if member.type == "member_expression":
        prop = member.child_by_field_name("property")
        if member.child_by_field_name("object") != obj or prop is None or _object_method(_text(prop)):
            return False
    elif member.type == "subscript_expression":
        if member.child_by_field_name("object") != obj:
            return False
        key = _literal_text(member.child_by_field_name("index"))
        if key is not None:
            if _object_method(key):
                return False
        elif not (computed and member.parent is not None and member.parent.type == "call_expression" and member.parent.child_by_field_name("function") == member):
            return False
    else:
        return False
    up = member.parent
    if up is None:
        return False
    if up.type == "call_expression":
        if up.child_by_field_name("function") == member:
            return True
    elif up.type == "unary_expression":
        operator = up.child_by_field_name("operator")
        return operator is not None and _text(operator) in ("typeof", "!", "void")
    elif up.type in ("binary_expression", "expression_statement"):
        return True
    elif up.type == "ternary_expression":
        return up.child_by_field_name("condition") == member
    elif up.type == "parenthesized_expression":
        return up.parent is not None and up.parent.type in ("if_statement", "while_statement")
    elif up.type == "arguments":
        call = up.parent
        fn = call.child_by_field_name("function") if call is not None else None
        if fn is not None and fn.type == "member_expression" and _text(fn.child_by_field_name("property")) == "mocked":
            return True  # `vi.mocked(x.m)`: the same function, typed as a mock
        return fn is not None and fn.type == "identifier" and _text(fn) == "expect"
    return False


def _misuse(root: Node, initial: set[str], computed: bool = False, spy: str | None = None) -> str | None:
    """The whitelist of :meth:`Prepass._misused` over one file, given the names it
    binds from a module holding (or deriving from) the folded wrapper: the first use
    that is not a call, a specifier or a ``typeof``."""
    tainted = _derived(root, initial)
    if not tainted:
        return None
    holders = _holders(root, tainted, initial)
    for n in _walk(root):
        if n.type == "property_identifier" and _text(n) in initial and n.parent is not None and n.parent.type == "member_expression" and n.parent.child_by_field_name("property") == n:
            # `ns.name`: a member of a namespace or an awaited `import()` that is a tainted name
            up = n.parent.parent
            if not (up is not None and up.type == "call_expression" and up.child_by_field_name("function") == n.parent):
                return _where(n)
            continue
        if n.type not in ("identifier", "shorthand_property_identifier", "shorthand_property_identifier_pattern") or _text(n) not in tainted:
            continue
        parent = n.parent
        if parent is None:
            continue
        if n.type == "shorthand_property_identifier":
            return _where(n)
        if parent.type in ("import_specifier", "import_clause", "namespace_import", "required_parameter", "optional_parameter", "formal_parameters"):
            continue
        if parent.type == "export_specifier":
            alias = parent.child_by_field_name("alias")
            if alias is not None and _text(alias) != _text(n):
                return _where(n)
            continue
        if parent.type in ("variable_declarator", "function_declaration", "class_declaration", "generator_function_declaration") and parent.child_by_field_name("name") == n:
            continue
        if n.type == "shorthand_property_identifier_pattern" or (
            parent.type in ("object_pattern", "array_pattern", "pair_pattern")
        ):
            continue  # a binding being declared
        if parent.type == "member_expression" and parent.child_by_field_name("property") == n:
            continue
        if parent.type == "pair" and parent.child_by_field_name("key") == n:
            continue
        if (
            parent.type in ("call_expression", "new_expression")
            and (parent.child_by_field_name("function") or parent.child_by_field_name("constructor")) == n
        ):
            continue  # `new X(…)` is a call of X
        if parent.type in ("member_expression", "subscript_expression") and parent.child_by_field_name("object") == n:
            member = parent.child_by_field_name("property")
            if (member is None or _text(member) not in ("call", "apply", "bind")) and _member_read(parent, n, computed):
                continue
            return _where(n)
        if parent.type == "type_query":
            continue
        if parent.type == "arguments" and _spied_other(parent, n, spy):
            continue
        if _text(n) in holders and (_is_truthiness_test(n) or _returned_by_tainted_function(n, tainted, holders, initial, root)):
            continue
        if parent.type == "assignment_expression" and parent.child_by_field_name("left") == n:
            right = parent.child_by_field_name("right")
            while right is not None and right.type in ("await_expression", "parenthesized_expression"):
                right = next(iter(_named(right)), None)
            if _text(n) in holders:
                continue  # every write of a holder was checked above
        return _where(n)
    leak = _flows_only_to_receivers(root, tainted, initial, computed, spy)
    return None if leak is None else _where(leak)


def _direct_call(call: Node | None, callees: set[str]) -> bool:
    """Whether ``call`` is ``f(…)`` or ``new F(…)`` with ``f`` one of ``callees``. Its
    arguments are not judged: once the fold makes the read constant, a test double passed
    as an argument can no longer be reached by the deleted test's assertion."""
    if call is None or call.type not in ("call_expression", "new_expression"):
        return False
    callee = call.child_by_field_name("function") or call.child_by_field_name("constructor")
    return callee is not None and callee.type == "identifier" and _text(callee) in callees


def _plain_write(right: Node | None, initial: set[str]) -> bool:
    """Whether a value written to a holder is a literal, ``undefined``/``null``, or a
    DIRECT call (or ``new``) of a name imported from a module holding the wrapper."""
    while right is not None and right.type in ("await_expression", "parenthesized_expression", "as_expression", "non_null_expression"):
        right = next(iter(_named(right)), None)
    if right is None:
        return False
    if _literal(right) or _text(right) in ("undefined", "null"):
        return True
    return _direct_call(right, initial)


def _holders(root: Node, tainted: set[str], initial: set[str]) -> set[str]:
    """Top-level variables of the file whose every write (declaration value or
    assignment anywhere in the file) satisfies :func:`_plain_write`."""
    top: dict[str, list[Node | None]] = {}
    for statement in _named(root):
        decl = statement.child_by_field_name("declaration") if statement.type == "export_statement" else statement
        if decl is not None and decl.type in ("lexical_declaration", "variable_declaration"):
            for d in _named(decl):
                if d.type == "variable_declarator" and d.child_by_field_name("name") is not None and d.child_by_field_name("name").type == "identifier":
                    top.setdefault(_text(d.child_by_field_name("name")), []).append(d.child_by_field_name("value"))
    for n in _walk(root):
        if n.type in ("assignment_expression", "augmented_assignment_expression"):
            left = n.child_by_field_name("left")
            if left is not None and left.type == "identifier" and _text(left) in top:
                top[_text(left)].append(n.child_by_field_name("right") if n.type == "assignment_expression" else n)
    return {
        name
        for name, writes in top.items()
        if name in tainted and all(w is None or _plain_write(w, initial) for w in writes)
    }


def _is_truthiness_test(n: Node) -> bool:
    """Whether ``n`` is only tested for truthiness (``if (x)``, ``!x`` as a test, ``x ? …``)."""
    top = n
    if top.parent is not None and top.parent.type == "unary_expression" and _text(top.parent).startswith("!"):
        top = top.parent
    up = top.parent
    if up is None:
        return False
    if up.type == "parenthesized_expression" and up.parent is not None and up.parent.type in ("if_statement", "while_statement"):
        return True
    return up.type == "ternary_expression" and up.child_by_field_name("condition") == top


def _returned_by_tainted_function(n: Node, tainted: set[str], holders: set[str], initial: set[str], root: Node) -> bool:
    """Whether ``n`` is (part of) the value a function returns, and that function is
    itself a tainted name: its callers are policed one by one, so the hand-back is
    not a leak."""
    top = n
    while top.parent is not None and top.parent.type in (
        "binary_expression", "ternary_expression", "parenthesized_expression", "await_expression", "as_expression", "non_null_expression",
    ):
        top = top.parent
    for part in _walk(top):
        if part.type == "identifier" and part != n and part.parent is not None and part.parent.type != "member_expression":
            if _text(part) not in holders and _text(part) not in initial and _text(part) != "undefined":
                return False  # a fallback that is neither a holder nor a home import
        elif part.type in ("call_expression", "member_expression", "object", "array", "arrow_function"):
            return False
    up = top.parent
    if up is None:
        return False
    if up.type == "return_statement":
        fn = _nearest_function(up)
    elif up.type in _FUNCTIONS and up.child_by_field_name("body") == top:
        fn = up
    else:
        return False
    if fn is None:
        return False
    name = fn.child_by_field_name("name")
    if name is None and fn.parent is not None and fn.parent.type == "variable_declarator":
        name = fn.parent.child_by_field_name("name")
    return name is not None and name.type == "identifier" and _text(name) in tainted


def _named_function(fn: Node | None) -> bool:
    """Whether ``fn`` is a function declaration, or an arrow/function expression that is the
    value of a ``const``/``let`` name: what it hands back is then followed by that name. An
    anonymous one, or a method, hands it to a caller nothing here can name."""
    if fn is None:
        return False
    if fn.type in ("function_declaration", "generator_function_declaration"):
        return fn.child_by_field_name("name") is not None
    return (
        fn.type in ("arrow_function", "function_expression")
        and fn.parent is not None and fn.parent.type == "variable_declarator"
        and fn.parent.child_by_field_name("value") == fn
        and fn.parent.child_by_field_name("name") is not None and fn.parent.child_by_field_name("name").type == "identifier"
    )


def _flows_only_to_receivers(root: Node, tainted: set[str], initial: set[str], computed: bool = False, spy: str | None = None) -> Node | None:
    """The first call (``f(…)``, ``new F(…)``) of a tainted name whose RESULT is used
    other than as a receiver of a member call or read, a declarator or assignment
    value (the name it binds is tainted too), a ``return`` or a statement: passed as
    an argument, spread, stored in a literal, put in a template."""
    for n in _walk(root):
        callee = None
        if n.type == "call_expression":
            callee = n.child_by_field_name("function")
        elif n.type == "new_expression":
            callee = n.child_by_field_name("constructor")
        if callee is not None and callee.type == "member_expression":
            prop = callee.child_by_field_name("property")
            if prop is None or _text(prop) not in initial:
                continue
        elif callee is None or callee.type != "identifier" or _text(callee) not in tainted:
            continue
        node = n
        while node.parent is not None and node.parent.type in ("await_expression", "parenthesized_expression", "as_expression", "non_null_expression", "satisfies_expression"):
            node = node.parent
        up = node.parent
        if up is None:
            continue
        if _member_read(up, node, computed):
            continue
        if up.type == "variable_declarator" and up.child_by_field_name("value") == node:
            continue
        if up.type == "assignment_expression" and up.child_by_field_name("right") == node and up.child_by_field_name("left") is not None and up.child_by_field_name("left").type == "identifier":
            continue
        if up.type == "expression_statement":
            continue
        if up.type == "return_statement" and _named_function(_nearest_function(up)):
            continue
        if up.type == "arguments" and _direct_call(up.parent, initial):
            continue  # `buildFlags(buildClient())`: an argument of a checked wrapper call
        if _spied_other(up if up.type == "arguments" else None, node, spy):
            continue
        if up.type == "arrow_function" and up.child_by_field_name("body") == node and _named_function(up):
            continue  # `const f = () => getFlags()`: the arrow returns it, and it has a name
        return n
    return None


def _declared_names(statement: Node) -> tuple[set[str], bool]:
    """``(names a top-level statement declares, whether it is ``export default <expression>``)``."""
    exported = statement.type == "export_statement"
    decl = statement.child_by_field_name("declaration") if exported else statement
    if exported and decl is None:
        value = statement.child_by_field_name("value")
        return set(), value is not None
    if decl is None:
        return set(), False
    if decl.type in ("function_declaration", "generator_function_declaration", "class_declaration", "abstract_class_declaration"):
        name = decl.child_by_field_name("name")
        return ({_text(name)} if name is not None else set()), False
    if decl.type in ("lexical_declaration", "variable_declaration"):
        names: set[str] = set()
        for d in _named(decl):
            if d.type == "variable_declarator":
                names |= _binding_names(d.child_by_field_name("name"))
        return names, False
    return set(), False


def _containers(root: Node, wrapper: str) -> set[str] | None:
    """The top-level names, in a file declaring the wrapper, through which the object (or
    function) holding it can be reached: the declaration holding every place the wrapper is
    declared (a method, a property of a literal, ``x.w = …``, a function of that name). ``None``
    when one of those places is in a statement that declares no name (a bare expression)."""
    found: set[str] = set()
    sites = 0
    for n in _walk(root):
        if n.type not in ("property_identifier", "shorthand_property_identifier", "identifier") or _text(n) != wrapper:
            continue
        parent = n.parent
        if parent is None:
            continue
        declares = (
            (parent.type in ("pair", "method_definition", "public_field_definition") and parent.child_by_field_name("name" if parent.type != "pair" else "key") == n)
            or n.type == "shorthand_property_identifier"
            or (parent.type in ("function_declaration", "generator_function_declaration", "variable_declarator") and parent.child_by_field_name("name") == n)
            or (
                parent.type == "member_expression" and parent.child_by_field_name("property") == n
                and parent.parent is not None and parent.parent.type == "assignment_expression"
                and parent.parent.child_by_field_name("left") == parent
            )
        )
        if not declares:
            continue
        sites += 1
        top = n
        while top.parent is not None and top.parent.type != "program":
            top = top.parent
        names, anonymous = _declared_names(top)
        if not names and not anonymous:
            return None
        found |= names
        if anonymous:
            found.add("default")
    return found if sites else None


def _exported_names(root: Node, tainted: set[str]) -> set[str]:
    """The names this file exports that are, or derive from, a tainted name: an exported
    declaration, ``export { a as b }`` (``b``), ``export default`` (``default``)."""
    out: set[str] = set()
    for statement in _named(root):
        if statement.type != "export_statement":
            continue
        decl = statement.child_by_field_name("declaration")
        if decl is not None:
            out |= _declared_names(statement)[0] & tainted
            continue
        value = statement.child_by_field_name("value")
        if value is not None:
            if any(c.type == "identifier" and _text(c) in tainted for c in _walk(value)):
                out.add("default")
            continue
        for spec in _walk(statement):
            if spec.type == "export_specifier":
                name = spec.child_by_field_name("name")
                alias = spec.child_by_field_name("alias") or name
                if name is not None and _text(name) in tainted:
                    out.add(_text(alias))
    return out


_CODE_EXT = (".js", ".ts", ".mjs", ".cjs", ".mts", ".cts", ".jsx", ".tsx", ".json")
_MOCKERS = frozenset({"mock", "doMock", "unmock", "doUnmock", "importActual", "importMock", "requireActual", "requireMock", "mocked"})


def _no_ext(path: str) -> str:
    base, ext = os.path.splitext(path)
    return base if ext in _CODE_EXT else path


def _is_module_text(text: str, here: str, modules: set[str], packages: set[str]) -> bool:
    """Whether a string in the file ``here`` spells one of the modules of the proof: the name
    of the package one sits in; a relative path that lands on one (plain path arithmetic from
    ``here``); any other path by its tail (the file stem, or for an ``index`` file the name of
    its directory)."""
    clean = text.split("?")[0].rstrip("/")
    if clean in packages or any(clean.startswith(p + "/") for p in packages):
        return True
    if clean.startswith("."):
        target = _no_ext(os.path.normpath(os.path.join(os.path.dirname(here), clean)))
        return any(target == _no_ext(m) or (os.path.basename(_no_ext(m)) == "index" and target == os.path.dirname(m)) for m in modules)
    if "/" not in clean:
        return False
    parts = clean.split("/")
    base = _no_ext(parts[-1])
    for m in modules:
        stem = os.path.basename(_no_ext(m))
        parent = os.path.basename(os.path.dirname(m))
        if stem != "index":
            if base == stem:
                return True
        elif base == parent:
            return True
        elif base == "index" and len(parts) > 1:
            before = parts[-3:-1]
            if before == os.path.dirname(m).split("/")[-len(before):]:
                return True
    return False


def _module_string_misused(root: Node, here: str, modules: set[str], packages: set[str], mocks_ok: bool = False) -> bool:
    """Whether a string naming one of the modules is used other than as the source of an
    ``import``/``export … from`` or as the argument of an ``import()`` awaited into a
    declarator or statement: a ``require``, ``createRequire``, ``.then`` on an ``import()``, a
    path in a config. With ``mocks_ok`` (a test file other than the one holding the test: each
    test file has its own module registry) the module argument of ``vi.mock`` and its kin is
    no use either."""
    for n in _walk(root):
        if n.type not in ("string", "template_string"):
            continue
        text = _literal_text(n)
        if text is None:
            if n.type == "template_string" and any(_is_module_text(_text(c), here, modules, packages) for c in _walk(n) if c.type == "string_fragment"):
                return True
            continue
        if not _is_module_text(text, here, modules, packages):
            continue
        parent = n.parent
        if parent is not None and parent.type in ("import_statement", "export_statement") and parent.child_by_field_name("source") == n:
            continue
        if parent is not None and parent.type == "arguments" and parent.parent is not None and parent.parent.type == "call_expression":
            call = parent.parent
            fn = call.child_by_field_name("function")
            if fn is not None and fn.type == "import":
                up, below = call.parent, call
                if up is not None and up.type == "await_expression":
                    up, below = up.parent, up
                while up is not None and up.type == "parenthesized_expression":
                    up, below = up.parent, up
                if up is not None and (
                    up.type == "expression_statement"
                    or (up.type == "variable_declarator" and up.child_by_field_name("value") == below)
                    or (up.type == "member_expression" and below != call and up.child_by_field_name("object") == below and up.child_by_field_name("property") is not None)
                ):
                    continue
            if (
                mocks_ok and fn is not None and fn.type == "member_expression"
                and _text(fn.child_by_field_name("property")) in _MOCKERS and _named(parent)[:1] == [n]
            ):
                continue
        return True
    return False


def _module_locals(root: Node, here: str, names: set[str], modules: set[str], packages: set[str]) -> tuple[set[str], set[str], bool]:
    """``(local names bound to a module of the proof or to a name of it, new names this file
    re-exports, whether it re-exports a whole module)``: ``import { n as l }``, a default or
    namespace import of such a module, ``const { n: l } = await import(…)``, ``const ns = await
    import(…)``, ``export { n as m } from``, ``export * from``."""
    local: set[str] = set()
    exported: set[str] = set()
    star = False
    for n in _walk(root):
        if n.type in ("import_statement", "export_statement"):
            source = n.child_by_field_name("source")
            spec = _string(source) if source is not None else None
            hit = spec is not None and _is_module_text(spec, here, modules, packages)
            if n.type == "export_statement" and source is not None:
                if hit and any(c.type == "*" for c in n.children):
                    star = True
                    for c in _walk(n):
                        if c.type == "namespace_export":
                            exported |= {_text(i) for i in _walk(c) if i.type == "identifier"}
            for c in _walk(n):
                if c.type == "import_specifier":
                    name = c.child_by_field_name("name")
                    alias = c.child_by_field_name("alias")
                    if name is not None and _text(name) in names and alias is not None:
                        local.add(_text(alias))
                elif c.type == "export_specifier" and source is not None:
                    name = c.child_by_field_name("name")
                    alias = c.child_by_field_name("alias")
                    if name is not None and _text(name) in names:
                        exported.add(_text(alias or name))
                elif hit and n.type == "import_statement" and c.type == "identifier" and c.parent is not None and c.parent.type in ("import_clause", "namespace_import"):
                    local.add(_text(c))
        elif n.type == "variable_declarator":
            value = n.child_by_field_name("value")
            if value is not None and value.type == "await_expression":
                value = next(iter(_named(value)), None)
            if value is None or value.type != "call_expression":
                continue
            fn = value.child_by_field_name("function")
            args = _named(value.child_by_field_name("arguments"))
            if fn is None or fn.type != "import" or not args:
                continue
            target = _literal_text(args[0])
            pattern = n.child_by_field_name("name")
            if target is None or pattern is None or not _is_module_text(target, here, modules, packages):
                continue
            if pattern.type == "identifier":
                local.add(_text(pattern))
                continue
            for c in _walk(pattern):
                if c.type == "pair_pattern":
                    key, val = c.child_by_field_name("key"), c.child_by_field_name("value")
                    if key is not None and _text(key) in names:
                        local |= _binding_names(val)
                elif c.type == "rest_pattern":
                    local |= _binding_names(c)
    return local, exported, star


#: File types that embed script and are not parsed: the name of a module in one is a use.
_QUOTED = __import__("re").compile(r"""["'`]([^"'`\n]{1,300})["'`]""")
_MARKUP = (".vue", ".svelte", ".astro", ".html", ".htm", ".mdx", ".ejs", ".hbs")
_UNICODE_ESCAPE = __import__("re").compile(r"\\u\{([0-9a-fA-F]+)\}|\\u([0-9a-fA-F]{4})")


_OBJECT_METHOD_STRING = __import__("re").compile(r"""["'`](?:valueOf|__defineGetter__|__defineSetter__)["'`]""")


def _self_referenced(root: Node, wrapper: str) -> bool:
    """Whether the object literal declaring the wrapper is bound to a name its own members use
    (``const o = { self: () => o, … }``): it can hand itself out."""
    for n in _walk(root):
        if n.type not in ("pair", "method_definition", "shorthand_property_identifier", "property_identifier"):
            continue
        if _text(n) != wrapper and not (n.type in ("pair", "method_definition") and (n.child_by_field_name("key") or n.child_by_field_name("name")) is not None and _text(n.child_by_field_name("key") or n.child_by_field_name("name")) == wrapper):
            continue
        literal = n
        while literal is not None and literal.type not in ("object", "class_body", "class_declaration", "class"):
            literal = literal.parent
        if literal is None:
            continue
        holder = literal.parent
        if holder is not None and holder.type == "variable_declarator" and holder.child_by_field_name("name") is not None:
            name = _text(holder.child_by_field_name("name"))
            if any(c.type == "identifier" and _text(c) == name for c in _walk(literal)):
                return True
        if literal.type in ("class_body",) and literal.parent is not None:
            name_node = literal.parent.child_by_field_name("name")
            if name_node is not None and any(c.type in ("identifier", "type_identifier") and _text(c) == _text(name_node) for c in _walk(literal)):
                return True
    return False


def _this_escapes(root: Node) -> bool:
    """Whether the wrapper's file uses ``this`` other than as the object of a plain member read
    (``this.client``): ``return this``, ``this.x = …``, ``Object.assign(this, …)``."""
    for n in _walk(root):
        if n.type != "this":
            continue
        parent = n.parent
        if parent is None or parent.type != "member_expression" or parent.child_by_field_name("object") != n:
            return True
        up = parent.parent
        if up is not None and (
            (up.type in ("assignment_expression", "augmented_assignment_expression") and up.child_by_field_name("left") == parent)
            or up.type == "update_expression"
            or (up.type == "unary_expression" and up.child_by_field_name("operator") is not None and _text(up.child_by_field_name("operator")) == "delete")
        ):
            return True
    return False


def _stem(text: str) -> str:
    """The last path segment of a module string or a path, without its extensions: how a test
    file is named when another file imports it."""
    name = text.replace("\\", "/").rsplit("/", 1)[-1]
    while True:
        base, dot, ext = name.rpartition(".")
        if dot and "." + ext in _CODE_EXT:
            name = base
        else:
            return name


_MODULE_MEMBERS = frozenset({"exports", "hot", "id", "filename"})


def _plain_loader_use(node: Node) -> bool:
    """Whether an identifier leaves module loading to what the walk reads: ``createRequire`` is
    never named, ``require`` appears only as ``require('<literal>')``, and ``module`` only as
    ``module.exports``, ``.hot``, ``.id`` or ``.filename``. Any other spelling of a loader (a
    rename, an assignment, ``.call``, ``x.require``) loads by a name this cannot follow."""
    name = _text(node)
    parent = node.parent
    if name == "createRequire":
        return False
    if node.type == "property_identifier":
        return name != "require"
    if name == "require":
        return (
            parent is not None
            and parent.type == "call_expression"
            and parent.child_by_field_name("function") == node
            and parent.child_by_field_name("arguments") is not None
        )
    if name == "module" and node.type == "identifier":
        return (
            parent is not None
            and parent.type == "member_expression"
            and parent.child_by_field_name("object") == node
            and _text(parent.child_by_field_name("property")) in _MODULE_MEMBERS
        )
    return True


_SAFE_IMPORT_META = frozenset({"url", "e" + "nv", "dirname", "filename", "hot"})


_LINKED = ("workspace:", "link:", "file:", "portal:")


def _linked_names(repo_dir: str) -> set[str]:
    """Every dependency any package.json of the checkout points into the checkout (a
    ``workspace:``, ``link:``, ``file:`` or ``portal:`` version spec), under the name it is
    imported by."""
    import json

    from flag_cleanup import wrapper_ts

    names: set[str] = set()
    for path in wrapper_ts.config_files(repo_dir):
        if path.name != "package.json":
            continue
        try:
            manifest = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, ValueError):
            continue
        if not isinstance(manifest, dict):
            continue
        for field_name in wrapper_ts._DEPENDENCY_FIELDS:
            section = manifest.get(field_name)
            if isinstance(section, dict):
                names.update(key for key, spec in section.items() if isinstance(spec, str) and spec.startswith(_LINKED))
    return names


def _names_checkout_package(here: str, spec: str, repo_dir: str) -> bool:
    """Whether a bare specifier names a package of the checkout itself (a workspace member, the
    root's own name, or a ``node_modules`` link into the repository). Those are files, not
    packages outside the repository: a specifier that does not resolve to one is unknown."""
    from pathlib import Path

    from flag_cleanup import wrapper_ts
    from flag_cleanup.piranha_runner import checkout_root

    name = wrapper_ts._package_name(spec)
    if name is None:
        return False
    if name in wrapper_ts._own_names(repo_dir) or name in _linked_names(repo_dir):
        return True
    root = Path(checkout_root(repo_dir)).resolve()
    directory = Path(here).resolve().parent
    while True:
        link = directory / "node_modules" / name
        if link.is_symlink() and root in link.resolve().parents:
            return True
        if directory == root or directory.parent == directory:
            return False
        directory = directory.parent


def _declares_tests(source: str, path: str) -> bool:
    from flag_cleanup import ts_scope, ts_tests

    try:
        return ts_tests.is_test_file(source, ts_scope.grammar(path))
    except Exception:  # noqa: BLE001
        return False


def _escaped_identifier(root: Node, names: set[str]) -> bool:
    """Whether an identifier spelled with a ``\\u`` escape reads as one of the names."""
    for n in _walk(root):
        if n.type in ("identifier", "property_identifier", "shorthand_property_identifier") and "\\" in _text(n):
            plain = _UNICODE_ESCAPE.sub(lambda m: chr(int(m.group(1) or m.group(2), 16)), _text(n))
            if plain in names:
                return True
    return False


def _where(node: Node) -> str:
    return f"`{ts_new.plain(_text(node.parent or node))[:60]}` at line {node.start_point[0] + 1}"


def _misuses(root: Node) -> bool:
    """Whether the file misuses ANY name it imports from a relative module."""
    return _misuse(root, {local for _spec, _name, local in _relative_bindings(root, relative_only=True)}) is not None


@dataclass
class Prepass(mock_stubs.Prepass):
    """Deletes the tests :func:`decide` chooses, before the engine, and owns the
    undo. ``notes`` is ``{path: reason}`` for a test that names the flag and
    stays."""

    wrappers: frozenset[str] = frozenset()
    #: wrapper name -> the resolved files declaring it.
    homes: dict[str, frozenset[str]] = field(default_factory=dict)
    root: str = ""
    notes: dict[str, str] = field(default_factory=dict)
    _proved: dict[tuple[str, bool], tuple[frozenset[str], frozenset[str]] | None] = field(default_factory=dict)
    _escape_names: dict[tuple[str, bool], frozenset[str]] = field(default_factory=dict)
    _computed: dict[tuple[str, bool], bool] = field(default_factory=dict)
    _isolation_read: object = None

    def _isolation(self):
        """The isolation of the checkout's test files (:mod:`ts_isolation`), read once."""
        if self._isolation_read is None:
            from flag_cleanup import ts_flag_maps
            from flag_cleanup.piranha_runner import checkout_root

            base = os.path.realpath(checkout_root(self.root))
            self._isolation_read = ts_isolation.read(ts_flag_maps.listing(base), base)
            for reason in self._isolation_read.reasons:
                logger.warning("test isolation could not be established: %s", reason)
        return self._isolation_read

    def _proof(self, wrapper: str, isolated: bool = False) -> tuple[frozenset[str], frozenset[str]] | None:
        """The files of the checkout through which the folded wrapper's object can be reached
        (the file declaring it, and every file that declares or re-exports a name derived from
        it), or ``None`` when something in the checkout may reach it another way. ``isolated``:
        the candidate has a module registry of its own, so the other test files' uses are no
        concern (:mod:`ts_isolation`)."""
        key = (wrapper, isolated)
        if key not in self._proved:
            try:
                self._proved[key] = self._prove(wrapper, isolated)
            except Exception:  # noqa: BLE001 -- a shape the proof cannot read proves nothing
                self._proved[key] = None
        return self._proved[key]

    def _prove(self, wrapper: str, isolated: bool = False) -> tuple[frozenset[str], frozenset[str]] | None:
        """Sound by construction, resolving no import. The ESCAPE NAMES are the names through
        which the object holding the wrapper can be reached from outside its file: the exported
        declarations holding it and, file by file, the exported declarations derived from those.
        Every text file of the checkout is then read for every occurrence of every escape name,
        and each must be an import/export specifier, a call whose result is used only as the
        object of a literal-name read, or a namespace member of that kind (:func:`_misuse`). A
        string naming one of the modules is allowed only as an import source. Anything else, a
        file type the run does not parse that holds a name, or a file that cannot be read, refuses.
        A name assembled at run time is a documented limit."""
        import json
        import re

        from flag_cleanup import ts_flag_maps, ts_scope
        from flag_cleanup.piranha_runner import checkout_root

        base = os.path.realpath(checkout_root(self.root))
        homes = {os.path.realpath(h) for h in self.homes.get(wrapper, ())}
        if not homes:
            return None
        code: dict[str, str] = {}
        other: list[str] = []
        listed = ts_flag_maps.listing(base)
        setup = self._isolation()
        importers: dict[str, set[str]] = {}

        def exempt(path: str) -> bool:
            """A test file other than the candidate has a registry of its own, unless a setup
            file configures it or any other file imports it (it then runs in the importer's)."""
            if not isolated or setup.not_exempt(path) or not _declares_tests(code[path], path):
                return False
            if not importers:
                for other_path, text in code.items():
                    for token in _QUOTED.findall(text):
                        importers.setdefault(_stem(token), set()).add(other_path)
                importers[""] = set()
            return not (importers.get(_stem(path), set()) - {path})

        for path in listed:
            real = os.path.realpath(path)
            if os.path.splitext(path)[1] in _SUFFIXES:
                try:
                    code[real] = mock_stubs._read_exact(path)
                except (OSError, UnicodeDecodeError):
                    return None
            else:
                try:
                    with open(path, "rb") as handle:
                        head = handle.read(2)
                except OSError:
                    return None
                if not ts_flag_maps._inert(os.path.basename(path), head):
                    other.append(path)
        computed = not any(_OBJECT_METHOD_STRING.search(text) for text in code.values())
        names: set[str] = set()
        modules: set[str] = set(homes)
        for home in sorted(homes):
            tree = ts_syntax._parse(mock_stubs._read_exact(home), ts_scope.grammar(home))
            seed = _containers(tree, wrapper)
            if not seed:
                return None
            if _misuse(tree, set(seed - {"default"}), computed, wrapper) is not None or _this_escapes(tree) or _self_referenced(tree, wrapper):
                return None
            exported = _exported_names(tree, _derived(tree, set(seed - {"default"})))
            names |= exported - {"default"}
            if "default" in seed or "default" in exported:
                names.add("default")
        trees: dict[str, Node] = {}

        def tree_of(path: str) -> Node:
            if path not in trees:
                trees[path] = ts_syntax._parse(code[path], ts_scope.grammar(path))
            return trees[path]

        def package_names(paths: set[str]) -> set[str]:
            found: set[str] = set()
            for path in paths:
                here = os.path.dirname(path)
                while True:
                    manifest = os.path.join(here, "package.json")
                    if os.path.isfile(manifest):
                        try:
                            with open(manifest, encoding="utf-8") as handle:
                                label = json.load(handle).get("name")
                        except (OSError, ValueError, AttributeError):
                            label = None
                        if isinstance(label, str) and label:
                            found.add(label)
                        break
                    if here == base or os.path.dirname(here) == here:
                        break
                    here = os.path.dirname(here)
            return found

        def stems_of(paths: set[str]) -> set[str]:
            found: set[str] = set()
            for path in paths:
                stem = os.path.basename(path).split(".")[0]
                found.add(stem)
                if stem == "index":
                    found.add(os.path.basename(os.path.dirname(path)))
            return found

        files_with: set[str] = set()
        for _round in range(12):
            before = (frozenset(names), frozenset(modules))
            stems, packages = stems_of(modules), package_names(modules)
            words = sorted(n for n in names if n != "default")
            pattern = re.compile(r"(?<![\w$])(?:%s)(?![\w$])" % "|".join(re.escape(n) for n in words)) if words else None
            stem_pattern = re.compile(
                "|".join(["/(?:%s)(?![\\w-])" % "|".join(re.escape(x) for x in sorted(stems))] + [re.escape(pk) for pk in sorted(packages)])
            )
            for path, text in code.items():
                if path in homes:
                    continue
                named = pattern is not None and pattern.search(text) is not None
                stemmed = stem_pattern.search(text) is not None
                if not named and not stemmed and pattern is not None and "\\u" in text:
                    decoded = _UNICODE_ESCAPE.sub(lambda m: chr(int(m.group(1) or m.group(2), 16)), text)
                    if pattern.search(decoded) is not None and _escaped_identifier(tree_of(path), set(names)):
                        return None
                if not named and not stemmed:
                    continue
                root = tree_of(path)
                if _module_string_misused(root, path, modules, packages, mocks_ok=exempt(path)):
                    return None
                local, reexported, star = _module_locals(root, path, names, modules, packages)
                present = {
                    _text(n) for n in _walk(root)
                    if n.type in ("identifier", "shorthand_property_identifier", "shorthand_property_identifier_pattern", "property_identifier") and _text(n) in names
                }
                initial = present | local
                if not initial and not reexported and not star:
                    continue
                files_with.add(path)
                other_test = exempt(path)
                if not other_test and _misuse(root, initial, computed, wrapper) is not None:
                    return None
                got = _derived(root, initial)
                mine = _exported_names(root, got) | reexported
                if mine or star:
                    modules.add(path)
                names |= mine - {"default"}
                if "default" in mine:
                    names.add("default")
            if (frozenset(names), frozenset(modules)) == before:
                break
        else:
            return None
        if wrapper not in names:
            for path in files_with:
                # A test file other than the candidate's has its own module registry (as for mocks).
                if path not in homes and not exempt(path) and self._redeclared(wrapper, homes, {path}):
                    return None
        self._escape_names[(wrapper, isolated)] = frozenset(names)
        self._computed[(wrapper, isolated)] = computed
        words = [n.encode() for n in names if n != "default"]
        encodings = [w for n in names if n != "default" for w in (n.encode("utf-16-le"), n.encode("utf-16-be"), n.encode("utf-32-le"), n.encode("utf-32-be"))]
        for path in other:
            try:
                with open(path, "rb") as handle:
                    data = handle.read()
            except OSError:
                return None
            if any(w in data for w in words) or any(w in data for w in encodings):
                return None
            if path.endswith(_MARKUP) and any(
                _is_module_text(token, os.path.realpath(path), modules, packages)
                for token in _QUOTED.findall(data.decode("utf-8", "replace"))
            ):
                return None  # a component file loading the module by name, however it uses it
        return frozenset(modules), frozenset(package_names(modules))

    def _imports_isolated(self, source: str, language: str, here: str) -> bool:
        """Whether every import of the declared candidate resolves to a file declaring no test, or
        names a package outside the checkout. A test file it loads runs in its registry, and so
        does one behind an import this cannot resolve, a wildcard alias, or a computed or template
        specifier."""
        from flag_cleanup import cross_file_ts, ts_scope, wrapper_ts

        checked = self.__dict__.setdefault("_imports_checked", {})
        if here in checked:
            return checked[here]
        verdict = True
        root = ts_syntax._parse(source, language)
        for node in _walk(root):
            spec_node = None
            if node.type in ("identifier", "property_identifier", "shorthand_property_identifier", "shorthand_property_identifier_pattern"):
                if not _plain_loader_use(node):
                    verdict = False
                    break
                continue
            if node.type in ("import_statement", "export_statement"):
                spec_node = node.child_by_field_name("source")
                if spec_node is None:
                    continue
            elif node.type == "meta_property":
                parent = node.parent
                allowed = (
                    parent is not None
                    and parent.type == "member_expression"
                    and parent.child_by_field_name("object") == node
                    and _text(parent.child_by_field_name("property")) in _SAFE_IMPORT_META
                )
                if not allowed:
                    verdict = False
                    break
                continue
            elif node.type == "import_require_clause":
                spec_node = node.child_by_field_name("source")
            elif node.type == "call_expression":
                function = node.child_by_field_name("function")
                name = _text(function)
                if name in ("import", "require"):
                    arguments = node.child_by_field_name("arguments")
                    spec_node = arguments.named_children[0] if arguments is not None and arguments.named_children else None
                    if spec_node is None:
                        verdict = False
                        break
                elif name in ("import.meta.glob", "import.meta.globEager", "require.context"):
                    verdict = False
                    break
                else:
                    continue
            else:
                continue
            spec = cross_file_ts._string_value(spec_node)
            if spec is None or spec in ("module", "node:module"):
                verdict = False
                break
            found = ts_scope.resolve(here, spec, self.root)
            if found is None:
                if (
                    spec.startswith((".", "/"))
                    or _names_checkout_package(here, spec, self.root)
                    or not wrapper_ts.may_be_package(here, spec, self.root)
                ):
                    verdict = False
                    break
                continue
            try:
                with open(found, encoding="utf-8", errors="replace") as handle:
                    text = handle.read()
            except OSError:
                verdict = False
                break
            if _declares_tests(text, found):
                verdict = False
                break
        checked[here] = verdict
        return verdict

    def _candidate_clean(self, wrapper: str, source: str, language: str, here: str, proof, isolated: bool) -> bool:
        """The file holding the test is held to the full rule, whatever the isolation of the
        others: it runs in the registry the test runs in."""
        root = ts_syntax._parse(source, language)
        names, modules, packages = set(self._escape_names.get((wrapper, isolated), ())), set(proof[0]), set(proof[1])
        local, _exported, _star = _module_locals(root, here, names, modules, packages)
        present = {
            _text(n) for n in _walk(root)
            if n.type in ("identifier", "shorthand_property_identifier", "shorthand_property_identifier_pattern", "property_identifier") and _text(n) in names
        }
        initial = present | local
        return not initial or _misuse(root, initial, self._computed.get((wrapper, isolated), False), wrapper) is None

    def _redeclared(self, name: str, homes: set[str], reached: set[str]) -> bool:
        """Whether a reached file other than the wrapper's own declares or
        re-binds a member called ``name`` (a method, a property, an
        assignment, an export): the test's call may then be that one, which
        wraps or replaces the folded wrapper. A plain call ``x.name(…)`` is a use."""
        from flag_cleanup import ts_scope

        for real in reached - homes:
            try:
                text = mock_stubs._read_exact(real)
            except (OSError, UnicodeDecodeError):
                return True
            if name not in text:
                continue
            try:
                root = ts_syntax._parse(text, ts_scope.grammar(real))
            except Exception:  # noqa: BLE001
                return True
            for node in _walk(root):
                if node.type not in ("property_identifier", "identifier", "shorthand_property_identifier", "string_fragment") or _text(node) != name:
                    continue
                parent = node.parent
                if parent is not None and parent.type == "member_expression" and parent.child_by_field_name("property") == node:
                    grand = parent.parent
                    if grand is not None and grand.type == "call_expression" and grand.child_by_field_name("function") == parent:
                        continue
                return True
        return False

    def apply(self, paths: list[str]) -> None:
        from flag_cleanup import ts_scope

        for path in paths:
            if not path.endswith(_SUFFIXES):
                continue
            try:
                source = mock_stubs._read_exact(path)
            except (OSError, UnicodeDecodeError):
                continue
            language = ts_scope.grammar(path)
            if not ts_tests.is_test_file(source, language):
                continue

            def reach(spec: str, path: str = path) -> frozenset[str]:
                found = ts_scope.resolve(path, spec, self.root)
                if found is None:
                    return frozenset()
                real = os.path.realpath(found)
                here = os.path.realpath(path)
                reached = set()
                iso = self._isolation().of(here)
                if iso and not self._isolation().everywhere and not self._imports_isolated(source, language, here):
                    iso = False  # the candidate itself loads a test file, or something it cannot name
                for w in self.wrappers:
                    proof = self._proof(w, iso)
                    if proof is None or real not in proof[0]:
                        continue
                    # The file holding the test must not itself mock or load the module another way.
                    if _module_string_misused(ts_syntax._parse(source, language), here, set(proof[0]), set(proof[1])):
                        continue
                    if not self._candidate_clean(w, source, language, here, proof, iso):
                        continue
                    if w not in self._escape_names.get((w, iso), ()) and self._redeclared(w, {os.path.realpath(h) for h in self.homes.get(w, ())}, {here}):
                        continue
                    reached.add(w)
                return frozenset(reached)

            static: dict[str, frozenset[str]] = {}
            chosen, stays = decide(source, language, self.flag_key, self.wrappers, reach, static)
            if stays:
                self.notes[path] = "; ".join(f"{title!r}: {why}" for title, why in sorted(stays.items()))
            if not chosen:
                continue
            edited, deleted = ts_tests.delete_test_identities(source, language, chosen)
            if not deleted:
                continue
            key = os.path.abspath(path)
            self.spelled[key] = path
            self.originals[key] = source
            self.removals[key] = [mock_stubs.Removal(mock_stubs.OWN_TEST, test.title) for test in deleted]
            self.edited[key] = edited
            mock_stubs._write_exact(path, edited)


@dataclass
class RowPrepass(mock_stubs.Prepass):
    """Cuts, before the engine, the rows of a ``describe.each`` table naming one
    of the flag's keyless wrappers that the test-double pass does not handle (a
    wrapper that does not qualify for it). Each row is a test whose subject is
    the wrapper the run folds, admitted by the same whitelist
    (:func:`flag_cleanup.wrapper_ts._each_row`); it is listed with the deleted
    tests, and the pass owns the undo."""

    found: tuple = ()

    def apply(self, paths: list[str]) -> None:
        from flag_cleanup import cross_file_keys, ts_member_rows, wrapper_ts

        names = {w.name for w in self.found}
        root = self.repo_dir or ""
        files = ts_scope.Files(root)
        for path in paths:
            if not path.endswith(_SUFFIXES):
                continue
            try:
                source = mock_stubs._read_exact(path)
            except (OSError, UnicodeDecodeError):
                continue
            language = ts_scope.grammar(path)
            if not any(n in source for n in names) or not ts_tests.is_test_file(source, language):
                continue
            file = files.file(path, source)
            if file is None:
                continue
            scopes: set[str] = set()
            cut_names: set[str] = set()
            for node in cross_file_keys.walk(file.root):
                if node.type != "string_fragment" or node.text.decode("utf-8", "replace") not in names:
                    continue
                for wrapper in self.found:
                    if wrapper.name != node.text.decode("utf-8", "replace"):
                        continue
                    each = wrapper_ts._each_row(node, file, wrapper, root)
                    if each is not None:
                        scopes.add(each.scope)
                        cut_names.add(wrapper.name)
            if not scopes:
                continue
            independent = ts_isolation.independent(path, root)
            edited, cut = ts_member_rows.cut(source, language, frozenset(cut_names), frozenset(scopes), independent)
            if not cut:
                continue
            key = os.path.abspath(path)
            self.spelled[key] = path
            self.originals[key] = source
            self.removals[key] = ts_member_rows.removals(cut)
            self.edited[key] = edited
            mock_stubs._write_exact(path, edited)
