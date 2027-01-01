"""Resolve a Python flag read the transform left bound to a name.

``use_legacy = client.variation(…)`` becomes ``use_legacy = True`` in the
engine, and stops there. Finishing it means deleting the binding AND rewriting
every reference to it, two edits in different places, which needs the whole
file in hand and a scope analysis no query rule has. So it happens here, after
the engine has run:

* :func:`inline_literal_bindings` replaces the name with the literal, or with a
  call to :func:`marker_for`'s marker so that the engine can create the literal
  inside its own cascade, and deletes the binding.

Folding the literal conditions that result, multi-statement branches and
``elif True:`` included, is the engine's job: it re-indents what it splices.

Everything here still answers to Gate 1: this runs before it, so an edit that
produces something CPython will not parse is caught and the whole transform
rolled back, exactly as an engine-produced one would be.
"""

from __future__ import annotations

import ast
import bisect
import hashlib
import io
import re
import symtable
import tokenize
from collections import Counter
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from functools import cached_property, lru_cache

from flag_cleanup import python_view


#: Bound purely as a runaway guard. Each rewrite strictly removes a binding,
#: and there are finitely many, so this terminates on its own.
_MAX_ROUNDS = 200

#: Shared verbatim with :data:`flag_cleanup.kotlin_sentinel._SENTINEL_PREFIX`,
#: and it has to be here: a Python wrapper call is replaced whole by
#: ``<sentinel>(True)``, which the marker rule folds to that argument. A language
#: whose sentinel keeps the call's own arguments must not share this identifier:
#: see :func:`flag_cleanup.ts_fold.marker_for`.
_MARKER_PREFIX = "__ff_cleanup_"


def _line_start(data: bytes, position: int) -> int:
    return data.rfind(b"\n", 0, position) + 1


def _line_end(data: bytes, position: int) -> int:
    found = data.find(b"\n", position)
    return len(data) if found == -1 else found + 1


def _indent_of(data: bytes, line_start: int) -> bytes:
    line = data[line_start : _line_end(data, line_start)]
    return line[: len(line) - len(line.lstrip())]


# ---------------------------------------------------------------------------
# A read bound to a name (#2672)
# ---------------------------------------------------------------------------


def marker_for(flag_key: str) -> str:
    """The call this pass stands in for an inlined read of ``flag_key``.

    A valid Python identifier whatever the key looks like (hex only), and
    derived from the key rather than random so a run is reproducible and a
    failure can be reasoned about from the flag alone — both for
    :func:`~flag_cleanup.kotlin_sentinel.sentinel_for`'s reasons.
    """
    digest = hashlib.sha256(flag_key.encode("utf-8")).hexdigest()[:16]
    return f"{_MARKER_PREFIX}{digest}"


def inline_literal_bindings(
    before: str, after: str, marker: str | None = None
) -> str:
    """Inline a local the transform bound to a boolean literal, and drop it.

    ``use_legacy = client.variation(…)`` becomes ``use_legacy = True`` and
    stops there: Python has no built-in ``variable_inline_cleanup`` and no
    rules file of ours can supply one, because the useful cases need the
    binding DELETED and its references rewritten in the same breath — two
    edits in different places, which is a whole-file text job rather than a
    query rewrite. So this ran into the residue gate and the file was refused,
    making Python the only language of the eleven where an ordinary shape
    failed the run outright rather than producing a pull request.

    Inlining turns ``if use_legacy:`` into ``if True:``, which the engine then
    folds. Neither step finishes the job alone.

    The safety argument has two halves, and neither can see what the other
    does. Both must hold, per name:

    * **``symtable`` — CPython's own binding analysis — must show the name as
      a plain local of the function that binds it, which no scope nested in
      that function mentions.** This is what stops the rewrite that runs and
      is wrong: two functions can each say ``use_legacy``, one binding a
      local and the other reading a module global, and every occurrence in
      the file balances. Only a scope analysis can tell those apart, and it
      also says why the OTHER function never matters: a local is invisible
      outside the function that binds it and the scopes nested in it, so
      everything here is judged within that one function, its own reads
      rewritten and every other function's left alone. Requiring a FUNCTION
      scope is the same call
      ``ts_const.toml`` makes for an exported const — a module-level or
      class-body binding is public API, its importers do not contain the flag
      key so they are not even in the candidate set, and deleting it would
      break a file this run cannot see.
    * **every NAME token spelling the name within that function's lines must
      be one this analysis models** — the binding itself, a load in its body,
      an attribute, or a keyword-argument name.
      This is the completeness half, and it is what makes the first half
      trustworthy: ``except E as use_legacy`` is a second binder that symtable
      describes in exactly the same words as the assignment, and that carries
      no ``Name`` node to be found by walking for binding contexts. Counting
      tokens sees it without having to know what it is, which closes the
      binder forms nobody here has enumerated — including any a later Python
      adds. Enumerating re-binding forms is what leaked twice in TypeScript;
      this does not enumerate them.

    Differential per NAME rather than per file. ``DEBUG = False`` sits at the
    top of a great many modules, so bailing on any file that already binds a
    literal would mean this pass almost never fires. A
    name already bound to a literal BEFORE the transform is the customer's and
    is left alone; only a name the transform newly bound to one is inlined.

    ``marker``, when given, is substituted as ``marker(True)`` in place of the
    bare literal so the caller can run the engine over the result and have the
    literal created INSIDE its cascade — see
    ``rules/python.toml``'s marker rule and
    :func:`flag_cleanup.piranha_runner._inline_bound_reads` for why a literal
    written here reaches no edge and stops where it lands (#3029). Passing
    ``None`` substitutes the literal directly, which is what the later,
    engine-less call still does as the fallback for a file the marker pass
    declined.
    """
    if after == before:
        return after
    if marker is not None and marker in after:
        # Astronomically unlikely — a SHA-256 prefix behind a reserved-looking
        # name — and refused rather than worked around, exactly as
        # `kotlin_sentinel` refuses its own: once the name is already in the
        # file, "did a marker survive the engine?" cannot tell ours from
        # theirs, and that question is the only thing standing between a
        # broken identifier and a pull request. Returning `after` unchanged
        # leaves the binding standing, which the residue gate then refuses
        # loudly.
        return after
    preexisting = _literal_binding_names(before)
    if preexisting is None:  # pragma: no cover - Gate 1 owns unparseable input
        return after
    for _ in range(_MAX_ROUNDS):
        rewritten = _inline_once(after, preexisting, marker)
        if rewritten is None:
            return after
        after = rewritten
    return after  # pragma: no cover - bounded by the number of bindings


# Cached: one file's `before` is asked about once per rewrite of it.
@lru_cache(maxsize=4)
def _literal_binding_names(source: str) -> frozenset[tuple[tuple[str, ...], str]] | None:
    """``(scope path, name)`` for each name ``source`` already binds to a
    boolean literal; ``None`` if unparseable.

    Keyed by the enclosing ``def``/``class`` names, not by the name alone:
    ``res = False`` in one function says nothing about the ``res`` another
    function binds, and keying by name would refuse a flag read in every
    function of a module where any one of them already held a literal.
    """
    try:
        tree = python_view.parse(source)
    except (SyntaxError, ValueError):
        return None
    return frozenset(
        (path, binding[0])
        for node, path, _owner in _scoped_statements(tree)
        if (binding := _literal_binding(node)) is not None
    )


#: The ``ast`` nodes that open a scope a plain assignment can sit in directly.
_SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)


def _scoped_statements(
    tree: ast.AST,
) -> list[tuple[ast.AST, tuple[str, ...], ast.AST]]:
    """Every STATEMENT with the ``def``/``class`` names enclosing it and its
    innermost enclosing scope node (the module itself at top level).

    Statements only, reached through the fields that hold blocks: a binding
    this module rewrites is a statement, and no expression can contain one
    (a lambda's body is an expression), so walking expressions would only
    cost time. For the same reason a lambda or a comprehension is never an
    owner: a statement's scope is the nearest ``def``/``class``.
    """
    found: list[tuple[ast.AST, tuple[str, ...], ast.AST]] = []
    stack: list[tuple[ast.AST, tuple[str, ...], ast.AST]] = [(tree, (), tree)]
    while stack:
        node, path, owner = stack.pop()
        if node is not tree:  # identity: Python ast nodes
            found.append((node, path, owner))
        if isinstance(node, _SCOPES):
            path, owner = path + (node.name,), node
        for block in _blocks(node):
            stack.extend((statement, path, owner) for statement in block)
    return found


def _blocks(node: ast.AST) -> list[list[ast.AST]]:
    """The statement lists directly inside ``node``."""
    blocks = [
        block
        for field in ("body", "orelse", "finalbody")
        if isinstance(block := getattr(node, field, None), list)
    ]
    for holder in [*getattr(node, "handlers", ()), *getattr(node, "cases", ())]:
        blocks.append(holder.body)
    return blocks


def _literal_binding(node: ast.AST) -> tuple[str, bool] | None:
    """``(name, value)`` if ``node`` binds one plain name to ``True``/``False``.

    Only a single-target assignment qualifies. ``a = b = <read>`` and
    ``a, b = <read>, x`` are left to the residue gate: both need the statement
    kept for the other binding's sake, which is a different edit from the one
    this module makes.
    """
    if isinstance(node, ast.Assign):
        if len(node.targets) != 1:
            return None
        target = node.targets[0]
    elif isinstance(node, ast.AnnAssign):
        target = node.target
    else:
        return None
    value = node.value
    if not isinstance(target, ast.Name) or not isinstance(value, ast.Constant):
        return None
    # `is`, not `==`: `1 == True`, and folding `count = 1` would be a rewrite
    # of arithmetic rather than of a flag.
    if value.value is not True and value.value is not False:
        return None
    return target.id, value.value


def _inline_once(
    source: str, preexisting: frozenset[tuple[tuple[str, ...], str]], marker: str | None = None
) -> str | None:
    """Inline the first eligible binding; ``None`` if there is none.

    One edit per call with a re-parse between: a deletion moves every offset
    after it, so a batch of edits computed against the original text would be
    stale for every edit after the first.
    """
    analysis = _Analysis.of(source, preexisting)
    if analysis is None:
        return None
    for node, name, value, owner in analysis.candidates(preexisting):
        if isinstance(owner, (ast.FunctionDef, ast.AsyncFunctionDef)) and analysis.finished(name, owner):
            continue
        if analysis.refusal(name, node, owner) is not None:
            continue
        edited = analysis.edit(name, value, node, owner, marker)
        if edited is not None:
            return edited
    return None


def settled_bindings(source: str, before: str | None = None) -> frozenset[tuple[int, int]]:
    """``(line, column)`` of each literal binding that is a FINISHED fold.

    ``x = True`` in one arm of an ``if``/``elif``/``else`` chain (or one
    ``case`` of a ``match``) whose other arm binds ``x`` to something else
    cannot be inlined: at the reads after
    the chain either value may arrive, so the local and its readers have to
    stay, and the fold is as complete as ``{"k": True}`` is. The residue gate
    skips these; every other literal binding still counts.

    Narrow on purpose, since every condition is what makes "either value may
    arrive" true and leaving one out turns a stopped fold into a shipped one:

    * the binding is a statement directly in one arm of the chain, inside a
      function (``_confined_to_its_function`` holds: a plain local no nested
      scope mentions);
    * another arm binds the name directly too, to anything but the same
      literal (``x = True`` in both arms is a constant, which the inliner's
      refusal still reports), and holds no ``return``, ``raise``, ``break``
      or ``continue`` that could keep its value from the reads after the
      chain;
    * every NAME token spelling the name in the function is one of those
      bindings, a load, an attribute or a keyword name, so no ``except ... as``,
      ``for``, ``del``, ``global`` or later re-binding hides anywhere (the
      inliner's own completeness count);
    * every load is after the chain, so none sees one arm's value alone: not
      a read inside an arm, and not one before the chain that a loop could
      bring back to;
    * nothing in the function can make an arm, the chain or its reads dead:
      no test of the function's own code holds a literal the transform wrote
      (:func:`_written_tests`; ``before`` is the file the transform started
      from, and without it every literal in a test counts), and no block on
      the way from the function to the chain holds a statement that always
      leaves (:func:`_leaves_early`).
    """
    kept = _kept_tests(before) if before is not None else frozenset()
    if kept is None:
        return frozenset()
    return frozenset((line, column) for line, column, *_identity in _settled(source, kept))


def new_settled_bindings(before: str, after: str) -> frozenset[tuple[int, int]]:
    """:func:`settled_bindings` of ``after`` that the transform made.

    The residue gate compares counts, so only these may be skipped, and only
    in ``after``: a customer's literal binding that the fold merely turned
    from unsettled into settled (it deleted a jump in the other arm, or a
    read before the chain) would otherwise cancel a real residue elsewhere in
    the file. Each literal binding ``before`` already had in a function (same
    name, same value) is matched to one settled binding of ``after``, which is
    then counted as before.
    """
    try:
        tree = python_view.parse(before)
    except (SyntaxError, ValueError):
        return frozenset()
    kept = frozenset(_decided_tests(tree).items())
    existing: dict[tuple[tuple[str, ...], str, bool], int] = {}
    for node, path, _owner in _scoped_statements(tree):
        binding = _literal_binding(node)
        if binding is not None:
            key = (path, binding[0], binding[1])
            existing[key] = existing.get(key, 0) + 1
    found = set()
    for line, column, path, name, value in sorted(_settled(after, kept) | _kept_by_name(after)):
        key = (path, name, value)
        if existing.get(key, 0):
            existing[key] -= 1
            continue
        found.add((line, column))
    return frozenset(found)


@lru_cache(maxsize=16)
def _kept_by_name(source: str) -> frozenset[tuple[int, int, tuple[str, ...], str, bool]]:
    """``(line, column, scope path, name, value)`` of each literal binding that
    stays only because something reads the local by its name, every plain read
    of it being folded (:meth:`_Analysis.finished`)."""
    analysis = _Analysis.of(source, frozenset())
    if analysis is None:
        return frozenset()
    found = set()
    for node, path, owner in analysis.statements:
        binding = _literal_binding(node)
        if binding is None or not isinstance(owner, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        # The refusal is the dearer question, so it is asked last.
        if analysis.finished(binding[0], owner) and analysis.refusal(binding[0], node, owner) is None:
            found.add((node.lineno, node.col_offset, path, *binding))
    return frozenset(found)


#: ``((scope path, test text), count)`` for each test a file held a literal in.
_Tests = frozenset[tuple[tuple[tuple[str, ...], str], int]]


def _kept_tests(before: str) -> _Tests | None:
    """:func:`_decided_tests` of ``before``, hashable; ``None`` if unparseable."""
    try:
        return frozenset(_decided_tests(python_view.parse(before)).items())
    except (SyntaxError, ValueError):
        return None


@lru_cache(maxsize=16)
def _settled(
    source: str, kept: _Tests = frozenset()
) -> frozenset[tuple[int, int, tuple[str, ...], str, bool]]:
    """``(line, column, scope path, name, value)`` of each settled binding.
    ``kept`` are the literal-holding tests the file had before the transform."""
    try:
        tree = python_view.parse(source)
    except (SyntaxError, ValueError):
        return frozenset()
    statements = _scoped_statements(tree)
    # A function whose tests hold a literal the transform wrote settles
    # nothing: the literal may make an arm, the chain or the reads after it
    # dead, wherever it is (an enclosing `if`, a sibling `if ...: return`
    # before the chain, a test between the chain and its reads). The test's
    # text tells the transform's literal from the customer's: a literal
    # replaced a read, so a written test is spelled differently from every
    # test the file had.
    # A nested `def`'s chain counts the tests of every scope around it too:
    # a decided test there may keep the `def` itself from running.
    written = _decided_tests(tree) - Counter(dict(kept))
    unsettled = {path for path, _text in written}
    # An `elif` is the only statement of its parent's `orelse` and starts in
    # the parent's column; an `else:` holding a nested `if` is deeper, and is
    # its own chain (measured, 3.12).
    elifs = {
        id(node.orelse[0])
        for node, _path, _owner in statements
        if isinstance(node, ast.If)
        and len(node.orelse) == 1
        and isinstance(node.orelse[0], ast.If)
        and node.orelse[0].col_offset == node.col_offset
    }
    parents = {
        id(child): parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)
    }
    pending: list[tuple[ast.stmt, str, bool, ast.AST, int, tuple[str, ...]]] = []
    for node, path, owner in statements:
        if not isinstance(owner, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if isinstance(node, ast.Match):
            arms = [case.body for case in node.cases]
        elif isinstance(node, ast.If) and id(node) not in elifs:
            arms = _chain_arms(node)
        else:
            continue
        if any(path[:depth] in unsettled for depth in range(len(path) + 1)):
            continue
        if _leaves_early(node, parents):
            continue
        for index, arm in enumerate(arms):
            for statement in arm:
                binding = _literal_binding(statement)
                if binding is None:
                    continue
                name, value = binding
                if _arms_settle(owner, node, arms, index, statement, name, value):
                    bindings = sum(len(_plain_bindings(each, name)) for each in arms)
                    pending.append((statement, name, value, owner, bindings, path))
    if not pending:
        return frozenset()
    # The scope and token checks need the symbol table and the tokens, so they
    # run only for a binding the shape already settles.
    analysis = _Analysis.of(source)
    if analysis is None:  # pragma: no cover - parsed above
        return frozenset()
    found: set[tuple[int, int, tuple[str, ...], str, bool]] = set()
    for statement, name, value, owner, bindings, path in pending:
        if _confined_to_its_function(name, owner, analysis._function_scopes) is not None:
            continue
        if analysis._spelled(
            name, owner, len(analysis.loads(name, owner)) + _unrelated_uses(owner, name) + bindings
        ):
            found.add((statement.lineno, statement.col_offset, path, name, value))
    return frozenset(found)


def _chain_arms(node: ast.If) -> list[list[ast.stmt]]:
    """The statement lists of an ``if``/``elif``/``else`` chain, in order."""
    arms = [node.body]
    tail = node.orelse
    while len(tail) == 1 and isinstance(tail[0], ast.If) and tail[0].col_offset == node.col_offset:
        arms.append(tail[0].body)
        tail = tail[0].orelse
    if tail:
        arms.append(tail)
    return arms


def _decided_by_a_literal(test: ast.expr) -> bool:
    """Whether ``test`` holds a ``True``/``False`` that may decide it:
    anywhere, call arguments included (``isinstance(True, bool)``, ``max(True,
    h)``, ``any([h, True])`` and ``not_(True)`` each decide the test from the
    literal alone), and a lookup's default too (``obj.get(k, True)`` on an
    object whose ``get`` returns its default, ``{}.get(k, True)`` or
    ``getattr(o, "missing", True)`` all return the literal).
    """
    return any(
        isinstance(node, ast.Constant) and isinstance(node.value, bool) for node in ast.walk(test)
    )


def _decided_tests(tree: ast.AST) -> Counter[tuple[tuple[str, ...], str]]:
    """``(scope path, test text)`` of each test in ``tree`` that holds a
    literal (:func:`_decided_by_a_literal`), counted.

    A test is what decides which code of its function runs: an ``if``/``elif``
    or ``while`` condition, an ``assert``, a ``for`` iterable (an empty one
    skips the body and runs the ``else:``), a ``match`` subject and its
    guards. A bare ``while True:`` is left out, since it makes no code inside
    it dead (:func:`_leaves_early` asks whether the code after it is). A
    literal anywhere else, an argument or a value, decides a value, which is
    the same data flow this module never follows (``s = None`` then ``if
    s:``), and a nested ``def``'s tests are its own function's.
    """
    found: Counter[tuple[tuple[str, ...], str]] = Counter()
    for node, path, _owner in _scoped_statements(tree):
        if isinstance(node, (ast.If, ast.Assert)):
            tests = [node.test]
        elif isinstance(node, ast.While):
            tests = [] if _bare_true(node.test) else [node.test]
        elif isinstance(node, (ast.For, ast.AsyncFor)):
            tests = [node.iter]
        elif isinstance(node, ast.Match):
            tests = [node.subject, *(case.guard for case in node.cases if case.guard is not None)]
        else:
            continue
        for test in tests:
            if _decided_by_a_literal(test):
                found[(path, ast.unparse(test))] += 1
    return found


def _bare_true(test: ast.expr) -> bool:
    return isinstance(test, ast.Constant) and test.value is True


def _leaves_early(node: ast.AST, parents: dict[int, ast.AST]) -> bool:
    """Whether a block on the way from the module down to ``node`` holds a
    statement that always leaves it (:func:`_always_leaves`) and is not that
    block's last: then the code after it never runs, ``node`` itself or the
    reads after it. The way crosses the ``def`` around ``node`` and any
    around that: a ``def`` after a ``return`` is never made."""
    current = node
    while (parent := parents.get(id(current))) is not None:
        for block in _blocks(parent):
            if any(statement is current for statement in block):  # identity: ast nodes
                if any(_always_leaves(statement) for statement in block[:-1]):
                    return True
        current = parent
    return False


def _always_leaves(statement: ast.AST) -> bool:
    """Whether control never reaches the statement after ``statement``.

    A ``return``, ``raise``, ``break`` or ``continue``; an ``if`` whose every
    branch leaves (an ``else:`` included); a ``try`` whose ``finally:`` leaves,
    or whose body and every handler leave; a ``with`` whose body leaves; a
    ``match`` whose last case is irrefutable (``case _:`` or a capture, with
    no guard) and whose every case leaves; and a loop with no ``break`` of its
    own whose ``else:`` leaves, or a ``while True:`` with no ``break`` (``while
    not <read>:`` folded the wrong way round). A ``with`` is judged by its body
    although a context manager can swallow an exception from it, which can
    only over-refuse.
    """
    if isinstance(statement, _JUMPS):
        return True
    if isinstance(statement, ast.If):
        return _block_leaves(statement.body) and _block_leaves(statement.orelse)
    if isinstance(statement, (ast.Try, ast.TryStar)):
        if _block_leaves(statement.finalbody):
            return True
        return _block_leaves(statement.body) and all(
            _block_leaves(handler.body) for handler in statement.handlers
        )
    if isinstance(statement, (ast.With, ast.AsyncWith)):
        return _block_leaves(statement.body)
    if isinstance(statement, ast.Match):
        last = statement.cases[-1] if statement.cases else None
        irrefutable = (
            last is not None
            and last.guard is None
            and isinstance(last.pattern, ast.MatchAs)
            and last.pattern.pattern is None
        )
        return irrefutable and all(_block_leaves(case.body) for case in statement.cases)
    if isinstance(statement, (ast.For, ast.AsyncFor, ast.While)):
        if _breaks(statement.body):
            return False
        if isinstance(statement, ast.While) and _bare_true(statement.test):
            return True
        return _block_leaves(statement.orelse)
    return False


def _block_leaves(block: list[ast.stmt]) -> bool:
    """Whether running ``block`` never reaches its end: some statement in it
    always leaves. An empty block (no ``else:``) falls through."""
    return any(_always_leaves(statement) for statement in block)


def _breaks(body: list[ast.stmt]) -> bool:
    """Whether ``body`` holds a ``break`` of its own loop: not one of a nested
    loop, function or class."""
    stack: list[ast.AST] = list(body)
    while stack:
        node = stack.pop()
        if isinstance(node, ast.Break):
            return True
        if isinstance(node, (ast.For, ast.AsyncFor, ast.While, *_OWN_CODE)):
            if isinstance(node, (ast.For, ast.AsyncFor, ast.While)):
                stack.extend(node.orelse)  # a loop's `else:` belongs to the outer loop
            continue
        stack.extend(ast.iter_child_nodes(node))
    return False


def _plain_bindings(arm: list[ast.stmt], name: str) -> list[ast.stmt]:
    """The statements directly in ``arm`` binding ``name`` alone."""
    found = []
    for statement in arm:
        if isinstance(statement, ast.Assign) and len(statement.targets) == 1:
            target = statement.targets[0]
        elif isinstance(statement, ast.AnnAssign) and statement.value is not None:
            target = statement.target
        else:
            continue
        if isinstance(target, ast.Name) and target.id == name:
            found.append(statement)
    return found


#: Statements that leave an arm without reaching the code after the chain.
_JUMPS = (ast.Return, ast.Raise, ast.Break, ast.Continue)

#: Where a jump belongs to other code: a nested function or class.
_OWN_CODE = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)


def _jumps(arm: list[ast.stmt]) -> bool:
    """Whether ``arm`` holds a ``return``, ``raise``, ``break`` or
    ``continue`` anywhere outside a nested function or class.

    An arm that may leave before the chain ends may never deliver its value
    to the reads after it, and then the literal alone reaches them: the fold
    is unfinished, not settled. Any jump at all disqualifies the arm, which
    refuses some arms that do fall through on another path.
    """
    stack: list[ast.AST] = list(arm)
    while stack:
        node = stack.pop()
        if isinstance(node, _JUMPS):
            return True
        if isinstance(node, _OWN_CODE):
            continue
        stack.extend(ast.iter_child_nodes(node))
    return False


def _arms_settle(
    owner: ast.AST,
    chain: ast.If | ast.Match,
    arms: list[list[ast.stmt]],
    index: int,
    statement: ast.stmt,
    name: str,
    value: bool,
) -> bool:
    """The shape half of :func:`settled_bindings`: the literal is its arm's
    last binding of ``name``, another arm that falls through ends binding it
    to something other than the same literal, and every read of it in the
    function comes after the chain."""
    if _plain_bindings(arms[index], name)[-1] is not statement:  # identity: ast nodes
        return False
    last = [
        bindings[-1]
        for position, arm in enumerate(arms)
        if position != index and not _jumps(arm)
        if (bindings := _plain_bindings(arm, name))
    ]
    if not any(
        not (isinstance(other.value, ast.Constant) and other.value.value is value)  # identity: bools
        for other in last
    ):
        return False
    return all(load.lineno > chain.end_lineno for load in _Analysis.loads(name, owner))


def unresolved_bindings(before: str, after: str) -> list[tuple[str, int, str]]:
    """``(name, line, why)`` for each name the transform newly bound to a
    literal that :func:`inline_literal_bindings` would leave standing.

    The residue gate refuses such a file whatever this says; this only
    explains the refusal in words, so a reader is told which name stopped
    the removal and why rather than "still bound to a name".
    """
    preexisting = _literal_binding_names(before)
    analysis = _Analysis.of(after)
    if preexisting is None or analysis is None:
        return []
    found = []
    settled = new_settled_bindings(before, after)
    for node, name, _value, owner in analysis.candidates(preexisting):
        if (node.lineno, node.col_offset) in settled:
            continue
        why = analysis.refusal(name, node, owner)
        if why is None and _whole_lines(analysis.data, analysis.lines, node) is None:
            why = "it shares its line with another statement"
        if why is not None:
            found.append((name, node.lineno, why))
    return found


def _new_literal_bindings(
    statements: list[tuple[ast.AST, tuple[str, ...], ast.AST]],
    preexisting: frozenset[tuple[tuple[str, ...], str]],
) -> list[tuple[ast.AST, str, bool, ast.AST]]:
    """``(node, name, value, owner)`` for each literal binding not in ``preexisting``."""
    return [
        (node, binding[0], binding[1], owner)
        for node, path, owner in statements
        if (binding := _literal_binding(node)) is not None
        and (path, binding[0]) not in preexisting
    ]


#: The calls that hand out a frame, and the attributes of one that hold no local.
_FRAME_CALLS = frozenset({"_getframe", "currentframe"})
_NOT_LOCALS = frozenset({"f_back", "f_builtins", "f_code", "f_globals", "f_lasti", "f_lineno", "f_trace"})


def _reads_locals(node: ast.AST, bound: frozenset[str], aliases: dict[str, str]) -> bool:
    """Whether ``node`` hands out, or looks names up in, the locals around it.

    ``locals()``, and ``vars()``/``dir()`` without an argument: with one they
    read that object. ``eval``/``exec`` too, unless given the namespace to use
    (``eval(s, scope)``). A method of the same name (``model.eval()``) is not
    one of them, apart from ``pandas.eval``; the bare name passed on
    (``pool.submit(eval, s)``) is. A name in ``bound`` is the code's own, not
    the builtin.
    """
    if isinstance(node, ast.Name):
        return (
            aliases.get(node.id, node.id) in ("locals", "vars", "dir", "eval", "exec")
            and node.id not in bound
            and isinstance(node.ctx, ast.Load)
        )
    if isinstance(node, ast.Attribute) and node.attr == "frame":
        return _is_own_record(node.value)
    if not isinstance(node, ast.Call):
        return False
    callee = node.func
    if isinstance(callee, ast.Name) and callee.id in _FRAME_CALLS:
        return True
    if isinstance(callee, ast.Attribute):
        if callee.attr in _FRAME_CALLS:
            return True
        receiver = callee.value.id if isinstance(callee.value, ast.Name) else None
        if receiver in ("pd", "pandas") and callee.attr == "eval":
            return not any(k.arg == "local_dict" for k in node.keywords)
        if receiver not in ("builtins", "__builtins__"):
            return False
        name = callee.attr
    elif isinstance(callee, ast.Name) and callee.id not in bound:
        name = aliases.get(callee.id, callee.id)
    else:
        return False
    splat = any(isinstance(a, ast.Starred) for a in node.args) or any(k.arg is None for k in node.keywords)
    given = len(node.args) + len(node.keywords)
    if name == "locals":
        return True
    if name in ("vars", "dir"):
        return splat or not given
    return name in ("eval", "exec") and (splat or given < 2)


def _is_own_record(node: ast.AST) -> bool:
    """``inspect.stack()[0]`` (or ``…[0]``): this function's own frame record."""
    if not isinstance(node, ast.Subscript) or not (isinstance(node.slice, ast.Constant) and node.slice.value == 0):
        return False
    called = node.value
    if not isinstance(called, ast.Call):
        return _is_own_record(called)
    callee = called.func
    return "stack" == (callee.attr if isinstance(callee, ast.Attribute) else getattr(callee, "id", None))


def _bound_names(node: ast.AST) -> set[str]:
    """The names ``node`` binds itself: assigned, imported, defined, or a parameter."""
    if isinstance(node, ast.Name):
        return set() if isinstance(node.ctx, ast.Load) else {node.id}
    if isinstance(node, ast.arg):
        return {node.arg}
    if isinstance(node, ast.alias):
        return {(node.asname or node.name).split(".")[0]}
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return {node.name}
    return set()


def _aliases_of_builtins(nodes: Iterable[ast.AST]) -> dict[str, str]:
    """``from builtins import locals as loc``: ``loc`` -> ``locals``."""
    return {
        alias.asname: alias.name
        for node in nodes
        if isinstance(node, ast.ImportFrom) and node.module == "builtins"
        for alias in node.names
        if alias.asname
    }


def _own_scope(statement: ast.AST) -> Iterator[ast.AST]:
    """``statement`` and what is under it outside any function or class body,
    a comprehension's variables, and outside ``from builtins import …``, which
    binds the builtin itself."""
    stack = [statement]
    while stack:
        node = stack.pop()
        yield node
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            continue
        if isinstance(node, ast.comprehension):
            stack.extend([node.iter, *node.ifs])
        elif not (isinstance(node, ast.ImportFrom) and node.module == "builtins"):
            stack.extend(ast.iter_child_nodes(node))


def _handed(owner: ast.AST) -> Iterator[ast.AST]:
    """The nodes of ``owner`` that run with its locals around them: not a nested
    function's or class's body, a lambda's, or the frame of ``currentframe().f_code``."""
    stack: list[tuple[ast.AST, frozenset[str]]] = [(node, frozenset()) for node in owner.body]
    while stack:
        node, shadowed = stack.pop()
        if isinstance(node, (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)):
            # A comprehension's variables are its own, not the builtin's.
            shadowed |= {
                found.id
                for each in node.generators
                for found in ast.walk(each.target)
                if isinstance(found, ast.Name)
            }
        if not (isinstance(node, ast.Name) and node.id in shadowed):
            yield node
        if (
            isinstance(node, ast.Attribute)
            and node.attr in _NOT_LOCALS
            and isinstance(node.value, ast.Call)
        ):
            stack.extend((argument, shadowed) for argument in node.value.args)
            continue
        for child in ast.iter_child_nodes(node):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and child in node.body:
                continue
            if isinstance(node, ast.Lambda) and child is node.body:  # identity: Python ast nodes
                continue
            if isinstance(node, ast.Call) and child is node.func and isinstance(child, ast.Name):  # identity: ditto
                continue  # judged with its arguments, by `_reads_locals`
            stack.append((child, shadowed))


@dataclass(frozen=True)
class _OwnerFacts:
    """What one function says about each of its locals."""

    hands_out: bool
    mentions: frozenset[str]
    pinned: dict[str, list[ast.Name]]
    loads: Counter[str]


class _Analysis:
    """One parse of a file: its ``ast``, its symbol table and its NAME tokens,
    read on first use where the text can answer for them (:meth:`_spelled`)."""

    def __init__(
        self,
        source: str,
        tree: ast.AST,
        table: symtable.SymbolTable,
        statements: list[tuple[ast.AST, tuple[str, ...], ast.AST]],
        tokens: list[tuple[str, int]] | None = None,
    ) -> None:
        """``tokens`` are given for a file whose text alone may not answer."""
        self.tree = tree
        self.table = table
        self.source = source
        self.data = source.encode("utf-8")
        self.lines = _line_offsets(self.data)
        self.plain = tokens is None
        self._given = tokens
        stray = _STRAY_RETURN.search(source)
        #: The first line whose number ``ast`` and ``lines`` may not agree on.
        self._misplaced = None if stray is None else source.count("\n", 0, stray.start()) + 1
        self.statements = statements
        self._facts: dict[int, _OwnerFacts] = {}
        self._unrelated: dict[int, Counter[str]] = {}

    @classmethod
    def of(
        cls, source: str, preexisting: frozenset[tuple[tuple[str, ...], str]] | None = None
    ) -> _Analysis | None:
        """``None`` if ``source`` cannot be analysed or, when ``preexisting`` is
        given, holds no binding to judge: the symbol table and the tokens cost
        more than the parse, and the last round of every inline finds nothing."""
        # Newer syntax elsewhere in the file is read through a same-length view,
        # so every offset holds in `source` (see `python_view`). Tokens still
        # come from `source`, so a name only the view hides is still counted.
        analysed, tree = python_view.analysed(source)
        if tree is None:
            return None
        statements = _scoped_statements(tree)
        if preexisting is not None and not _new_literal_bindings(statements, preexisting):
            return None
        try:
            table = symtable.symtable(analysed, "<inline>", "exec")
        except (SyntaxError, ValueError):
            return None
        # Where the tree does not come from this very text, or reads a name or a
        # line end differently from it, only the tokens can say what the text
        # spells. The same for `f_locals`, which is looked for in them.
        if (
            analysed == source
            and source.isascii()
            and "f_locals" not in source
            and not _STRAY_RETURN.search(source)
        ):
            return cls(source, tree, table, statements)
        tokens = _name_tokens(source)
        if tokens is None:
            return None
        return cls(source, tree, table, statements, tokens)

    def candidates(
        self, preexisting: frozenset[tuple[tuple[str, ...], str]]
    ) -> list[tuple[ast.AST, str, bool, ast.AST]]:
        """Each new literal binding, in source order (so a file with several
        is rewritten the same way every run), with its owner scope node."""
        found = _new_literal_bindings(self.statements, preexisting)
        found.sort(key=lambda item: (item[0].lineno, item[0].col_offset))
        return found

    def refusal(self, name: str, node: ast.AST, owner: ast.AST) -> str | None:
        """Why ``name`` cannot be inlined; ``None`` when both checks hold."""
        if not isinstance(owner, (ast.FunctionDef, ast.AsyncFunctionDef)):
            where = "a class body" if isinstance(owner, ast.ClassDef) else "module level"
            return f"it is bound at {where}, where other modules may read it"
        why = _confined_to_its_function(name, owner, self._function_scopes)
        if why is not None:
            return why
        unrelated = self._unrelated.get(id(owner))
        if unrelated is None:
            unrelated = self._unrelated[id(owner)] = _unrelated_names(owner)
        if not self._spelled(name, owner, self.facts(owner).loads[name] + unrelated[name] + 1):
            return (
                "the function spells the name somewhere other than a plain read "
                "(another binding, a `del`, a `global`/`nonlocal`, or a default)"
            )
        return None

    def _spelled(self, name: str, owner: ast.AST, times: int) -> bool:
        """Whether ``owner`` holds exactly ``times`` NAME tokens spelling ``name``,
        ``times`` of which the caller has already found in the tree.

        Tokenising the file costs more than parsing it, and the text alone mostly
        answers: it spells the name at least once per token, so a text with no
        more spellings than the tree has uses holds no other token. Only for a
        ``plain`` file (:meth:`of`), whose tree and text spell a name alike.
        A file that turns out not to tokenise answers no.
        """
        first, last = _span_lines(owner)
        if self._misplaced is not None and last >= self._misplaced:
            return False
        if self.plain:
            begin = self.lines[first - 1]
            end = self.lines[last] if last < len(self.lines) else len(self.data)
            if self.data.count(name.encode(), begin, end) == times:
                return True
        if self.tokens is None:
            return False
        rows = self._token_rows.get(name, [])
        return bisect.bisect_right(rows, last) - bisect.bisect_left(rows, first) == times

    @staticmethod
    def loads(name: str, owner: ast.AST) -> list[ast.Name]:
        """Every read of ``name`` in the function's BODY.

        The body only: decorators, defaults and annotations are evaluated in
        the enclosing scope, so a ``name`` there is a different variable. It
        still counts as a token, which is what refuses the function.
        """
        return [
            found
            for statement in owner.body
            for found in ast.walk(statement)
            if isinstance(found, ast.Name)
            and found.id == name
            and isinstance(found.ctx, ast.Load)
        ]

    def facts(self, owner: ast.AST) -> _OwnerFacts:
        """What every binding of ``owner`` is judged by, read once."""
        found = self._facts.get(id(owner))
        if found is None:
            found = self._facts[id(owner)] = _OwnerFacts(
                self._hands_out_locals(owner), self._mentions(owner), self._pinned(owner), self._loads(owner)
            )
        return found

    def pinned(self, name: str, owner: ast.AST) -> list[ast.Name]:
        """The reads of ``name`` whose spelling is part of the result: inside
        the expression of an f-string's ``{v=}``, which prints ``v=True``."""
        return self.facts(owner).pinned.get(name, [])

    def _pinned(self, owner: ast.AST) -> dict[str, list[ast.Name]]:
        found: dict[str, list[ast.Name]] = {}
        for statement in owner.body:
            for field in ast.walk(statement):
                if isinstance(field, ast.FormattedValue) and self._echoes(field):
                    for name in ast.walk(field.value):
                        if isinstance(name, ast.Name):
                            found.setdefault(name.id, []).append(name)
        return found

    def _loads(self, owner: ast.AST) -> Counter[str]:
        return Counter(
            found.id
            for statement in owner.body
            for found in ast.walk(statement)
            if isinstance(found, ast.Name) and isinstance(found.ctx, ast.Load)
        )

    def _echoes(self, field: ast.FormattedValue) -> bool:
        if self._misplaced is not None and field.value.end_lineno >= self._misplaced:
            return True  # its text cannot be found; `refusal` refuses the function
        after = self.data[_offset(self.lines, field.value.end_lineno, field.value.end_col_offset) :]
        return re.match(rb"(?:[\s)\\]|#[^\n]*\n)*=(?!=)", after) is not None

    @cached_property
    def _module_names(self) -> frozenset[str]:
        return frozenset(
            name for statement in self.tree.body for node in _own_scope(statement) for name in _bound_names(node)
        )

    @cached_property
    def tokens(self) -> list[tuple[str, int]] | None:
        """``None`` if a ``plain`` file does not tokenise; :meth:`of` refuses any other."""
        return _name_tokens(self.source) if self.plain else self._given

    @cached_property
    def _token_rows(self) -> dict[str, list[int]]:
        found: dict[str, list[int]] = {}
        for spelled, row in self.tokens or ():
            found.setdefault(spelled, []).append(row)
        for rows in found.values():
            rows.sort()
        return found

    @cached_property
    def _function_scopes(self) -> dict[tuple[str, int], list[symtable.SymbolTable]]:
        return _function_scopes(self.table)

    @cached_property
    def _builtin_aliases(self) -> dict[str, str]:
        return _aliases_of_builtins(node for statement in self.tree.body for node in _own_scope(statement))

    @cached_property
    def _frame_lines(self) -> list[int]:
        # A plain file does not spell it (`of`).
        return [] if self.plain else self._token_rows.get("f_locals", [])

    def read_by_name(self, name: str, owner: ast.AST) -> bool:
        """Whether the function hands out its locals by name, so the binding
        has to stay whatever happens to the reads that spell it."""
        facts = self.facts(owner)
        return facts.hands_out or name in facts.mentions

    def _hands_out_locals(self, owner: ast.AST) -> bool:
        first, last = _span_lines(owner)
        at = bisect.bisect_left(self._frame_lines, first)
        if at < len(self._frame_lines) and self._frame_lines[at] <= last:
            return True
        # A parameter or local of this function, or a module's own name.
        own = [node for statement in [owner.args, *owner.body] for node in _own_scope(statement)]
        aliases = self._builtin_aliases | _aliases_of_builtins(own)
        bound = self._module_names | {name for node in own for name in _bound_names(node)}
        return any(_reads_locals(node, bound, aliases) for node in _handed(owner))

    def _mentions(self, owner: ast.AST) -> frozenset[str]:
        """The names a query of this function looks up in its locals:
        ``frame.query("price > @limit")``, the text of which may have been put
        together on an earlier line."""
        texts = []
        queries = False
        for node in _handed(owner):
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and "@" in node.value:
                texts.append(node.value)
            elif isinstance(node, ast.Attribute) and node.attr in ("query", "eval"):
                queries = True
        if not queries:
            return frozenset()
        return frozenset(name for text in texts for name in re.findall(r"@(\w+)", text))

    def finished(self, name: str, owner: ast.AST) -> bool:
        """Whether the binding has to stay and no read of it is left to fold."""
        pinned = self.pinned(name, owner)
        if not pinned and not self.read_by_name(name, owner):
            return False
        return self.facts(owner).loads[name] == len(pinned)

    def edit(
        self,
        name: str,
        value: bool,
        node: ast.AST,
        owner: ast.AST,
        marker: str | None,
    ) -> str | None:
        """The edit itself, once :meth:`refusal` has passed."""
        data, lines = self.data, self.lines
        pinned = {(found.lineno, found.col_offset) for found in self.pinned(name, owner)}
        # The binding stays for what reads it by name; only the other reads fold.
        keep = bool(pinned) or self.read_by_name(name, owner)
        span = _whole_lines(data, lines, node)
        if span is None and not keep:
            return None
        start, end = (0, 0) if keep or span is None else span
        replacements = [
            (
                _offset(lines, found.lineno, found.col_offset),
                _offset(lines, found.end_lineno, found.end_col_offset),
            )
            for found in self.loads(name, owner)
            if (found.lineno, found.col_offset) not in pinned
        ]
        if any(start <= begin < end for begin, _ in replacements):
            # Unreachable as things stand, and kept because what makes it so
            # is a guard above rather than anything about this edit: a
            # reference sharing the binding's line would be deleted WITH the
            # line and its replacement spliced into text that no longer exists.
            # Removing both is what `test_a_binding_sharing_its_line_is_left_alone`
            # measures.
            return None  # pragma: no cover
        literal = "True" if value else "False"
        # A CALL rather than a bare literal when the caller is going to re-run
        # the engine. Substituting a call for a name can never change
        # precedence -- a call binds tightest -- and a call is legal in every
        # position a load of the name was.
        substitute = (
            f"{marker}({literal})" if marker is not None else literal
        ).encode("utf-8")
        edits = [(begin, finish, substitute) for begin, finish in replacements]
        if not keep:
            edits.append((start, end, _binding_filler(self.tree, node, data, start)))
        text = data
        for begin, finish, replacement in sorted(edits, reverse=True):
            text = text[:begin] + replacement + text[finish:]
        return text.decode("utf-8")


def _function_scopes(table: symtable.SymbolTable) -> dict[tuple[str, int], list[symtable.SymbolTable]]:
    found: dict[tuple[str, int], list[symtable.SymbolTable]] = {}
    for scope in _scopes(table):
        if scope.get_type() == "function":
            found.setdefault((scope.get_name(), scope.get_lineno()), []).append(scope)
    return found


def _confined_to_its_function(
    name: str, owner: ast.AST, scopes: dict[tuple[str, int], list[symtable.SymbolTable]]
) -> str | None:
    """Why ``name`` is not one plain local of ``owner`` that only ``owner``
    reads; ``None`` when it is.

    Python resolves a name per FUNCTION: a local of one function is invisible
    to every scope that is not nested inside it, so another function binding
    the same name, a module global of that name, or a ``global`` declaration
    elsewhere are all different variables, and none of them blocks this one.
    What CAN reach it is a scope nested inside the function -- a nested
    ``def``, a lambda, a generator expression, or a class body, which reads an
    enclosing function's local as a free variable (``nonlocal`` too) -- so any
    nested scope mentioning the name at all is refused. That refuses the
    closure case, which would be sound to inline, for an invariant that is one
    line to check. A list, set or dict comprehension has no symbol table of
    its own from Python 3.12 (they are inlined), so its reads are the
    function's own and are rewritten with them; a comprehension that binds
    the name is a token the count below does not model, so it refuses.
    """
    matches = scopes.get((owner.name, owner.lineno), [])
    if len(matches) != 1:  # pragma: no cover - a def opens its own line
        return "its function could not be told apart from another"
    scope = matches[0]
    try:
        symbol = scope.lookup(name)
    except KeyError:  # pragma: no cover - the binding is in this scope
        return "its function does not bind it"
    if not (
        symbol.is_local()
        and symbol.is_assigned()
        and not symbol.is_parameter()
        and not symbol.is_global()
        and not symbol.is_free()
        and not symbol.is_nonlocal()
        and not symbol.is_imported()
        # Bound to a `def`/`class` of the same name somewhere in the scope.
        and not symbol.is_namespace()
    ):
        return "it is a parameter, an import, a def, or declared global or nonlocal"
    for nested in _scopes(scope)[1:]:
        if name in nested.get_identifiers():
            return (
                "a nested function, lambda, generator expression or class "
                "inside the same function also uses the name"
            )
    return None


def _span_lines(owner: ast.AST) -> tuple[int, int]:
    """The physical lines ``owner`` occupies, its decorators included.

    Lines are exact here: a ``def`` always opens its own logical line, and
    nothing but a comment can follow its last statement on the last one.
    """
    first = min([owner.lineno] + [d.lineno for d in owner.decorator_list])
    return first, owner.end_lineno


def _scopes(table: symtable.SymbolTable) -> list[symtable.SymbolTable]:
    """``table`` and every scope nested inside it, depth-first."""
    found = [table]
    for child in table.get_children():
        found.extend(_scopes(child))
    return found


def _binding_filler(tree: ast.AST, node: ast.AST, data: bytes, start: int) -> bytes:
    """:func:`_filler`, for the ``ast`` side. Same hazard, same answer.

    Kept separate rather than shared because the two passes hold the file in
    different parsers, and asking tree-sitter about a node ``ast`` found would
    mean re-locating it by offset — more moving parts than the check is worth.
    """
    for owner in ast.walk(tree):
        for field in ("body", "orelse", "finalbody"):
            block = getattr(owner, field, None)
            if not isinstance(block, list):
                continue
            if not any(statement == node for statement in block):
                continue
            # A module may legitimately end up empty; a suite may not.
            if isinstance(owner, ast.Module) or len(block) > 1:
                return b""
            return _indent_of(data, start) + b"pass\n"
    return b""  # pragma: no cover - every statement is in some block


def _unrelated_names(tree: ast.AST) -> Counter[str]:
    """:func:`_unrelated_uses` of every name at once."""
    return Counter(
        node.attr if isinstance(node, ast.Attribute) else node.arg
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute) or (isinstance(node, ast.keyword) and node.arg is not None)
    )


def _unrelated_uses(tree: ast.AST, name: str) -> int:
    """Occurrences of ``name`` that spell something other than the variable.

    An attribute (``o.use_legacy``) and a keyword-argument name
    (``render(use_legacy=use_legacy)``) are NAME tokens that never refer to a
    local. Both are ordinary Python — the keyword one especially, where the
    argument is conventionally named after the variable passed to it — so they
    are modelled rather than refused, and left exactly as they are.
    """
    return sum(
        1
        for node in ast.walk(tree)
        if (isinstance(node, ast.Attribute) and node.attr == name)
        or (isinstance(node, ast.keyword) and node.arg == name)
    )


#: A carriage return that is not half of ``\r\n``: ``ast`` ends a line there, and
#: neither the tokeniser nor :func:`_line_offsets` does.
_STRAY_RETURN = re.compile(r"\r(?!\n)")


def _name_tokens(source: str) -> list[tuple[str, int]] | None:
    """``(spelling, line)`` of every NAME token; ``None`` if untokenisable."""
    found: list[tuple[str, int]] = []
    try:
        for token in tokenize.generate_tokens(io.StringIO(source).readline):
            if token.type == tokenize.NAME:
                found.append((token.string, token.start[0]))
    except (tokenize.TokenError, SyntaxError):  # pragma: no cover - see above
        return None
    return found


def _whole_lines(data: bytes, lines: list[int], node: ast.AST) -> tuple[int, int] | None:
    """``node``'s span widened to whole lines, or ``None`` if it shares one.

    Deleting whole lines is what keeps this edit simple, and it is also what
    makes a `;`-joined neighbour collateral damage — so a statement that does
    not have its lines to itself is left to the residue gate. A trailing
    comment goes with it: it annotates the binding being removed.
    """
    start = _offset(lines, node.lineno, node.col_offset)
    end = _offset(lines, node.end_lineno, node.end_col_offset)
    line_start = _line_start(data, start)
    line_end = _line_end(data, end)
    if data[line_start:start].strip():
        return None
    trailing = data[end:line_end].strip()
    if trailing and not trailing.startswith(b"#"):
        return None
    return line_start, line_end


def _line_offsets(data: bytes) -> list[int]:
    """Byte offset of the start of every line, for resolving ``ast`` positions.

    Built by scanning for ``\n`` alone rather than with ``splitlines``, which
    also breaks on form feed and vertical tab — characters CPython's tokeniser
    does NOT count as line breaks, so using it would put every position after
    one on the wrong line.
    """
    offsets = [0]
    position = data.find(b"\n")
    while position != -1:
        offsets.append(position + 1)
        position = data.find(b"\n", position + 1)
    return offsets


def _offset(lines: list[int], lineno: int, column: int) -> int:
    """An ``ast`` position as a byte offset.

    ``col_offset`` is documented as a UTF-8 byte offset within its line, not a
    character index, so this needs no decoding to be exact on non-ASCII source.
    """
    return lines[lineno - 1] + column
