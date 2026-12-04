"""Decide a JavaScript test about the removed branch by what it DOES.

:mod:`flag_cleanup.ts_tests` chooses a test to delete by its title. A title is
prose, and prose finds a test only when it is spelled the way the pattern
expects: "is hidden while the permanence gate is off" says what the test is
about, but not in words a pattern can be sure of. This module decides the
same question from the code, and refuses the flag where the code cannot
settle it.

**Which branch a part runs.** A test's body is split into parts at
``unmount()``/``x.unmount()``/``cleanup()``, after the statements before its
first render (shared setup). A part renders once and gives the flag the
removed value: an override pinning it there (``{ 'k': false }``, or a helper
call :func:`~flag_cleanup.ts_param_pins.pinned_calls` proves pins it), or no
value at all while the registry's default IS that value (see
:func:`~flag_cleanup.ts_tests.registry_defaults`). The value is read off the
test and the same-file helpers it calls, and nothing else: a file that sets
the flag anywhere this cannot attribute to a test, mocks a module with a
boolean or keeps module state is not decided at all, and neither is a part
that sets another flag, names the key anywhere but an override, or gets an
override from a parameter's default.

**Proof: an exact pair.** A removed-branch part is PROVEN to fail once the
removal lands when a kept-branch part in the same group (its innermost
``describe``, so the same hooks run) does exactly the same thing up to one
assertion: statement for statement, from the start of the test (its shared
setup included), the two read the same once each statement is normalised —
whitespace dropped, and the flag's own override taken out (with the argument
it leaves empty, where the helper's parameter defaults to ``{}``). Every
local binding, render argument, wrapper prop, interaction and wait in
between must match. The first statement where they differ must be the same
Testing Library query asserted the opposite way (present where the other
says absent), both synchronous or both waited for. After the removal the two
run the same code and reach the same point, so one assertion must fail, and
it is not the one whose branch survived. ``toBeVisible`` is not presence.

**Evidence: an opposed query.** Short of a pair, a removed-branch part that
asserts a query the opposite way from every kept-branch part of its group
that asserts it is EVIDENCE that it tests the removed branch: the different
props, interactions or timing around it may explain the difference instead.

Then:

* **proof, title about the flag being off** ("… when the gate is off", any
  words): the test is deleted. The title corroborates the pair; it is never
  the reason on its own here.
* **proof, test runs both branches in sequence, split clean**: only its
  removed-branch parts are cut (see :func:`_clean_split` for "clean").
* **evidence with an off-state title, or proof without one, or a test that
  runs both branches and cannot be split cleanly**: the flag is refused,
  naming the test. Guessing would leave a failing test or delete a passing
  one.
* **evidence without an off-state title, or neither**: nothing here judges
  it; :mod:`flag_cleanup.ts_tests` decides it exactly as before.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from tree_sitter import Node

from flag_cleanup import ts_tests
from flag_cleanup.ts_param_pins import pinned_calls
from flag_cleanup.ts_syntax import _parse, _walk
from flag_cleanup.ts_tests import (
    _AMBIGUOUS,
    _CALLBACKS,
    _FLAG_WORDS,
    _GLOBALS,
    _HEDGES,
    _QUERY,
    FlagDefault,
    PinnedTest,
    _assertions,
    _contains,
    _factories_clean,
    _File,
    _helper_closure,
    _is_group,
    _is_hook,
    _keyed_by,
    _literal_text,
    _plain,
    _removed_state_pattern,
    _resolve,
    _sets_key,
    _text,
    _titled_tests,
    _words,
)


@dataclass(frozen=True)
class TrimmedTest:
    """A test that runs both branches: the statements that ran the removed one
    are cut, by their index in the test's body.

    ``statements`` is how many statements the body held, and ``texts`` the
    text of each cut statement, whitespace and the flag's own override left
    out. Both are checked against the engine's output before anything is cut,
    so a body the run changed in any other way is refused rather than trimmed
    by position.
    """

    callee: str
    title: str
    ordinal: int
    cut: tuple[int, ...]
    statements: int
    texts: tuple[str, ...]
    flag_key: str = ""


@dataclass(frozen=True)
class UndecidedTest:
    """A test that asserts the removed branch and cannot be deleted or trimmed."""

    callee: str
    title: str
    ordinal: int
    reason: str


Decision = PinnedTest | TrimmedTest | UndecidedTest

#: Why a test was left undecided, worded for the pull request's reader.
UNCORROBORATED = (
    "it runs the branch this removal deletes and asserts what only that branch "
    "does, but its title does not say it tests that branch"
)
UNPAIRED = (
    "its title and an assertion say it tests the branch this removal deletes, "
    "but no test of the kept branch beside it does exactly the same thing up to "
    "that assertion, so its failing cannot be proven"
)
UNSPLITTABLE = (
    "it runs both branches, asserts what only the deleted one does, and the "
    "part that runs the deleted branch cannot be cut out on its own"
)

#: The suffix a trimmed test's title carries in the deleted-tests report.
TRIMMED = " (only the part that ran the removed branch was cut)"

_REMOVED, _KEPT, _UNKNOWN = "removed", "kept", "unknown"

#: Matchers and members a spy is read through: state a cut render would change.
_CALL_COUNTS = re.compile(
    r"^(?:toHaveBeenCalled\w*|toBeCalled\w*|toHaveBeenNthCalledWith|toHaveBeenLastCalledWith|nthCalledWith"
    r"|lastCalledWith|toHaveReturned\w*|toReturn\w*|toHaveNth\w*|toHaveLast\w*|toHaveBeenCalledBefore"
    r"|toHaveBeenCalledAfter|toHaveBeenCalledOnce\w*|mock|calls|results|instances)$"
)

#: Names that hold state across renders without being declared in the file.
_SHARED_STATE = frozenset(
    {"window", "document", "globalThis", "process", "localStorage", "sessionStorage", "server", "store",
     "queryClient", "navigator", "location", "history"}
)
#: Members that move time or state every render shares.
_SHARED_MEMBERS = frozenset(
    {"useFakeTimers", "advanceTimersByTime", "advanceTimersToNextTimer", "runAllTimers", "runOnlyPendingTimers",
     "setSystemTime", "cookie", "use", "resetHandlers"}
)

#: Callees an observing statement may call: waiting and asserting.
_OBSERVERS = frozenset({"expect", "waitFor", "unmount", "cleanup"})


@dataclass
class _Part:
    statements: list[Node]
    value: str


def decide(
    source: str,
    language: str,
    flag_key: str,
    untreated: str,
    default: FlagDefault = FlagDefault(),
) -> list[Decision]:
    """Every test in ``source`` to delete, trim or refuse over, in source order.

    The title-chosen tests of :func:`~flag_cleanup.ts_tests.find_pinned_tests`
    come first and win: a test they delete, or one inside a group they
    delete, is not judged again here.
    """
    chosen = ts_tests.find_pinned_tests(source, language, flag_key, untreated, default)
    data = source.encode("utf-8")
    root = _parse(source, language)
    titled = _titled_tests(root, data)
    identities = {node.id: ts_tests._identity(node, titled) for node, _c, _t in titled}
    wanted = set(chosen)
    taken = [node for node, _c, _t in titled if identities[node.id] in wanted]
    decisions: list[Decision] = list(chosen)
    for node, decision in _contrast(root, data, language, flag_key, untreated, default, titled):
        if any(_contains(other, node) for other in taken):
            continue
        identity = identities[node.id]
        if decision is None:
            decisions.append(identity)
        elif isinstance(decision, str):
            decisions.append(UndecidedTest(identity.callee, identity.title, identity.ordinal, decision))
        else:
            cut, count, texts = decision
            decisions.append(
                TrimmedTest(identity.callee, identity.title, identity.ordinal, cut, count, texts, flag_key)
            )
    return decisions


def apply(source: str, language: str, decisions: list[Decision]) -> tuple[str, list[str], list[str]]:
    """``source`` with ``decisions`` applied: ``(text, reported titles, refusal reasons)``.

    A deleted test is reported by its title, a trimmed one by its title and
    :data:`TRIMMED`. A trim whose body no longer matches what was decided on,
    and every undecided test, is a refusal reason instead.
    """
    whole = [d for d in decisions if isinstance(d, PinnedTest)]
    source, titles = ts_tests.delete_tests(source, language, whole)
    reasons = [f"{d.title!r}: {d.reason}" for d in decisions if isinstance(d, UndecidedTest)]
    trims = [d for d in decisions if isinstance(d, TrimmedTest)]
    if not trims:
        return source, titles, reasons
    data = source.encode("utf-8")
    titled = _titled_tests(_parse(source, language), data)
    spans: list[tuple[int, int]] = []
    for trim in trims:
        node = next(
            (n for n, _c, _t in titled if ts_tests._identity(n, titled) == PinnedTest(trim.callee, trim.title, trim.ordinal)),
            None,
        )
        statements = _body_statements(node) if node is not None else None
        found = None if statements is None else _trim_spans(statements, trim, data)
        if found is None:
            reasons.append(f"{trim.title!r}: {UNSPLITTABLE}")
            continue
        spans.extend(found)
        titles.append(trim.title + TRIMMED)
    for start, end in sorted(spans, reverse=True):
        data = data[:start] + data[end:]
    return data.decode("utf-8"), titles, reasons


def _trim_spans(statements: list[Node], trim: TrimmedTest, data: bytes) -> list[tuple[int, int]] | None:
    if len(statements) != trim.statements:
        return None
    if tuple(_loose(_text(statements[i], data), trim.flag_key) for i in trim.cut) != trim.texts:
        return None
    runs: list[list[int]] = []
    for index in trim.cut:
        if runs and runs[-1][-1] == index - 1:
            runs[-1].append(index)
        else:
            runs.append([index])
    spans = []
    for run in runs:
        first, last = statements[run[0]], statements[run[-1]]
        start = data.rfind(b"\n", 0, first.start_byte) + 1
        newline = data.find(b"\n", last.end_byte)
        end = len(data) if newline == -1 else newline + 1
        if data[start : first.start_byte].strip() or data[last.end_byte : end].strip():
            return None
        # A blank line the cut leaves first in the body, or doubled, goes too.
        following_end = data.find(b"\n", end)
        following = data[end : len(data) if following_end == -1 else following_end + 1]
        before = data[data.rfind(b"\n", 0, max(start - 1, 0)) + 1 : start]
        if following.strip() == b"" and following and (not before.strip() or before.rstrip().endswith(b"{")):
            end += len(following)
        elif before and not before.strip() and following.lstrip().startswith(b"}"):
            # A blank line the cut leaves last in the body.
            start -= len(before)
        spans.append((start, end))
    return spans


def _loose(text: str, flag_key: str) -> str:
    """``text`` without whitespace, the flag's own override, or an object the
    override's removal emptied: what the engine's stripping cannot change."""
    if flag_key:
        text = re.sub(rf"""['"`]{re.escape(flag_key)}['"`]\s*:\s*(?:true|false)\s*,?""", "", text)
    text = re.sub(r"\s+", "", text)
    previous = None
    while previous != text:
        previous = text
        text = text.replace(",{})", ")").replace("({})", "()").replace(",)", ")")
    return text


# --- What a test runs ----------------------------------------------------------


def _contrast(root, data, language, flag_key, untreated, default, titled):
    """``(test node, decision)`` for each test this module decides: ``None``
    deletes it, a string refuses with that reason, a tuple trims it."""
    file = _File(root, data)
    if file.module_state or not _factories_clean(root, file):
        return []
    source = data.decode("utf-8")
    calls = pinned_calls(source, language, flag_key)
    treated = "true" if untreated == "false" else "false"
    leaves = [
        (node, title)
        for node, callee, title in titled
        if "describe" not in callee.split(".")[0]
        and not any(o.id != node.id and _contains(node, o) for o, _c, _t in titled)
    ]
    hooks = [n for n in _walk(root) if n.type == "call_expression" and _is_hook(n, data)]
    if not _attributed(root, data, flag_key, file, [n for n, _t in leaves], hooks):
        return []
    setters = [h for h in hooks if any(_sets_key(i, data, flag_key) for i in _walk(h))]
    renders = _testing_library_renders(root, data)
    context = _Context(file, data, flag_key, calls, default, untreated, treated, renders)

    parts_of: dict[int, list[_Part]] = {}
    preamble_of: dict[int, list[Node]] = {}
    for node, _title in leaves:
        statements = _body_statements(node)
        if statements is None or any(_hooked(h, node, data) for h in setters):
            continue
        preamble, parts = _split(statements, context)
        if any(_gives_value(s, context) for s in preamble):
            continue
        preamble_of[node.id] = preamble
        parts_of[node.id] = [_Part(part, _value(part, context)) for part in parts]

    found = []
    for node, title in leaves:
        parts = parts_of.get(node.id)
        if not parts or not any(p.value == _REMOVED for p in parts):
            continue
        group = _group(node, root, data)
        peers = [(n, preamble_of[n.id], parts_of[n.id]) for n, _t in leaves
                 if n.id in parts_of and _group(n, root, data).id == group.id]
        kept = _kept_senses(peers, data)
        removed = [p for p in parts if p.value == _REMOVED]
        proven = [p for p in removed if _paired(preamble_of[node.id], p, peers, context)]
        evident = proven or [p for p in removed if _opposes(p, kept, data)]
        if not evident:
            continue
        values = {p.value for p in parts}
        off_title = bool(_removed_state_pattern(flag_key, untreated).search(title)) and not _HEDGES.search(title)
        if values == {_REMOVED}:
            if proven:
                found.append((node, None if off_title else UNCORROBORATED))
            elif off_title:
                found.append((node, UNPAIRED))
            continue
        if _UNKNOWN in values or len(proven) != len(evident):
            # Both branches in one test, one of them asserting what only the
            # deleted branch does: cut only what is proven, refuse otherwise.
            found.append((node, UNSPLITTABLE))
            continue
        trim = _clean_split(preamble_of[node.id], parts, context)
        found.append((node, trim if trim is not None else UNSPLITTABLE))
    return found


@dataclass
class _Context:
    file: _File
    data: bytes
    flag_key: str
    calls: dict
    default: FlagDefault
    untreated: str
    treated: str
    #: The local names Testing Library's own ``render`` is imported as.
    renders: frozenset[str]


def _testing_library_renders(root: Node, data: bytes) -> frozenset[str]:
    """The local names of ``render`` imported from a Testing Library package."""
    names: set[str] = set()
    for node in _walk(root):
        if node.type != "import_statement":
            continue
        source = node.child_by_field_name("source")
        if source is None or "testing-library" not in (_literal_text(source, data) or ""):
            continue
        for spec in _walk(node):
            if spec.type != "import_specifier":
                continue
            name = spec.child_by_field_name("name")
            alias = spec.child_by_field_name("alias")
            if name is not None and _text(name, data) == "render":
                names.add(_text(alias if alias is not None else name, data))
    return frozenset(names)


def _attributed(root, data, flag_key, file, leaves, hooks) -> bool:
    """Whether every place in the file that gives the flag a value is inside a
    test, a hook, or a same-file helper one of them calls."""
    closure = _helper_closure([*leaves, *hooks], file, set())
    if closure is None:
        return False
    covered = [*leaves, *hooks, *closure]
    for node in _walk(root):
        if _sets_key(node, data, flag_key) and not any(_contains(scope, node) for scope in covered):
            return False
    return True


def _hooked(hook: Node, test: Node, data: bytes) -> bool:
    """Whether ``hook`` runs around ``test``: it sits in a group enclosing it, or at the top."""
    owner = hook.parent
    while owner is not None and not _is_group(owner, data):
        owner = owner.parent
    return owner is None or _contains(owner, test)


def _body_statements(test: Node | None) -> list[Node] | None:
    if test is None:
        return None
    arguments = test.child_by_field_name("arguments")
    named = _plain(arguments) if arguments is not None else []
    callback = named[-1] if len(named) >= 2 and named[-1].type in _CALLBACKS else None
    body = callback.child_by_field_name("body") if callback is not None else None
    if body is None or body.type != "statement_block":
        return None
    return _plain(body)


def _separator(statement: Node, data: bytes) -> bool:
    """``unmount();``, ``view.unmount();`` or ``cleanup();``."""
    if statement.type != "expression_statement" or not _plain(statement):
        return False
    call = _plain(statement)[0]
    if call.type == "await_expression" and _plain(call):
        call = _plain(call)[0]
    if call.type != "call_expression":
        return False
    arguments = call.child_by_field_name("arguments")
    if arguments is None or _plain(arguments):
        return False
    callee = call.child_by_field_name("function")
    if callee is None:
        return False
    if callee.type == "identifier":
        return _text(callee, data) in ("unmount", "cleanup")
    if callee.type == "member_expression":
        prop = callee.child_by_field_name("property")
        return prop is not None and _text(prop, data) == "unmount"
    return False


def _render_calls(scope: Node, context: _Context) -> list[Node]:
    """The calls in ``scope`` that render: Testing Library's ``render``, or a
    same-file helper whose own body calls it."""
    found = []
    for node in _walk(scope):
        if node.type != "call_expression":
            continue
        callee = node.child_by_field_name("function")
        if callee is None or callee.type != "identifier":
            continue
        name = _text(callee, context.data)
        if name in context.renders:
            found.append(node)
            continue
        helper = _resolve(name, node, context.data)
        if helper is None or helper is _AMBIGUOUS:
            continue
        closure = _helper_closure([helper], context.file, set()) or []
        if any(
            inner.type == "call_expression"
            and (c := inner.child_by_field_name("function")) is not None
            and c.type == "identifier"
            and _text(c, context.data) in context.renders
            for fn in [helper, *closure]
            for inner in _walk(fn)
        ):
            found.append(node)
    # A render inside another's arguments is part of it.
    return [n for n in found if not any(o.id != n.id and _contains(o, n) for o in found)]


def _split(statements: list[Node], context: _Context) -> tuple[list[Node], list[list[Node]]]:
    """The statements before the first render (shared setup), and the rest
    in parts, each ending at (and holding) an unmount."""
    first = next((n for n, s in enumerate(statements) if _render_calls(s, context)), len(statements))
    preamble, rest = statements[:first], statements[first:]
    parts: list[list[Node]] = [[]]
    for statement in rest:
        parts[-1].append(statement)
        if _separator(statement, context.data):
            parts.append([])
    return preamble, [part for part in parts if part]


def _gives_value(scope: Node, context: _Context) -> bool:
    """Whether ``scope`` could give this flag, or another, a value."""
    keys = (context.flag_key, *context.default.siblings)
    return any(_sets_key(n, context.data, key) for n in _walk(scope) for key in keys) or any(
        n.type == "string" and _literal_text(n, context.data) in keys for n in _walk(scope)
    )


def _value(part: list[Node], context: _Context) -> str:
    """Which branch ``part`` runs: from its own overrides and the helpers it
    calls, or the registry's default when it gives the flag no value."""
    data, flag_key, calls = context.data, context.flag_key, context.calls
    rendered = [r for s in part for r in _render_calls(s, context)]
    if len(rendered) != 1:
        return _UNKNOWN
    helpers = _helper_closure(part, context.file, set())
    if helpers is None:
        return _UNKNOWN
    values: set[str] = set()
    pinned = [
        node for scope in part for node in _walk(scope)
        if node.type == "call_expression" and (node.start_byte, node.end_byte) in calls
    ]
    for node in pinned:
        values.add(calls[(node.start_byte, node.end_byte)])
    parameter_pin = False
    for scope, in_helper in [*((s, False) for s in part), *((h, True) for h in helpers)]:
        for node in _walk(scope):
            if _opaque(node, context):
                return _UNKNOWN
            if any(_sets_key(node, data, key) for key in context.default.siblings if key != flag_key):
                return _UNKNOWN
            if node.type == "string" and _literal_text(node, data) == flag_key and not _key_position(node):
                # The key handed to something: `setFlag('k', true)`, `['k']`.
                return _UNKNOWN
            if not _sets_key(node, data, flag_key):
                continue
            if _in_parameter_default(node, scope):
                # Overridden by any caller passing the argument.
                return _UNKNOWN
            value = node.child_by_field_name("value") if node.type == "pair" else None
            if value is not None and value.type in ("true", "false"):
                values.add(value.type)
            elif in_helper and value is not None and value.type == "identifier":
                parameter_pin = True
            elif not any(_contains(call, node) for call in pinned):
                return _UNKNOWN
    if parameter_pin and not pinned:
        return _UNKNOWN
    if not values:
        if context.default.literal == context.untreated:
            return _REMOVED
        if context.default.literal == context.treated:
            return _KEPT
        return _UNKNOWN
    if values == {context.untreated}:
        return _REMOVED
    if values == {context.treated}:
        return _KEPT
    return _UNKNOWN


def _key_position(node: Node) -> bool:
    """Whether a string is a pair's key or a type member's name."""
    parent = node.parent
    if parent is None or parent.type not in ("pair", "property_signature"):
        return False
    key = parent.child_by_field_name("key" if parent.type == "pair" else "name")
    return key is not None and key.id == node.id


def _in_parameter_default(node: Node, stop: Node) -> bool:
    ancestor = node.parent
    while ancestor is not None and ancestor.id != stop.id:
        if ancestor.type in ("required_parameter", "optional_parameter", "assignment_pattern",
                             "object_assignment_pattern", "formal_parameters"):
            return True
        ancestor = ancestor.parent
    return False


def _opaque(node: Node, context: _Context) -> bool:
    """A place that could give the flag a value this module cannot read: an
    object holding the flag beside a spread, or a flag-named prop handed
    anything but an object literal or a name this file binds."""
    data = context.data
    if node.type == "object":
        members = _plain(node)
        return any(m.type == "spread_element" for m in members) and any(
            m.type == "pair" and _keyed_by(m, data, context.flag_key) for m in members
        )
    if node.type == "jsx_attribute" and node.named_children:
        if not _FLAG_WORDS & set(_words(_text(node.named_children[0], data))):
            return False
        for holder in node.named_children[1:]:
            inner = _plain(holder)[0] if holder.type == "jsx_expression" and _plain(holder) else holder
            if inner.type == "object":
                if any(m.type == "spread_element" for m in _plain(inner)):
                    return True
            elif inner.type != "identifier" or _text(inner, data) in context.file.imported:
                return True
    return False


# --- What the kept branch shows -----------------------------------------------


def _group(node: Node, root: Node, data: bytes) -> Node:
    ancestor = node.parent
    while ancestor is not None:
        if _is_group(ancestor, data):
            return ancestor
        ancestor = ancestor.parent
    return root


def _kept_senses(peers, data) -> dict:
    """``{query: sense}`` for every query the group's kept-branch parts
    assert one way only."""
    senses: dict = {}
    for _node, _preamble, parts in peers:
        for part in parts:
            if part.value != _KEPT:
                continue
            for statement in part.statements:
                for _n, sense, key in _branch_assertions(statement, data):
                    senses.setdefault(key, set()).add(sense)
    return {key: next(iter(s)) for key, s in senses.items() if len(s) == 1}


def _opposes(part: _Part, kept: dict, data: bytes) -> bool:
    return any(
        kept.get(key) not in (None, sense)
        for statement in part.statements
        for _n, sense, key in _branch_assertions(statement, data)
    )


def _paired(preamble: list[Node], part: _Part, peers, context: _Context) -> bool:
    """Whether a kept-branch part of the group is ``part`` exactly, from the
    start of its test, up to one opposed assertion. A part after another in
    the same test is compared from its own start, the earlier one having been
    unmounted (see :func:`_clean_split` for what may carry over)."""
    mine = [_normalised(s, context) for s in [*preamble, *part.statements]]
    statements = [*preamble, *part.statements]
    for _node, other_preamble, parts in peers:
        for other in parts:
            if other.value != _KEPT:
                continue
            theirs = [*other_preamble, *other.statements]
            for n, (a, b) in enumerate(zip(statements, theirs)):
                if mine[n] == _normalised(b, context):
                    continue
                first = _assertion_form(a, context.data)
                second = _assertion_form(b, context.data)
                if (
                    first is not None and second is not None
                    and first[:2] == second[:2] and first[2] != second[2]
                ):
                    return True
                break
    return False


def _normalised(statement: Node, context: _Context) -> str:
    """``statement``'s text without whitespace, the flag's own override, or
    an argument that override's removal leaves ``{}`` where the same-file
    callee's parameter defaults to ``{}`` (an explicit ``{}`` there too)."""
    data = context.data
    cuts: list[tuple[int, int]] = []
    for node in _walk(statement):
        if node.type == "pair" and _keyed_by(node, data, context.flag_key):
            value = node.child_by_field_name("value")
            if value is None or value.type not in ("true", "false"):
                continue
            cuts.append(_with_comma(node))
        if node.type == "call_expression":
            arguments = node.child_by_field_name("arguments")
            args = _plain(arguments) if arguments is not None else []
            if not args or args[-1].type != "object":
                continue
            last = args[-1]
            members = [m for m in _plain(last)
                       if not (m.type == "pair" and _keyed_by(m, data, context.flag_key))]
            if members or not _defaults_to_empty(node, len(args) - 1, context):
                continue
            cuts.append(_with_comma(last))
    raw = data[statement.start_byte : statement.end_byte]
    base = statement.start_byte
    for start, end in sorted(_outermost(cuts), reverse=True):
        raw = raw[: start - base] + raw[end - base :]
    return re.sub(rb"\s+", b"", raw).decode("utf-8")


def _with_comma(node: Node) -> tuple[int, int]:
    """``node``'s span, with the comma that separates it from a neighbour."""
    following = node.next_sibling
    if following is not None and following.type == ",":
        return node.start_byte, following.end_byte
    previous = node.prev_sibling
    if previous is not None and previous.type == ",":
        return previous.start_byte, node.end_byte
    return node.start_byte, node.end_byte


def _outermost(spans: list[tuple[int, int]]) -> list[tuple[int, int]]:
    return [s for s in spans if not any(o != s and o[0] <= s[0] and s[1] <= o[1] for o in spans)]


def _defaults_to_empty(call: Node, position: int, context: _Context) -> bool:
    callee = call.child_by_field_name("function")
    if callee is None or callee.type != "identifier":
        return False
    helper = _resolve(_text(callee, context.data), call, context.data)
    if helper is None or helper is _AMBIGUOUS:
        return False
    parameters = helper.child_by_field_name("parameters")
    params = _plain(parameters) if parameters is not None else []
    if position >= len(params):
        return False
    value = params[position].child_by_field_name("value")
    return value is not None and value.type == "object" and not _plain(value)


#: Matchers that say an element is in the document (``not`` turns them around).
_PRESENT_MATCHERS = frozenset({"toBeInTheDocument", "toBeTruthy", "toBeDefined"})
_ABSENT_MATCHERS = frozenset({"toBeNull", "toBeFalsy", "toBeUndefined"})


def _assertion_form(statement: Node, data: bytes) -> tuple[bool, tuple, str] | None:
    """``(waited, query, sense)`` of a statement that only asserts one
    Testing Library query on ``screen``: ``screen.getBy…(…)``, ``await
    screen.findBy…(…)``, ``expect(<that>)[.not].<matcher>()``, or either
    inside ``await waitFor(() => …)``. ``None`` for anything else."""
    if statement.type != "expression_statement" or not _plain(statement):
        return None
    node = _plain(statement)[0]
    waited = False
    if node.type == "await_expression" and _plain(node):
        node = _plain(node)[0]
        callee = node.child_by_field_name("function") if node.type == "call_expression" else None
        if callee is not None and callee.type == "identifier" and _text(callee, data) == "waitFor":
            args = _plain(node.child_by_field_name("arguments"))
            body = args[0].child_by_field_name("body") if args and args[0].type == "arrow_function" else None
            if body is None or body.type == "statement_block":
                return None
            node, waited = body, True
        else:
            waited = True
    return _expectation(node, data, waited)


def _expectation(node: Node, data: bytes, waited: bool):
    query = _screen_query(node, data)
    if query is not None:
        verb, key = query
        if verb == "find" and not waited:
            return None
        return (waited or verb == "find", key, "present") if verb in ("get", "find") else None
    negated, matcher, subject = False, None, node
    while subject.type == "call_expression":
        callee = subject.child_by_field_name("function")
        if callee is None:
            return None
        if callee.type == "identifier" and _text(callee, data) == "expect":
            args = _plain(subject.child_by_field_name("arguments"))
            if len(args) != 1 or matcher is None:
                return None
            inner = args[0]
            inner_waited = False
            if inner.type == "await_expression" and _plain(inner):
                inner, inner_waited = _plain(inner)[0], True
            query = _screen_query(inner, data)
            if query is None:
                return None
            verb, key = query
            if (verb == "find") != inner_waited:
                return None
            if matcher in _PRESENT_MATCHERS:
                sense = "absent" if negated else "present"
            elif matcher in _ABSENT_MATCHERS:
                sense = "present" if negated else "absent"
            else:
                return None
            if verb in ("get", "find") and sense == "absent":
                return None
            return (waited or verb == "find", key, sense)
        if callee.type != "member_expression":
            return None
        prop = callee.child_by_field_name("property")
        target = callee.child_by_field_name("object")
        if prop is None or target is None or matcher is not None:
            return None
        matcher = _text(prop, data)
        while target.type == "member_expression":
            inner_prop = target.child_by_field_name("property")
            if inner_prop is None or _text(inner_prop, data) != "not":
                return None
            negated = not negated
            target = target.child_by_field_name("object")
        subject = target
    return None


def _screen_query(node: Node, data: bytes):
    """``(verb, key)`` of ``screen.<query>(…)`` with a plain-string text."""
    if node.type != "call_expression":
        return None
    callee = node.child_by_field_name("function")
    if callee is None or callee.type != "member_expression":
        return None
    receiver = callee.child_by_field_name("object")
    if receiver is None or receiver.type != "identifier" or _text(receiver, data) != "screen":
        return None
    return ts_tests._query_key(node, data)


def _branch_assertions(statement: Node, data: bytes):
    """:func:`~flag_cleanup.ts_tests._assertions`, without the shapes whose
    sense it cannot read: a query scoped by ``within(…)``, one an ``expect``
    expects to throw (``expect(() => getByText('X')).toThrow()``), and one
    awaited as a rejection (``.rejects``)."""
    found = []
    for node, sense, key in _assertions(statement, data):
        callee = node.child_by_field_name("function")
        if callee is not None and callee.type == "member_expression":
            receiver = callee.child_by_field_name("object")
            if receiver is None or receiver.type != "identifier" or _text(receiver, data) != "screen":
                continue
        ancestor, skip = node.parent, False
        while ancestor is not None and ancestor.id != statement.id:
            if ancestor.type in ("arrow_function", "function_expression"):
                holder = ancestor.parent
                outer = holder.parent if holder is not None and holder.type == "arguments" else None
                fn = outer.child_by_field_name("function") if outer is not None else None
                if fn is not None and _text(fn, data) == "expect":
                    skip = True
                    break
            if ancestor.type == "member_expression":
                prop = ancestor.child_by_field_name("property")
                if prop is not None and _text(prop, data) in ("rejects", "toThrow"):
                    skip = True
                    break
            ancestor = ancestor.parent
        if not skip and not _visibility(node, data):
            found.append((node, sense, key))
    return found


def _visibility(query: Node, data: bytes) -> bool:
    """Whether the assertion on ``query`` is about visibility, which is not
    presence: a hidden element is still in the document."""
    holder = query.parent
    while holder is not None and holder.type in ("arguments", "call_expression", "member_expression", "await_expression"):
        if holder.type == "member_expression":
            prop = holder.child_by_field_name("property")
            if prop is not None and _text(prop, data) == "toBeVisible":
                return True
        if holder.type == "expression_statement":
            break
        holder = holder.parent
    return False


# --- A clean split ------------------------------------------------------------


def _clean_split(preamble: list[Node], parts: list[_Part], context: _Context):
    """``(cut indices, statement count, cut texts)`` when the removed-branch
    parts can be cut out on their own; ``None`` otherwise.

    Clean means: no part matches a stored snapshot (a cut one renumbers the
    rest), nothing in the test reads a spy (its calls count every render),
    touches state every render shares (storage, ``window``, timers, a mock
    server's handlers, a store) or hands a setup binding to both a cut part
    and a kept one (a shared query client keeps what the cut render loaded);
    a cut part that runs before kept code only renders, queries, waits and
    asserts; nothing a cut part declares is read later; and kept code after a
    cut reads only its own locals, imports, same-file functions and globals.
    What the component itself does to shared state during a cut render is
    not visible here; a kept half depending on it fails as it did before.
    """
    data = context.data
    order = [*preamble, *(s for p in parts for s in p.statements)]
    index = {statement.id: n for n, statement in enumerate(order)}
    cut = [s for p in parts if p.value == _REMOVED for s in p.statements]
    kept = [s for p in parts if p.value == _KEPT for s in p.statements]
    if not kept or not cut:
        return None
    for statement in order:
        if ts_tests._STORED_SNAPSHOT.search(_text(statement, data)):
            return None
        for node in _walk(statement):
            if node.type == "property_identifier" and (
                _CALL_COUNTS.match(_text(node, data)) or _text(node, data) in _SHARED_MEMBERS
            ):
                return None
            if node.type == "identifier" and _text(node, data) in _SHARED_STATE:
                return None
    setup = {name for s in preamble for name in _declares(s, data)}
    reads_in_cut = {_text(n, data) for s in cut for n in _walk(s) if n.type == "identifier"}
    reads_in_kept = {_text(n, data) for s in kept for n in _walk(s) if n.type == "identifier"}
    if setup & reads_in_cut & reads_in_kept:
        return None
    first_cut = min(index[s.id] for s in cut)
    last_kept = max(index[s.id] for s in kept)
    # What runs before kept code must only render and observe.
    if any(index[s.id] < last_kept and not _observes(s, context) for s in cut):
        return None
    declared = {name for s in cut for name in _declares(s, data)}
    local = {name for s in [*preamble, *kept] for name in _declares(s, data)}
    allowed = (local | context.file.imported | context.file.local_functions | _GLOBALS) - _SHARED_STATE
    for statement in kept:
        after = index[statement.id] > first_cut
        for node in _walk(statement):
            if node.type != "identifier":
                continue
            name = _text(node, data)
            if name in declared and name not in local:
                return None
            if after and name not in allowed:
                return None
    ordered = sorted(cut, key=lambda s: index[s.id])
    return (
        tuple(index[s.id] for s in ordered),
        len(order),
        tuple(_loose(_text(s, data), context.flag_key) for s in ordered),
    )


def _observes(statement: Node, context: _Context) -> bool:
    """A statement that renders with Testing Library's own ``render``, waits,
    queries, asserts or unmounts, and calls nothing else. A same-file helper
    called inside the render's own arguments (a wrapper factory) may only
    declare and return."""
    data = context.data
    if statement.type == "lexical_declaration":
        declarators = [d for d in _plain(statement) if d.type == "variable_declarator"]
        if not declarators or any(d.child_by_field_name("value") is None for d in declarators):
            return False
    elif statement.type != "expression_statement":
        return False
    renders = [
        n for n in _walk(statement)
        if n.type == "call_expression"
        and (c := n.child_by_field_name("function")) is not None
        and c.type == "identifier" and _text(c, data) in context.renders
    ]
    for node in _walk(statement):
        if node.type == "new_expression":
            if not any(_contains(r, node) for r in renders):
                return False
            continue
        if node.type != "call_expression":
            continue
        callee = node.child_by_field_name("function")
        if callee is None:
            return False
        if callee.type == "identifier":
            name = _text(callee, data)
            if name in context.renders or name in _OBSERVERS or _QUERY.match(name):
                continue
            if any(_contains(r, node) for r in renders) and _declares_only(name, node, context):
                continue
            return False
        if callee.type == "member_expression":
            prop = callee.child_by_field_name("property")
            name = _text(prop, data) if prop is not None else ""
            if name.startswith("to") or _QUERY.match(name) or name == "unmount":
                continue
        return False
    return True


def _declares_only(name: str, call: Node, context: _Context) -> bool:
    """A same-file helper whose body declares and returns, and nothing else."""
    helper = _resolve(name, call, context.data)
    if helper is None or helper is _AMBIGUOUS:
        return False
    body = helper.child_by_field_name("body")
    if body is None:
        return False
    if body.type != "statement_block":
        return True
    return all(s.type in ("lexical_declaration", "return_statement") for s in _plain(body))


def _declares(statement: Node, data: bytes) -> set[str]:
    names: set[str] = set()
    for node in _walk(statement):
        if node.type == "variable_declarator":
            target = node.child_by_field_name("name")
            if target is not None:
                for inner in _walk(target):
                    if inner.type in ("identifier", "shorthand_property_identifier_pattern"):
                        names.add(_text(inner, data))
    return names
