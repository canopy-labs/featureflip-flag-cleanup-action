"""Evaluate a Jest/Vitest ``expect(<literal>)`` assertion the fold produced.

A flag read inside ``expect`` folds to a boolean, whatever the matcher asserts:
``expect(useFlag("k")).toBeUndefined()`` becomes ``expect(true).toBeUndefined()``.
The trivial-assertion rules delete the passing ones (``expect(true).toBe(true)``);
this module finds the failing ones, which would ship as a red test.

Only a fixed matcher set is evaluated, so a verdict is never a guess:
``toBe``, ``toEqual`` and ``toStrictEqual`` with ``true``, ``false``,
``undefined``, ``null`` or ``void 0``; ``toBeTruthy``, ``toBeFalsy``,
``toBeDefined``, ``toBeUndefined`` and ``toBeNull``, each optionally after
``.not``. Anything else, or an ``expect`` that is not a whole statement, has no
verdict.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable

from tree_sitter import Node

from flag_cleanup import ts_new, ts_syntax

_WRAPPERS = frozenset({"parenthesized_expression", "as_expression", "non_null_expression", "satisfies_expression"})
_VALUE_MATCHERS = frozenset({"toBe", "toEqual", "toStrictEqual"})
_NULLARY = frozenset({"toBeTruthy", "toBeFalsy", "toBeDefined", "toBeUndefined", "toBeNull"})


def _text(node: Node) -> str:
    return node.text.decode("utf-8", "replace")


def _unwrap(node: Node) -> Node:
    while node.type in _WRAPPERS and node.named_children:
        node = node.named_children[0]
    return node


def _callee_name(call: Node) -> str | None:
    function = call.child_by_field_name("function")
    return _text(function) if function is not None and function.type == "identifier" else None


def literal(node: Node | None) -> tuple[bool, object]:
    """``(known, value)`` of a literal an assertion compares with: a bool, or
    the strings ``"undefined"`` / ``"null"``."""
    if node is None:
        return False, None
    text = " ".join(_text(_unwrap(node)).split())
    if text == "true":
        return True, True
    if text == "false":
        return True, False
    if text in ("undefined", "void 0"):
        return True, "undefined"
    if text == "null":
        return True, "null"
    return False, None


def holds(matcher: str, argument: Node | None, value: bool) -> bool | None:
    """Whether ``expect(<value>).<matcher>(argument)`` passes; None when it
    cannot be said."""
    if matcher == "toBeTruthy":
        return value
    if matcher == "toBeFalsy":
        return not value
    if matcher in ("toBeUndefined", "toBeNull"):
        return False
    if matcher == "toBeDefined":
        return True
    if matcher in _VALUE_MATCHERS:
        known, expected = literal(argument)
        return (expected is value) if known else None  # identity: bools
    return None


def evaluate_expectation(expect: Node, value: bool) -> bool | None:
    """Whether the statement ``expect(<x>)[.not].<matcher>(<literal>?)`` passes
    when ``<x>`` is ``value``; None when ``expect`` is not exactly the subject
    of such a statement, or its matcher is not one this evaluates."""
    chain = expect.parent
    negated = False
    while chain is not None and chain.type == "member_expression":
        label = chain.child_by_field_name("property")
        if label is not None and _text(label) == "not" and chain.parent is not None and chain.parent.type == "member_expression":
            negated = not negated
            chain = chain.parent
            continue
        break
    if chain is None or chain.type != "member_expression":
        return None
    matcher_call = chain.parent
    if matcher_call is None or matcher_call.type != "call_expression" or matcher_call.child_by_field_name("function") != chain:
        return None
    statement = matcher_call.parent
    if statement is not None and statement.type == "await_expression":
        statement = statement.parent
    if statement is None or statement.type != "expression_statement":
        return None
    label = chain.child_by_field_name("property")
    call_arguments = matcher_call.child_by_field_name("arguments")
    named = call_arguments.named_children if call_arguments is not None else []
    if label is None or len(named) > 1:
        return None
    method = _text(label)
    if method not in _VALUE_MATCHERS and method not in _NULLARY:
        return None
    if (method in _NULLARY) != (not named):
        return None
    held = holds(method, named[0] if named else None, value)
    return None if held is None else held != negated


def _failing(source: str, language: str) -> Counter[str]:
    """Each ``expect(true|false)…`` statement that cannot pass, by its text."""
    found: Counter[str] = Counter()
    if "expect" not in source:
        return found
    root = ts_syntax._parse(source, language)
    for node in ts_syntax._walk(root):
        if node.type != "call_expression" or _callee_name(node) != "expect":
            continue
        arguments = node.child_by_field_name("arguments")
        if arguments is None or len(arguments.named_children) != 1:
            continue
        known, value = literal(arguments.named_children[0])
        if not known or not isinstance(value, bool):
            continue
        if evaluate_expectation(node, value) is False:
            statement = node
            while statement.parent is not None and statement.parent.type != "expression_statement":
                statement = statement.parent
            found[" ".join(_text(statement.parent or statement).split())] += 1
    return found


def failing(before: str, after: str, language: str) -> list[str]:
    """The assertions ``after`` holds, more than ``before`` did, that can only
    fail: ``expect(true)`` / ``expect(false)`` with a matcher the literal
    cannot satisfy. One the customer already wrote is in ``before`` too."""
    if before == after or language not in ("ts", "tsx", "js"):
        return []
    old = _failing(before, language)
    return [
        text
        for text, count in _failing(after, language).items()
        for _ in range(count - old.get(text, 0))
    ]


#: Matchers and assertions that something was CALLED with given arguments
#: (Jest/Vitest, Sinon and Chai-Sinon spellings).
_CALLED_WITH = re.compile(
    r"^(?:to(?:HaveBeen|Be)(?:Last|Nth)?Called(?:Exactly)?(?:Once)?With|(?:last|nth)CalledWith"
    r"|(?:always)?[cC]alled(?:Once|Twice|Thrice)?With(?:Exactly|Match)?(?:Once)?|(?:always)?[cC]alledWithNew)$"
)
#: Members through which a test reads what a mock was called with.
_CALL_RECORDS = re.compile(
    r"\.\s*(?:mock\s*\.\s*(?:calls|lastCall)|calls|args|firstCall|secondCall|thirdCall|lastCall|getCall|getCalls)\b"
)
#: Roots of an assertion statement: ``expect(…)…``, ``expect.soft(…)…``,
#: Node's and Chai's ``assert``/``assert.*``.
_ASSERTION_ROOTS = frozenset({"expect", "assert"})
_NAMES = frozenset({"identifier", "shorthand_property_identifier_pattern", "shorthand_property_identifier"})


def _key_names(root: Node, key: str, names: frozenset[str]) -> frozenset[str]:
    """``names`` (the run's constants proven to hold the key, ``K`` and
    ``Keys.K``) and every ``const`` of the file whose value is the key."""
    found = set(names)
    for node in ts_syntax._walk(root):
        if node.type != "variable_declarator":
            continue
        name, value = node.child_by_field_name("name"), node.child_by_field_name("value")
        if name is not None and name.type == "identifier" and value is not None and _is_key(value, key):
            found.add(_text(name))
    return frozenset(found)


def _is_key(node: Node, key: str) -> bool:
    node = _unwrap(node)
    return node.type in ("string", "template_string") and _text(node)[1:-1] == key


def _spells_key(node: Node, key: str, names: frozenset[str]) -> bool:
    for child in ts_syntax._walk(node):
        if child.type in ("string", "template_string") and _text(child)[1:-1] == key:
            return True
        if child.type in ("identifier", "member_expression") and " ".join(_text(child).split()) in names:
            return True
    return False


def _negated(chain: Node | None) -> bool:
    """Whether a matcher chain reads ``.not`` anywhere before its matcher."""
    while chain is not None and chain.type == "member_expression":
        label = chain.child_by_field_name("property")
        if label is not None and _text(label) == "not":
            return True
        chain = chain.child_by_field_name("object")
    return False


def _record_names(root: Node) -> frozenset[str]:
    """Names bound, at any depth and through destructuring, to what a mock
    recorded (``const calls = m.mock.calls``, ``const [[k]] = m.mock.calls``,
    ``const first = calls[0]``), to a fixpoint."""
    bound: set[str] = set()
    declarators = [n for n in ts_syntax._walk(root) if n.type == "variable_declarator"]
    while True:
        grew = False
        for node in declarators:
            value = node.child_by_field_name("value")
            pattern = node.child_by_field_name("name")
            if value is None or pattern is None or not _records(value, bound):
                continue
            for n in [pattern, *ts_syntax._walk(pattern)]:
                if n.type in _NAMES and _text(n) not in bound:
                    bound.add(_text(n))
                    grew = True
        if not grew:
            return frozenset(bound)


def _records(node: Node, bound: frozenset[str] | set[str]) -> bool:
    """Whether ``node`` reads what a mock recorded: a call-record member, or
    a name bound to one."""
    if _CALL_RECORDS.search(_text(node)):
        return True
    return any(n.type == "identifier" and _text(n) in bound for n in ts_syntax._walk(node))


def _assertion_root(call: Node) -> str | None:
    """``expect`` / ``assert`` when ``call``'s callee chain starts there."""
    node = call.child_by_field_name("function")
    while node is not None:
        if node.type == "identifier":
            return _text(node) if _text(node) in _ASSERTION_ROOTS else None
        if node.type == "member_expression":
            node = node.child_by_field_name("object")
        elif node.type == "call_expression":
            node = node.child_by_field_name("function")
        else:
            return None
    return None


def called_with_key(
    source: str, language: str, key: str, names: frozenset[str] = frozenset(),
    unrelated: Callable[[Node], bool] | None = None,
) -> list[str]:
    """Each assertion in ``source`` that something was called with the key
    (the literal, or a constant holding it: ``names``, or a ``const`` of the
    file): a called-with matcher whose arguments spell it
    (``expect(m).toHaveBeenCalledWith('k', …)``, ``sinon.assert.calledWith(m,
    'k')``, ``calledOnceWithMatch``), or an ``expect``/``expect.soft``/``assert``
    statement that reads a mock's recorded calls (``m.mock.calls``, directly or
    through a name bound to them) and spells the key. A ``.not`` called-with
    matcher is not one: it passes once nothing makes the call. ``unrelated``
    is asked of each called-with matcher, and one it proves is about something
    other than the flag (:mod:`flag_cleanup.ts_key_calls`) is left out."""
    if language not in ("ts", "tsx", "js") or (key not in source and not any(n in source for n in names)):
        return []
    found: list[str] = []
    root = ts_syntax._parse(source, language)
    names = _key_names(root, key, frozenset(n for n in names if n))
    records = _record_names(root)
    for node in ts_syntax._walk(root):
        if node.type != "call_expression":
            continue
        function = node.child_by_field_name("function")
        arguments = node.child_by_field_name("arguments")
        if function is None or arguments is None:
            continue
        hit = False
        if function.type == "member_expression":
            label = function.child_by_field_name("property")
            subject = function.child_by_field_name("object")
            if label is not None and _CALLED_WITH.match(_text(label)) and not _negated(subject):
                hit = _spells_key(arguments, key, names)
                if hit and unrelated is not None and unrelated(node):
                    continue
        if not hit and (node.parent is None or node.parent.type not in ("member_expression", "call_expression")):
            # The outermost call of an assertion statement: `expect(…).x.y(…)`,
            # `expect.soft(…)…`, `assert.deepStrictEqual(…)`, `assert(…)`. A
            # `.not` does not exempt it: `calls[0][0]` throws once no call is
            # recorded, whatever the matcher.
            if _assertion_root(node) is not None:
                hit = _records(node, records) and _spells_key(node, key, names)
        if hit:
            found.append(ts_new.plain(" ".join(_text(node).split()))[:160])
    return found
