"""Delete a Python test the fold left asserting only the removed value.

A flag read inside an ``assert`` folds to a literal. When the assertion becomes
``assert False``, the test was about the branch this removal deletes
(:mod:`flag_cleanup.failing_assertions`). This pass deletes the whole test, and
only when all of these hold:

* the assertion, as the customer wrote it, was the flag's own accessor call
  (a call handed the key as a string) or its negation, or compared with
  ``is``/``is not``/``==``/``!=`` against ``True`` or ``False``;
* every other statement of the test is the read's own setup: an assignment of a
  literal, a name, an attribute chain, a container of those or a constructor
  (``user = UserFactory()``), or a docstring. A call statement (``check.equal(...)``,
  ``resp.raise_for_status()``, ``obj.full_clean()``, an imported helper), a
  ``with``, a loop or a condition keeps the refusal, as does any assertion-like
  call inside an assigned value (up to three levels through the file's own functions);
* the test is not skipped, and is a module-level function or a method of a
  class that keeps another statement;
* nothing the test used and the module defines (a helper, a constant) is left
  unreferenced;
* nothing else in the checkout spells its name (the caller checks that).

A test that also asserts another key, a log record or any other behaviour keeps
the refusal: the pull request names the assertion and the reviewer decides.
"""

from __future__ import annotations

import ast
import re

from flag_cleanup import failing_assertions, python_view
from flag_cleanup.removed_state_tests import Outcome

_VOCABULARY = re.compile(
    r"^(?:assert\w*|expect\w*|verify\w*|check\w*|fail\w*|raises|warns|deprecated_call|skip\w*|xfail|importorskip"
    r"|approx|flunk|subTest)$"
)
_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
_SKIPS = re.compile(r"skip|xfail")
_DEPTH = 3


def resolve(before: str, after: str, flag_key: str) -> Outcome | None:
    """``after`` without each test whose only assertions the fold made ``assert
    False``; ``None`` when there are none or any of them cannot be resolved."""
    if before == after or not flag_key or "\r" in before or "\r" in after:
        return None  # a CRLF file keeps the refusal: the deletion edits whole lines of one ending
    failing = failing_assertions.failing(before, after, "python")
    if not failing:
        return None
    try:
        old_tree, new_tree = python_view.parse(before), python_view.parse(after)
    except (SyntaxError, ValueError):
        return None
    old = _tests(old_tree)
    new = _tests(new_tree)
    if old is None or new is None:
        return None
    tests = {id(t) for t, _ in new.values()}
    functions = {n.name: n for n in ast.walk(new_tree) if isinstance(n, _FUNCTIONS) and id(n) not in tests}
    handled = 0
    doomed: list[tuple[str, ast.AST, ast.AST | None]] = []
    for name, (test, owner) in new.items():
        statements = [s for s in ast.walk(test) if isinstance(s, ast.Assert) and _false(s.test)]
        if not statements:
            continue
        if name not in old or _skipped(test) or _skipped(owner) or _parametrized(test) or _parametrized(owner):
            return None
        changed = 0
        was_body = list(old[name][0].body)
        index = 0
        for now in test.body:
            # The fold (and the unread-local pass after it) may have dropped
            # plain `name = value` statements of the original; nothing else.
            while index < len(was_body) and _plain_local(was_body[index]) and not _same(was_body[index], now):
                index += 1
            if index >= len(was_body):
                return None
            was = was_body[index]
            index += 1
            if _same(was, now):
                # A whitelist: the read's own setup, and nothing that can assert.
                if not _setup(now) or _asserts(now, functions, _DEPTH):
                    return None
                continue
            if not _the_fold_made_it_fail(was, now, flag_key):
                return None
            changed += 1
        if any(not _plain_local(left) for left in was_body[index:]):
            return None
        # An `assert False` the customer already wrote is theirs: it was not
        # a read the fold folded.
        if changed != len(statements):
            return None
        handled += changed
        doomed.append((name, test, owner))
    if handled != len(failing) or not doomed:
        return None
    removed_ids = {id(t) for _, t, _ in doomed}
    # Neither a class nor the module may be left with no test: a runner told to run
    # either by name would fail.
    for _, _, owner in doomed:
        if owner is not None and not any(
            isinstance(s, _FUNCTIONS) and s.name.startswith("test") and id(s) not in removed_ids for s in owner.body
        ):
            return None
    if not any(t.name.startswith("test") and id(t) not in removed_ids for t, _ in new.values()):
        return None
    data = after.encode("utf-8")
    starts = _line_starts(data)
    spans = []
    for _, test, _ in doomed:
        first = min([test.lineno, *[d.lineno for d in test.decorator_list]])
        # The comment lines directly above go with it (a tool directive stays).
        while first > 1 and _plain_comment(data[starts[first - 2] : starts[first - 1]].decode("utf-8", "replace")):
            first -= 1
        spans.append((starts[first - 1], starts[test.end_lineno] if test.end_lineno < len(starts) else len(data), test))
    if _stranded(new_tree, [t for _, t, _ in doomed]):
        return None
    from flag_cleanup import python_overrides

    content = after
    for start, end, _ in sorted(spans, key=lambda s: s[0], reverse=True):
        content = python_overrides._delete_lines(content, start, end)
    try:
        python_view.parse(content)
    except (SyntaxError, ValueError):
        return None
    if failing_assertions.failing(before, content, "python"):
        return None
    ordered = sorted(doomed, key=lambda d: d[1].lineno)
    names = tuple(dict.fromkeys(t.name for _, t, _ in ordered))
    titles = tuple(name for name, _, _ in ordered)
    return Outcome(content, titles, names)


_DIRECTIVE = re.compile(r"noqa|type:|pragma|pylint|fmt:|isort|mypy|pyright|ruff|flake8|nosec|coding[:=]", re.IGNORECASE)


def _plain_comment(line: str) -> bool:
    text = line.strip()
    return text.startswith("#") and not text.startswith("#!") and not _DIRECTIVE.search(text)


def _parametrized(node: ast.AST | None) -> bool:
    return node is not None and any("parametrize" in ast.unparse(d) for d in getattr(node, "decorator_list", ()))


def _inert_value(node: ast.AST | None) -> bool:
    """A value that builds no behaviour: a literal, a name, an attribute chain, a container of those,
    or a constructor (a CamelCase callee, a ``*Factory``) handed such values."""
    if node is None or isinstance(node, (ast.Constant, ast.Name)):
        return True
    if isinstance(node, ast.Attribute):
        return _inert_value(node.value)
    if isinstance(node, ast.UnaryOp):
        return _inert_value(node.operand)
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        return all(_inert_value(e) for e in node.elts)
    if isinstance(node, ast.Dict):
        return all(_inert_value(e) for e in [*node.keys, *node.values] if e is not None)
    if isinstance(node, ast.Call):
        callee = node.func
        terminal = callee.id if isinstance(callee, ast.Name) else callee.attr if isinstance(callee, ast.Attribute) else ""
        return (
            bool(terminal)
            and (terminal[:1].isupper() or terminal.endswith("Factory"))
            and all(_inert_value(a) for a in node.args)
            and all(_inert_value(k.value) for k in node.keywords)
        )
    return False


def _setup(statement: ast.stmt) -> bool:
    """The only statements besides the assertion a deleted test may hold: an assignment of an inert
    value, and a docstring. A call statement, a ``with``, a loop or a condition may check anything."""
    if _docstring(statement):
        return True
    if isinstance(statement, ast.Assign):
        return all(isinstance(t, (ast.Name, ast.Attribute, ast.Subscript)) for t in statement.targets) and _inert_value(statement.value)
    if isinstance(statement, ast.AnnAssign):
        return _inert_value(statement.value)
    return False


def _same(left: ast.AST, right: ast.AST) -> bool:
    return ast.dump(left) == ast.dump(right)


def _plain_local(statement: ast.stmt) -> bool:
    return (
        isinstance(statement, ast.Assign)
        and len(statement.targets) == 1
        and isinstance(statement.targets[0], ast.Name)
        and not any(isinstance(n, ast.Call) for n in ast.walk(statement.value))
    )


def _the_fold_made_it_fail(was: ast.stmt, now: ast.stmt, key: str) -> bool:
    """``was`` asserted the flag's read (:func:`_reads_the_flag`) and ``now`` is
    the same assertion, message and all, with ``False`` in its place."""
    if not (isinstance(was, ast.Assert) and isinstance(now, ast.Assert) and _false(now.test)):
        return False
    same_message = (was.msg is None and now.msg is None) or (
        was.msg is not None and now.msg is not None and ast.dump(was.msg) == ast.dump(now.msg)
    )
    return same_message and _reads_the_flag(was.test, key)


def _tests(tree: ast.AST) -> dict[str, tuple[ast.AST, ast.ClassDef | None]] | None:
    """Each test function of ``tree`` by qualified name, with its class;
    ``None`` when a name repeats (a later definition shadows an earlier one)."""
    found: dict[str, tuple[ast.AST, ast.ClassDef | None]] = {}

    def visit(node: ast.AST, prefix: str, owner: ast.ClassDef | None) -> bool:
        for child in getattr(node, "body", []):
            if isinstance(child, _FUNCTIONS) and child.name.startswith("test"):
                key = f"{prefix}{child.name}"
                if key in found:
                    return False
                found[key] = (child, owner)
            elif isinstance(child, ast.ClassDef):
                if not visit(child, f"{prefix}{child.name}.", child):
                    return False
        return True

    return found if visit(tree, "", None) else None


def _false(node: ast.AST) -> bool:
    return isinstance(node, ast.Constant) and node.value is False


def _docstring(statement: ast.stmt) -> bool:
    return isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Constant) and isinstance(statement.value.value, str)


def _skipped(test: ast.AST) -> bool:
    return any(_SKIPS.search(ast.unparse(d)) for d in getattr(test, "decorator_list", ()))


def _reads_the_flag(test: ast.AST, key: str) -> bool:
    """The assertion's subject was one call handed the key, bare, negated or
    compared with a boolean literal."""
    while isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
        test = test.operand
    if isinstance(test, ast.Compare):
        if (
            len(test.ops) != 1
            or not isinstance(test.ops[0], (ast.Is, ast.IsNot, ast.Eq, ast.NotEq))
            or not (isinstance(test.comparators[0], ast.Constant) and isinstance(test.comparators[0].value, bool))
        ):
            return False
        test = test.left
    if not isinstance(test, ast.Call):
        return False
    arguments = [*test.args, *[k.value for k in test.keywords]]
    return any(isinstance(a, ast.Constant) and a.value == key for a in arguments)


def _asserts(node: ast.AST, functions: dict[str, ast.AST], depth: int) -> bool:
    """Whether a statement asserts, or may: see the module docstring."""
    for inner in ast.walk(node):
        if isinstance(inner, (ast.Assert, ast.Raise, ast.Yield, ast.YieldFrom, ast.Await)):
            return True
        if isinstance(inner, ast.Call):
            callee = inner.func
            name = callee.id if isinstance(callee, ast.Name) else callee.attr if isinstance(callee, ast.Attribute) else None
            if name is None or _VOCABULARY.match(name):
                return True
            if isinstance(callee, ast.Name) and callee.id in functions:
                if depth <= 0 or _asserts(functions[callee.id], functions, depth - 1):
                    return True
    return False


def _stranded(tree: ast.AST, doomed: list[ast.AST]) -> bool:
    """Whether a name the module defines at its top level, used by the doomed
    tests, is referenced by nothing else once they go."""
    defined = {}
    for node in getattr(tree, "body", []):
        if isinstance(node, (*_FUNCTIONS, ast.ClassDef)):
            defined[node.name] = node
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    defined[target.id] = node
    gone = {id(n) for d in doomed for n in ast.walk(d)}
    used = {n.id for d in doomed for n in ast.walk(d) if isinstance(n, ast.Name)}
    for name in used & defined.keys():
        if name.startswith("test"):
            continue
        own = {id(n) for n in ast.walk(defined[name])}
        if not any(
            isinstance(n, ast.Name) and n.id == name and id(n) not in gone and id(n) not in own for n in ast.walk(tree)
        ) and not any(isinstance(n, ast.Attribute) and n.attr == name and id(n) not in gone for n in ast.walk(tree)):
            return True
    return False


def _line_starts(data: bytes) -> list[int]:
    starts = [0]
    for index, byte in enumerate(data):
        if byte == 0x0A:
            starts.append(index + 1)
    return starts
