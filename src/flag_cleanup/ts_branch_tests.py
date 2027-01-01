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
the flag anywhere this cannot attribute to a test or keeps module state is
not decided at all (one mocking a module with a literal only partly, see
below), and neither is a part
that sets another flag, names the key anywhere but an override, or gets an
override from a parameter's default.

**Proof: an exact pair.** A removed-branch part is PROVEN to fail once the
removal lands when a kept-branch part in the same group (its innermost
``describe``, so the same hooks run) does exactly the same thing up to one
assertion: statement for statement, from the start of the test (its shared
setup included), the two read the same once each statement is normalised —
whitespace dropped, and the flag's own override taken out (with the argument
it leaves empty, where the helper's parameter defaults to ``{}``), as is the
argument through which a helper call pins the flag (``renderWithFlag(false)``),
which the run takes out with the parameter that fed the override. Every
local binding, render argument, wrapper prop, interaction and wait in
between must match. The first statement where they differ must be the same
Testing Library query asserted the opposite way (present where the other
says absent), both synchronous or both waited for. After the removal the two
run the same code and reach the same point, so one assertion must fail, and
it is not the one whose branch survived. ``toBeVisible`` is not presence;
``expect(screen.getBy…(…))`` is, whatever its matcher, because the query
throws unless the element is there.

**Evidence: an opposed query.** Short of a pair, a removed-branch part that
asserts a query the opposite way from every kept-branch part of its group
that asserts it is EVIDENCE that it tests the removed branch: the different
props, interactions or timing around it may explain the difference instead.

Then:

* **proof, title about the flag being off** ("… when the gate is off", any
  words, or one identifier whose words say so, ``navHiddenWhenFlagOff``):
  the test is deleted.
* **no proof, title about THIS flag being off, and an assertion**: deleted
  too. What the title says is off must be this flag and nothing else: the
  key, all its words, or a run of them holding a word no other key has
  (:func:`_names_this_flag_off`). A bare "the flag" or "its gate", or a
  key word another key the file names has too, deletes it when its group
  sets this flag alone, and the pull request lists it apart for a person to
  check (:func:`_loosely_names_this_flag_off`). A test whose every assertion
  the kept-branch tests make the same way passes once the removal lands and
  is left; an identifier title deletes only beside evidence. See
  :func:`_removed_only`.
* **test runs both branches in sequence, split clean**: its removed-branch
  parts are cut, proven or not (see :func:`_clean_split` for "clean"), with
  the locals only they read (:func:`_stranded_locals`).
* **test renders the removed branch, asserts, then hands a setter the kept
  value**: deleted as switching the flag mid-test (:func:`_switches`).
* **evidence with an off-state title not tied to this flag, proof without
  an off-state title, or a both-branch test that cannot be split cleanly
  and whose removed part asserts against the kept branch**: the flag is
  refused, naming the test.
* **anything else**: nothing here judges it; :mod:`flag_cleanup.ts_tests`
  decides it exactly as before.

A same-file helper only deleted or cut tests called goes with them
(:func:`_drop_stranded_helpers`).

A file whose module mock returns a literal is judged only by its titles and
explicit pins: a test about this flag being off is deleted, and a
both-branch part pinning the removed value itself is cut, unless a mock
names the flag.

**Both branches in one tree.** A ``rerender`` is a render too. One that
gives the flag no value keeps the branch the tree already ran; one passing
the other branch's value, like a second ``render`` with nothing unmounted
between, leaves both branches' trees in play at once, so no half can be cut
without changing what the other sees. Such a test is refused, naming it,
when its removed-branch half asserts a query the opposite way from the kept
branch (in the test itself or its group); otherwise nothing here judges it.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import TYPE_CHECKING
from dataclasses import dataclass

from tree_sitter import Node

from flag_cleanup import inert_calls, ts_option_params, ts_tests, ts_title_state
from flag_cleanup.ts_param_pins import _calls as _pin_calls
from flag_cleanup.ts_param_pins import find_parameter_pins, pinned_calls
from flag_cleanup.ts_syntax import _parse, _walk
from flag_cleanup.ts_tests import (
    _AMBIGUOUS,
    _CALLBACKS,
    _FLAG_WORDS,
    _GLOBALS,
    _MOCKS,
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
    _resolve,
    _sets_key,
    _text,
    _titled_tests,
    _words,
)

if TYPE_CHECKING:
    from flag_cleanup import ts_shared_pins
    from flag_cleanup.ts_shared_pins import Imported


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
    #: Whether the title says THIS flag is off, in the words a deletion on
    #: the title alone accepts (:func:`_names_this_flag_off`,
    #: :func:`_loosely_names_this_flag_off`): that alternative then goes from
    #: the title (:func:`~flag_cleanup.ts_tests.reworded_trimmed`).
    retitle: bool = False
    #: ``(cut, texts)`` with a setup call the cut part alone used added
    #: (:func:`_overridden_setup`), or ``None``. Tried first; when the body no
    #: longer matches it (the run edited that call), the trim falls back to
    #: ``cut`` and ``texts``: the setup is an extra, never a reason not to trim.
    extended: tuple[tuple[int, ...], tuple[str, ...]] | None = None


@dataclass(frozen=True)
class UndecidedTest:
    """A test that asserts the removed branch and cannot be deleted or trimmed."""

    callee: str
    title: str
    ordinal: int
    reason: str


@dataclass(frozen=True)
class StrippedTest:
    """A test that gives the flag a value the run takes out, judged again
    after the engine: taking the value out can leave it identical to a test
    beside it.

    ``removed`` says the value was the removed branch's. Such a test that
    comes out identical to a sibling that did not give that value is
    deleted: the two now run the same code, so one of them tests nothing the
    other does not, and the one whose title was about the removed branch is
    the one that goes, unless the file stores a snapshot. Any other identical
    pair is reported, not edited. See :func:`_twins`.
    """

    callee: str
    title: str
    ordinal: int
    removed: bool
    #: What the test passed after its title, as tokens (:func:`_callback_text`),
    #: before the run: a test the run did not change cannot have been made a
    #: duplicate.
    before: str = ""


@dataclass(frozen=True)
class ReportedTest:
    """A test the run leaves as it is but names in the pull request: it
    runs the removed branch and its title says that is what it tests, but
    nothing shows it fails once that branch is gone (see :data:`UNPROVEN`)."""

    callee: str
    title: str
    ordinal: int


@dataclass(frozen=True)
class SwitchedTest:
    """A test deleted because it switches the flag mid-test: it renders the
    removed branch, asserts something there, then hands a setter the kept
    value (:func:`_switches`). Once the removal lands there is no switch to
    test, and what it asserted before the switch fails."""

    callee: str
    title: str
    ordinal: int


@dataclass(frozen=True)
class TitleOnlyTest:
    """A test deleted on its title alone: it runs the removed branch, asserts
    something the kept-branch tests do not, its group sets this flag and no
    other, and its title says a flag is off without naming which one ("when
    the flag is off") or by a word another key has too
    (:func:`_loosely_names_this_flag_off`). The title may mean another flag,
    so the pull request lists it apart for a person to check."""

    callee: str
    title: str
    ordinal: int


@dataclass(frozen=True)
class PremiseTest:
    """A test that stays though its title says this flag is off: it ran the
    removed branch, but every assertion it makes is one the group's
    kept-branch tests make the same way, so it passes once the removal lands
    (:func:`_agrees`). Its title states a premise that no longer exists ("when
    the flag is off but the environment is critical"), and that clause goes
    (:func:`~flag_cleanup.ts_tests.reworded_premise`). The subject passed the
    same test as a deletion's: this flag's words, or a bare "the flag" in a
    group setting this flag and no other."""

    callee: str
    title: str
    ordinal: int


Decision = (
    PinnedTest | TrimmedTest | UndecidedTest | StrippedTest | ReportedTest | SwitchedTest | TitleOnlyTest
    | PremiseTest
)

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
UNPROVEN = (
    "it runs the branch this removal deletes, its title says that is what it tests, and the "
    "tests beside it set this flag and no other, but nothing shows which of its assertions "
    "only that branch passes, so it may fail once the removal lands"
)
UNSPLITTABLE = (
    "it runs both branches, asserts what only the deleted one does, and the "
    "part that runs the deleted branch cannot be cut out on its own"
)
SHARED = (
    "it takes the value this removal deletes from {name!r}, which it shares with other tests, and nothing "
    "proves that it only tests that value, so it may fail once the removal lands"
)
NOT_DELETED = (
    "it shares a line with other code, so it cannot be deleted on its own; move that code to a line of its own"
)

#: The suffix a trimmed test's title carries in the deleted-tests report.
TRIMMED = " (only the part that ran the removed branch was cut)"

#: The suffix of a test deleted for coming out identical to a sibling.
DUPLICATE = " (identical to {sibling!r} once the flag's value was taken out)"

#: The suffix of a test deleted for switching the flag mid-test (:class:`SwitchedTest`).
SWITCHED_SUFFIX = " (it switches the flag mid-test, a change that no longer exists)"

#: :func:`_contrast`'s decision for a :class:`SwitchedTest`.
SWITCHED = object()

#: The suffix of a test deleted on its title alone (:class:`TitleOnlyTest`).
TITLE_ONLY_SUFFIX = (
    " (deleted on its title alone, which says a flag is off but not in words only this flag's "
    "key has: check it tested this flag)"
)

#: :func:`_contrast`'s decision for a :class:`TitleOnlyTest`.
TITLE_ONLY = object()

#: :func:`_contrast`'s decision for a :class:`PremiseTest`.
PREMISE = object()

#: :func:`_removed_only`'s answer when it decides nothing.
_UNDECIDED = object()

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
    imported: Imported | None = None,
) -> list[Decision]:
    """Every test in ``source`` to delete, trim or refuse over, in source order.

    The title-chosen tests of :func:`~flag_cleanup.ts_tests.find_pinned_tests`
    come first and win: a test they delete, or one inside a group they
    delete, is not judged again here. A test
    :func:`~flag_cleanup.ts_tests.find_named_tests` names is named
    (:class:`ReportedTest`) unless this module decides it on its own.

    A test still undecided that takes the removed value from a constant it
    shares (:mod:`flag_cleanup.ts_shared_pins`; ``imported`` names those the
    file imports) refuses the flag: the run empties the constant, and nothing
    in the test says what that does to it. Not one that only hands the
    constant to a setter once it has asserted everything
    (:mod:`flag_cleanup.ts_last_handoff`).
    """
    from flag_cleanup import ts_shared_pins

    chosen, named = ts_tests.choose_tests(source, language, flag_key, untreated, default, imported)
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
        elif decision is SWITCHED:
            decisions.append(SwitchedTest(identity.callee, identity.title, identity.ordinal))
        elif decision is TITLE_ONLY:
            decisions.append(TitleOnlyTest(identity.callee, identity.title, identity.ordinal))
        elif decision is PREMISE:
            decisions.append(PremiseTest(identity.callee, identity.title, identity.ordinal))
        elif decision is UNPROVEN:
            decisions.append(ReportedTest(identity.callee, identity.title, identity.ordinal))
        elif isinstance(decision, str):
            decisions.append(UndecidedTest(identity.callee, identity.title, identity.ordinal, decision))
        else:
            cut, count, texts, extended, retitle = decision
            decisions.append(
                TrimmedTest(
                    identity.callee, identity.title, identity.ordinal, cut, count, texts, flag_key, retitle, extended
                )
            )
    decided = {(d.callee, d.title, d.ordinal) for d in decisions}
    reads = ts_shared_pins.readers(root, data, flag_key, untreated, imported)
    refused = _shared_refusals(root, data, reads, {node.id for node in taken}) if reads else []
    decisions += [d for d in refused if (d.callee, d.title, d.ordinal) not in decided]
    decided |= {(d.callee, d.title, d.ordinal) for d in refused}
    decisions.extend(
        ReportedTest(n.callee, n.title, n.ordinal) for n in named if (n.callee, n.title, n.ordinal) not in decided
    )
    return decisions


def decide_importer(source: str, language: str, flag_key: str, untreated: str, imported: Imported) -> list[Decision]:
    """:func:`decide` for a file that never names the flag, only imports a
    constant holding its removed value: nothing but the tests reading that
    constant is judged. A title saying "off" in it is no more about this flag
    than in any other file."""
    from flag_cleanup import ts_shared_pins

    data = source.encode("utf-8")
    root = _parse(source, language)
    reads = ts_shared_pins.readers(root, data, flag_key, untreated, imported)
    if not reads:
        return []
    titled = _titled_tests(root, data)
    titles = {node.id: title for node, _c, title in titled}
    gone = {
        read.test.id for read in reads
        if read.test.id in titles and ts_shared_pins.proves(read, titles[read.test.id], flag_key, untreated)
    }
    chosen = [ts_tests._identity(node, titled) for node, _c, _t in titled if node.id in gone]
    return [*chosen, *_shared_refusals(root, data, reads, gone)]


def _shared_refusals(root: Node, data: bytes, reads: list[ts_shared_pins.Read], gone: set[int]) -> list[UndecidedTest]:
    """The tests ``reads`` sit in that stay, ``gone`` being those that go."""
    from flag_cleanup import ts_last_handoff

    every = _titled_tests(root, data, parametrised=True)
    handoffs = ts_last_handoff.Handoffs(root, data)
    left: dict[int, str] = {}
    for read in reads:
        up: Node | None = read.test
        while up is not None and up.id not in gone:
            up = up.parent
        if up is None and read.test.id not in left and not handoffs.after_every_assertion(read.node, read.test):
            left[read.test.id] = read.name
    refused = []
    for node, _callee, title in every:
        if node.id in left and not ts_tests.hedged(title):
            identity = ts_tests._identity(node, every)
            refused.append(
                UndecidedTest(identity.callee, identity.title, identity.ordinal, SHARED.format(name=left[node.id]))
            )
    return refused


def premise_titles(decisions: list[Decision]) -> frozenset[str]:
    """The titles whose premise :func:`~flag_cleanup.ts_tests.rename_kept_titles`
    drops (:class:`PremiseTest`)."""
    return frozenset(d.title for d in decisions if isinstance(d, PremiseTest))


def trimmed_titles(decisions: list[Decision]) -> frozenset[str]:
    """The titles of trimmed tests that say this flag is off, whose removed
    alternative :func:`~flag_cleanup.ts_tests.rename_kept_titles` drops
    (:attr:`TrimmedTest.retitle`)."""
    return frozenset(d.title for d in decisions if isinstance(d, TrimmedTest) and d.retitle)


def kept_subject_titles(
    source: str, language: str, flag_key: str, kept: str, default: FlagDefault = FlagDefault()
) -> frozenset[str]:
    """The titles of leaf tests in ``source`` (the file before the run)
    saying a bare flag is in the KEPT state ("renders the tab when flag on",
    ``nav_entry_shown_when_flag_on``) whose group sets this flag and no
    other: the same evidence on which a test saying "the flag is off" is
    deleted (:func:`_loosely_names_this_flag_off`). Such a "flag" is this one
    even where the test's code spells the word for something else (a page
    about flags), so :func:`~flag_cleanup.ts_tests.rename_kept_titles` may
    drop its clause; every other condition of that rename still applies.
    """
    if kept not in ts_tests._STATES:
        return frozenset()
    data = source.encode("utf-8")
    root = _parse(source, language)
    clause = ts_tests._pinned_clause(kept)
    # Only a title the rename could take is judged: the group's evidence
    # walks its code and helpers, once per test.
    titled = [
        (node, callee, title) for node, callee, title in _titled_tests(root, data)
        if clause.search(ts_tests._snake_words(title) or title)
    ]
    if not titled:
        return frozenset()
    every = _titled_tests(root, data)
    file = _File(root, data)
    calls = pinned_calls(source, language, flag_key)
    context = _Context(
        file, data, flag_key, calls, default, "true" if kept == "false" else "false", kept, frozenset()
    )
    found = set()
    for node, callee, title in titled:
        if "describe" in callee.split(".")[0] or any(o.id != node.id and _contains(node, o) for o, _c, _t in every):
            continue
        group = _group(node, root, data)
        if _loosely_names_this_flag_off(title, group, root, context, state=kept):
            found.add(title)
    return frozenset(found)


def stripped_tests(
    source: str, language: str, flag_key: str, untreated: str, decisions: list[Decision]
) -> list[StrippedTest]:
    """Every leaf test ``decisions`` (from :func:`decide`) leaves alone that
    gives the flag a literal value of its own, an override pair or a helper
    call that pins it: the run takes that value out, which can leave it
    identical to a test beside it. See :class:`StrippedTest`."""
    data = source.encode("utf-8")
    root = _parse(source, language)
    titled = _titled_tests(root, data)
    identities = {node.id: ts_tests._identity(node, titled) for node, _c, _t in titled}
    decided = {(d.callee, d.title, d.ordinal) for d in decisions}
    taken = [
        node for node, _c, _t in titled
        if (identities[node.id].callee, identities[node.id].title, identities[node.id].ordinal) in decided
    ]
    calls = pinned_calls(source, language, flag_key)
    treated = "true" if untreated == "false" else "false"
    found = []
    for node, callee, _title in titled:
        if "describe" in callee.split(".")[0] or any(
            o.id != node.id and _contains(node, o) for o, _c, _t in titled
        ):
            continue
        identity = identities[node.id]
        if any(_contains(other, node) for other in taken):
            continue
        values = set()
        for inner in _walk(node):
            for literal in (untreated, treated):
                if ts_tests._pins(inner, data, flag_key, literal):
                    values.add(literal)
            if inner.type == "call_expression" and (inner.start_byte, inner.end_byte) in calls:
                values.add(calls[(inner.start_byte, inner.end_byte)])
        if values:
            found.append(StrippedTest(
                identity.callee, identity.title, identity.ordinal, untreated in values, _callback_text(node, data) or ""
            ))
    return found


def apply(
    source: str,
    language: str,
    decisions: list[Decision],
    *,
    has_stored_snapshot: Callable[[], bool] | bool = False,
    identical: list[tuple[str, str]] | None = None,
) -> tuple[str, list[str], list[str]]:
    """``source`` with ``decisions`` applied: ``(text, reported titles, refusal reasons)``.

    A deleted test is reported by its title, a trimmed one by its title and
    :data:`TRIMMED`, a deleted twin by its title and :data:`DUPLICATE`. A
    trim whose body no longer matches what was decided on, and every
    undecided test, is a refusal reason instead. ``has_stored_snapshot``
    says whether the file has a stored snapshot outside its own text (see
    :func:`_twins`); ``identical`` collects the pairs :func:`_twins` names.

    Every test is found by its identity in the text the run left, before
    anything is deleted from it: deleting a test renumbers the later tests
    of its title.
    """
    original = source
    whole = [d for d in decisions if isinstance(d, PinnedTest)]
    switched = {PinnedTest(d.callee, d.title, d.ordinal) for d in decisions if isinstance(d, SwitchedTest)}
    title_only = {PinnedTest(d.callee, d.title, d.ordinal) for d in decisions if isinstance(d, TitleOnlyTest)}
    reasons = [f"{d.title!r}: {d.reason}" for d in decisions if isinstance(d, UndecidedTest)]
    trims = [d for d in decisions if isinstance(d, TrimmedTest)]
    trimmed: list[str] = []
    if trims:
        # A cut leaves every test in place, so no identity moves.
        source = _apply_trims(source, language, trims, trimmed, reasons)
    deletions, pairs = _twins(source, language, decisions, has_stored_snapshot)
    if identical is not None:
        identical.extend(pairs)
    twins = {PinnedTest(d.callee, d.title, d.ordinal): sibling for d, sibling in deletions}
    stuck: list[PinnedTest] = []
    source, deleted = ts_tests.delete_test_identities(
        source, language, [*whole, *switched, *title_only, *twins], comments=frozenset(twins), stuck=stuck
    )
    if deleted or trimmed:
        source = _drop_stranded_helpers(original, source, language)
    # A chosen test sharing a line with other code (`}); cleanup();`) cannot
    # be cut out of it, and left silently it would fail. One not found at all
    # was deleted already, by the rules or another pass.
    reasons += [f"{d.title!r}: {NOT_DELETED}" for d in stuck if d not in twins]
    inside = {d: d.inside for d in whole}
    titles = [
        title
        for d in deleted if d not in twins and d not in switched and d not in title_only
        for title in ts_title_state.rows_of(d.title, inside.get(d, ()))
    ] + trimmed
    titles += [d.title + SWITCHED_SUFFIX for d in deleted if d in switched]
    titles += [d.title + TITLE_ONLY_SUFFIX for d in deleted if d in title_only]
    titles += [d.title + DUPLICATE.format(sibling=twins[d]) for d in deleted if d in twins]
    return source, titles, reasons


def _drop_stranded_helpers(before: str, after: str, language: str) -> str:
    """``after`` without the file's helpers (a function declaration, or a
    ``const`` holding a function, at the top level or directly in a
    ``describe`` body) that something in ``before`` called and nothing in
    ``after`` names: only a deleted or cut test did, and left in, each fails
    lint as unused. Declaring a function does nothing, so deleting one is
    safe. One named any other way stays: exported, in an ``each`` table, by a
    namespace or an overload of the same name, or in a string (``eval``,
    ``new Function``), which no identifier shows."""
    original = before.encode("utf-8")
    old_root = _parse(before, language)
    while True:
        data = after.encode("utf-8")
        root = _parse(after, language)
        spans = []
        for statement in _helper_statements(root, data):
            name = _helper_name(statement, data)
            if (
                name is not None
                and _mentions(old_root, original, name)
                and not _mentions(root, data, name)
                and not _in_a_string(root, data, name)
            ):
                span = ts_tests._own_lines(statement, data)
                if span is not None:
                    spans.append(span)
        if not spans:
            return after
        for start, end in sorted(spans, reverse=True):
            data = data[:start] + data[end:]
        after = data.decode("utf-8")


def _helper_statements(root: Node, data: bytes) -> list[Node]:
    """The statements that may declare a helper: the file's own, and those
    directly in the body of each of its groups."""
    found = list(root.named_children)
    for node in _walk(root):
        if node.type == "call_expression" and _is_group(node, data):
            found.extend(_body_statements(node) or [])
    return found


def _helper_name(statement: Node, data: bytes) -> str | None:
    """The name of the function ``statement`` declares."""
    if statement.type == "function_declaration":
        name = statement.child_by_field_name("name")
        return _text(name, data) if name is not None else None
    if statement.type == "lexical_declaration":
        declarators = _declarators(statement)
        if len(declarators) == 1:
            name = declarators[0].child_by_field_name("name")
            value = declarators[0].child_by_field_name("value")
            if (
                name is not None and name.type == "identifier"
                and value is not None and value.type in ("arrow_function", "function_expression", "function")
            ):
                return _text(name, data)
    return None


def _declaring(root: Node, data: bytes, name: str) -> list[tuple[int, int]]:
    """The spans of the helpers declaring ``name``."""
    return [
        (statement.start_byte, statement.end_byte)
        for statement in _helper_statements(root, data)
        if _helper_name(statement, data) == name
    ]


def _outside(node: Node, spans: list[tuple[int, int]]) -> bool:
    return not any(start <= node.start_byte and node.end_byte <= end for start, end in spans)


def _mentions(root: Node, data: bytes, name: str) -> bool:
    """Whether ``root`` names ``name`` anywhere outside the helpers declaring
    it."""
    spans = _declaring(root, data, name)
    return any(
        node.type in ("identifier", "shorthand_property_identifier", "type_identifier")
        and _text(node, data) == name
        and _outside(node, spans)
        for node in _walk(root)
    )


def _in_a_string(root: Node, data: bytes, name: str) -> bool:
    """Whether a string or template outside the helpers declaring ``name``
    spells it as a word."""
    spans = _declaring(root, data, name)
    word = re.compile(rf"(?<![\w$]){re.escape(name)}(?![\w$])")
    return any(
        node.type in ("string", "template_string")
        and word.search(_text(node, data))
        and _outside(node, spans)
        for node in _walk(root)
    )


def chosen_titles(decisions: list[Decision]) -> list[str]:
    """The title of each test ``decisions`` chose as one of the removed
    branch: to delete, cut, refuse over or name."""
    return [d.title for d in decisions if not isinstance(d, StrippedTest)]


def reported_tests(decisions: list[Decision]) -> list[str]:
    """The title of each test ``decisions`` names without changing it."""
    return [d.title for d in decisions if isinstance(d, ReportedTest)]


def identical_pairs(
    source: str, language: str, decisions: list[Decision], has_stored_snapshot: Callable[[], bool] | bool = False
) -> list[tuple[str, str]]:
    """``(title, sibling title)`` for each pair of tests :func:`_twins` names
    in ``source``, the text the run left before :func:`apply`."""
    return _twins(source, language, decisions, has_stored_snapshot)[1]


def _twins(
    source: str, language: str, decisions: list[Decision], has_stored_snapshot: Callable[[], bool] | bool = False
) -> tuple[list[tuple[StrippedTest, str]], list[tuple[str, str]]]:
    """``(twins to delete, pairs to name)`` among the tests the run took the
    flag's value out of (:class:`StrippedTest`).

    Such a test is now, callee and callback alike, token for token the same
    as another leaf test of its innermost group, and was not before the run.
    One that gave the flag the removed branch's value, beside one that did
    not, tests nothing the other does not, and is deleted as ``(test,
    sibling title)``. Every other pair is named as ``(title, sibling
    title)``: two that both pinned the removed branch, two that neither
    did, and a twin the file's stored snapshot keeps. A stored snapshot is
    filed under its test's title, wherever in the file the matcher is called
    (the test, a group hook, a helper), and deleting the test would orphan
    it; ``has_stored_snapshot`` says whether one is stored for the file on
    disk, for a matcher out of sight.
    """
    stripped = [d for d in decisions if isinstance(d, StrippedTest)]
    if not stripped:
        return [], []
    data = source.encode("utf-8")
    root = _parse(source, language)
    titled = _titled_tests(root, data)
    identity = {node.id: ts_tests._identity(node, titled) for node, _c, _t in titled}

    def key(d) -> tuple[str, str, int]:
        return (d.callee, d.title, d.ordinal)

    removed = {key(d) for d in stripped if d.removed}
    whole = {key(d) for d in decisions if isinstance(d, (PinnedTest, SwitchedTest, TitleOnlyTest))}
    gone = [n for n, _c, _t in titled if key(identity[n.id]) in whole]
    leaves = [
        (node, callee, title) for node, callee, title in titled
        if "describe" not in callee.split(".")[0]
        and not any(o.id != node.id and _contains(node, o) for o, _c, _t in titled)
        and not any(_contains(g, node) for g in gone)
    ]
    wanted = {key(d): d for d in stripped}
    texts = {node.id: _callback_text(node, data) for node, _c, _t in leaves}
    groups = {node.id: _group(node, root, data).id for node, _c, _t in leaves}
    found: list[tuple[StrippedTest, Node, list[tuple[Node, str]]]] = []
    for node, callee, _title in leaves:
        candidate = wanted.get(key(identity[node.id]))
        mine = texts[node.id]
        if candidate is None or mine is None or mine == candidate.before:
            continue
        same = [
            (other, other_title) for other, other_callee, other_title in leaves
            if other.id != node.id and other_callee == callee
            and groups[other.id] == groups[node.id] and texts[other.id] == mine
        ]
        if same:
            found.append((candidate, node, same))

    stored: bool | None = None

    def snapshotted() -> bool:
        nonlocal stored
        if stored is None:
            stored = bool(ts_tests._STORED_SNAPSHOT.search(source)) or (
                has_stored_snapshot() if callable(has_stored_snapshot) else bool(has_stored_snapshot)
            )
        return stored

    deletions: list[tuple[StrippedTest, str]] = []
    deleted: set[int] = set()
    for candidate, node, same in found:
        kept = [title for other, title in same if key(identity[other.id]) not in removed]
        if candidate.removed and kept and not snapshotted():
            deletions.append((candidate, kept[0]))
            deleted.add(node.id)
    pairs: list[tuple[str, str]] = []
    # The tests of the removed branch first, so a pair is named by it.
    for candidate, node, same in sorted(found, key=lambda f: not f[0].removed):
        if node.id in deleted:
            continue
        others = [title for other, title in same if other.id not in deleted]
        if not others:
            continue
        pair = (candidate.title, others[0])
        if pair not in pairs and pair[::-1] not in pairs:
            pairs.append(pair)
    return deletions, pairs


def _callback_text(test: Node, data: bytes) -> str | None:
    """Everything a test call passes after its title, as its sequence of
    leaf tokens: whitespace between tokens dropped, whitespace inside a
    string, template, regex or JSX text kept (JSX text trimmed at its ends,
    where JSX drops it)."""
    arguments = test.child_by_field_name("arguments")
    named = _plain(arguments) if arguments is not None else []
    if len(named) < 2:
        return None
    tokens: list[str] = []
    for node in named[1:]:
        for inner in _walk(node):
            if inner.child_count:
                continue
            text = _text(inner, data)
            tokens.append(text.strip() if inner.type == "jsx_text" else text)
    return "\x00".join(tokens)


def _apply_trims(source: str, language: str, trims: list[TrimmedTest], titles: list[str], reasons: list[str]) -> str:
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
    return data.decode("utf-8")


def _trim_spans(statements: list[Node], trim: TrimmedTest, data: bytes) -> list[tuple[int, int]] | None:
    if len(statements) != trim.statements:
        return None
    for cut, texts in [*([trim.extended] if trim.extended else []), (trim.cut, trim.texts)]:
        if tuple(_loose(_text(statements[i], data), trim.flag_key) for i in cut) == texts:
            spans = _cut_spans(statements, cut, data)
            if spans is not None:
                return spans
    return None


def _cut_spans(statements: list[Node], cut: tuple[int, ...], data: bytes) -> list[tuple[int, int]] | None:
    runs: list[list[int]] = []
    for index in cut:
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
    if file.module_state:
        return []
    source = data.decode("utf-8")
    # A mock factory returning a literal may be what a read sees, so nothing
    # here is proven or cut in such a file. A test whose title says it tests
    # the removed branch, and that runs it, is still deleted
    # (:func:`_removed_only`), unless a factory names the flag.
    clean = _factories_clean(root, file)
    if not clean and any(
        flag_key in _text(n, data) for n in _walk(root)
        if n.type == "call_expression" and _text(n.child_by_field_name("function") or n, data) in _MOCKS
    ):
        return []
    calls = pinned_calls(source, language, flag_key)
    treated = "true" if untreated == "false" else "false"
    leaves = [
        (node, title)
        for node, callee, title in titled
        if "describe" not in callee.split(".")[0]
        and not any(o.id != node.id and _contains(node, o) for o, _c, _t in titled)
    ]
    hooks = [n for n in _walk(root) if n.type == "call_expression" and _is_hook(n, data)]
    held = _held(root, data, flag_key, file, [n for n, _t in leaves], hooks)
    if held is None:
        return []

    def sets_flag(scope: Node) -> bool:
        return any(
            _sets_key(i, data, flag_key) or (i.type in _NAMES and _text(i, data) in held) for i in _walk(scope)
        )

    # A hook sets the flag itself, or through a same-file helper it calls
    # (`beforeEach(() => prime())`); one whose helpers cannot be resolved is
    # taken to.
    setters = []
    for hook in hooks:
        helpers = _helper_closure([hook], file, set())
        if helpers is None or any(sets_flag(scope) for scope in (hook, *helpers)):
            setters.append(hook)
    renders = _testing_library_renders(root, data)
    context = _Context(
        file, data, flag_key, calls, default, untreated, treated, renders, held,
        _pin_spans(root, data, flag_key, source, language),
    )

    parts_of: dict[int, list[_Part]] = {}
    preamble_of: dict[int, list[Node]] = {}
    unsplit_of: dict[int, list[_Part]] = {}
    switched: set[int] = set()
    for node, _title in leaves:
        statements = _body_statements(node)
        if statements is None or any(_hooked(h, node, data) for h in setters):
            continue
        if clean and _switches(statements, root, context):
            switched.add(node.id)
            continue
        preamble, parts = _split(statements, context)
        if any(_gives_value(s, context) for s in preamble):
            continue
        preamble_of[node.id] = preamble
        parts_of[node.id] = []
        segments_of: list[_Part] = []
        for part in parts:
            segments = _segments(part, context)
            if segments is None:
                parts_of[node.id].append(_Part(part, _value(part, context)))
                continue
            # Rendered more than once with nothing unmounted between: one
            # branch when every later render is a `rerender` of the same one.
            values = {segment.value for segment in segments}
            same = len(values) == 1 and all(_rerender(segment.statements[0], context) for segment in segments[1:])
            parts_of[node.id].append(_Part(part, values.pop() if same else _UNKNOWN))
            segments_of.extend(segments)
        if {_REMOVED, _KEPT} <= {segment.value for segment in segments_of}:
            unsplit_of[node.id] = segments_of

    found = []
    for node, title in leaves:
        if node.id in switched:
            found.append((node, SWITCHED))
            continue
        segments = unsplit_of.get(node.id)
        if segments is not None:
            if not clean:
                continue
            # Both branches rendered with nothing unmounted between them: the
            # first tree is still in the document while the second renders,
            # so neither can be cut without changing what the other sees.
            group = _group(node, root, data)
            peers = [(n, preamble_of[n.id], parts_of[n.id]) for n, _t in leaves
                     if n.id in parts_of and _group(n, root, data).id == group.id]
            senses = (_kept_senses(peers, data), _kept_senses([(node, [], segments)], data))
            if any(
                _opposes(segment, kept, data)
                for segment in segments if segment.value == _REMOVED
                for kept in senses
            ):
                found.append((node, UNSPLITTABLE))
            continue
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
        values = {p.value for p in parts}
        verdict = ts_tests.title_verdict(title, *ts_tests.title_patterns(flag_key, untreated))
        about = _about_this_flag(title, group, root, context)
        if values == {_REMOVED}:
            decision = _removed_only(
                node, title, verdict, about, removed, proven, evident, kept, group, root, context, clean
            )
            if decision is not _UNDECIDED:
                found.append((node, decision))
            continue
        if not clean and not all(_pins_removed(p.statements, context) for p in removed):
            # A mock factory may be what a read sees; a part pinning the
            # removed value itself still says which branch it runs.
            continue
        own = _kept_senses([(node, [], parts)], data)
        opposed = evident or [p for p in removed if _opposes(p, own, data)]
        if _UNKNOWN in values:
            # Both branches in one test, and a part whose branch cannot be
            # read: nothing can be cut by the branch it runs.
            if opposed:
                found.append((node, UNSPLITTABLE))
            continue
        # Both branches in one test, each part unmounted before the next: the
        # parts that ran the removed branch are cut, whether or not anything
        # proves they fail once the removal lands. Left in, each runs the
        # kept branch under a title or assertions about the removed one.
        trim = _clean_split(preamble_of[node.id], parts, context)
        if trim is not None:
            retitle = not ts_tests.hedged(title) and (
                _names_this_flag_off(title, group, root, context)
                or _loosely_names_this_flag_off(title, group, root, context)
            )
            found.append((node, (*trim, retitle)))
        elif opposed:
            found.append((node, UNSPLITTABLE))
    return found


def _removed_only(node, title, verdict, about, removed, proven, evident, kept, group, root, context, clean):
    """The decision for a test every part of which runs the removed branch:
    ``None`` deletes it, :data:`TITLE_ONLY` deletes it and lists it apart,
    :data:`UNPROVEN` names it, a string refuses with
    that reason, :data:`_UNDECIDED` decides nothing.

    A pair proves the test fails, and a title saying the flag is off
    corroborates it. Without a pair, a title saying the flag is off is
    grounds on its own, once the test asserts something and what the title
    says is off can only be this flag (:func:`_names_this_flag_off`).
    Two exceptions: a test whose every assertion the kept-branch tests of
    its group make the same way passes once the removal lands, and is left;
    and a title written as one identifier deletes only beside evidence (an
    opposed query), its words being just as likely a component's name. A
    title saying "the flag is off", or a key word another key has, in a
    group setting only this flag, deletes it as :data:`TITLE_ONLY`
    (:func:`_loosely_names_this_flag_off`). One left over whose subject is
    still a flag (another key's word stands where it can reach) is named,
    evidence or not, and in a file whose module mock returns a literal too
    (:func:`_flag_is_the_subject`).
    """
    data = context.data
    says_off = verdict is not None or about
    if clean and proven:
        return None if says_off else UNCORROBORATED
    if not says_off:
        return _UNDECIDED
    identifier = ts_tests.is_identifier(title)
    asserts = _asserts(removed, context)
    if asserts and _names_this_flag_off(title, group, root, context) and not _agrees(removed, kept, data):
        if not identifier or evident:
            return None
    # A bare "the flag is off", or a key word another key has too, in a group
    # setting this flag alone: deleted, and listed apart for a person to check
    # that it was this flag's test.
    if (
        asserts
        and (not identifier or evident)
        and _loosely_names_this_flag_off(title, group, root, context)
        and not _agrees(removed, kept, data)
    ):
        return TITLE_ONLY
    # Its title says this flag is off, but each of its assertions holds on the
    # kept branch too: it stays, and its title's premise goes.
    if (
        asserts
        and not identifier
        and _agrees(removed, kept, data)
        and (
            _names_this_flag_off(title, group, root, context)
            or _loosely_names_this_flag_off(title, group, root, context)
        )
    ):
        return PREMISE
    # Its title says a flag is off, and its group sets this flag alone, but
    # not in words only this flag's key has: named, for a person to judge,
    # evidence or not, and in a file whose module mock returns a literal too.
    named = about and _flag_is_the_subject(title, context) and not _agrees(removed, kept, data)
    if not clean:
        return UNPROVEN if named else _UNDECIDED
    if evident and (identifier or named):
        return UNPROVEN
    if evident:
        return UNPAIRED
    if about and not _agrees(removed, kept, data):
        return UNPROVEN
    return _UNDECIDED


def _asserts(parts: list[_Part], context: _Context) -> bool:
    """Whether ``parts``, or a same-file helper they call, assert anything:
    an ``expect``/``assert`` call, or a call to a helper named for one
    (``expectNoA11yViolations()``)."""
    statements = [s for p in parts for s in p.statements]
    helpers = _helper_closure(statements, context.file, set()) or []
    for scope in [*statements, *helpers]:
        for node in _walk(scope):
            if node.type != "call_expression":
                continue
            callee = node.child_by_field_name("function")
            while callee is not None and callee.type == "member_expression":
                callee = callee.child_by_field_name("object")
            while callee is not None and callee.type == "call_expression":
                callee = callee.child_by_field_name("function")
                while callee is not None and callee.type == "member_expression":
                    callee = callee.child_by_field_name("object")
            if callee is not None and callee.type == "identifier" and re.match(
                r"(?:expect|assert)", _text(callee, context.data)
            ):
                return True
    return False


def _pins_removed(scopes: list[Node], context: _Context) -> bool:
    """Whether ``scopes`` themselves give the flag the removed value: an
    override literal, or a helper call proven to pin it there."""
    for node in (n for scope in scopes for n in _walk(scope)):
        if ts_tests._pins(node, context.data, context.flag_key, context.untreated):
            return True
        if node.type == "call_expression" and context.calls.get((node.start_byte, node.end_byte)) == context.untreated:
            return True
    return False


#: The node types a name read only as a type sits under (``typeof FLAGS_ON``).
_TYPE_POSITIONS = frozenset(
    {"type_annotation", "type_query", "type_arguments", "type_parameters", "type_alias_declaration", "generic_type"}
)


def _switches(statements: list[Node], root: Node, context: _Context) -> bool:
    """Whether a test renders the removed branch, asserts something there,
    and then hands a setter the kept value, switching the flag mid-test.

    The test renders once, and gives the flag no value but through
    constants outside it (:func:`_held`) each holding the kept literal
    for the flag alone. Every read of one is an argument of a call that is
    not a render, in a statement after the render's, and an assertion
    comes between the render and the first of them: until then the
    registry's default, the removed value, is what the tree ran. Once the
    removal lands the constant holds nothing for the flag, the switch does
    nothing, and the assertion made before it fails."""
    data = context.data
    if context.default.literal != context.untreated or not context.held:
        return False
    rendering = [n for n, s in enumerate(statements) if _render_calls(s, context)]
    if len(rendering) != 1 or len(_render_calls(statements[rendering[0]], context)) != 1:
        return False
    first = rendering[0]
    helpers = _helper_closure(statements, context.file, set())
    if helpers is None:
        return False
    keys = (context.flag_key, *context.default.siblings)
    switch_at: int | None = None
    for n, statement in enumerate(statements):
        for node in _walk(statement):
            if any(_sets_key(node, data, key) for key in keys) or (
                node.type == "string" and _literal_text(node, data) in keys
            ):
                return False
            if node.type == "call_expression" and (node.start_byte, node.end_byte) in context.calls:
                return False
            if node.type not in _NAMES or _text(node, data) not in context.held:
                continue
            if _in_type(node, statement):
                continue
            if n <= first or _held_literal(_text(node, data), root, context) != context.treated:
                return False
            call = node.parent.parent if node.parent is not None and node.parent.type == "arguments" else None
            if call is None or call.type != "call_expression" or _render_calls(call, context):
                return False
            switch_at = n if switch_at is None else min(switch_at, n)
    for helper in helpers:
        if any(_sets_key(node, data, key) for node in _walk(helper) for key in keys) or any(
            node.type in _NAMES and _text(node, data) in context.held for node in _walk(helper)
        ):
            return False
    if switch_at is None:
        return False
    between = [_Part(statements[first:switch_at], _REMOVED)]
    return _asserts(between, context)


def _in_type(node: Node, stop: Node) -> bool:
    ancestor = node.parent
    while ancestor is not None and ancestor.id != stop.id:
        if ancestor.type in _TYPE_POSITIONS:
            return True
        ancestor = ancestor.parent
    return False


def _held_literal(name: str, root: Node, context: _Context) -> str | None:
    """The literal a constant outside every test (:func:`_held`) gives the
    flag in its own object, ``const FLAGS_ON = { 'k': true }``; ``None`` when
    it holds anything else, another flag's value or a spread included."""
    data = context.data
    for node in _walk(root):
        if node.type != "variable_declarator":
            continue
        target = node.child_by_field_name("name")
        value = node.child_by_field_name("value")
        if target is None or _text(target, data) != name or value is None or value.type != "object":
            continue
        members = _plain(value)
        if len(members) != 1 or members[0].type != "pair" or not _sets_key(members[0], data, context.flag_key):
            return None
        literal = members[0].child_by_field_name("value")
        return literal.type if literal is not None and literal.type in ("true", "false") else None
    return None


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
    #: The constants outside the tests holding a value for the flag (:func:`_held`).
    held: frozenset[str] = frozenset()
    #: The bytes of each argument (or option) through which a helper call
    #: pins the flag (:func:`_pin_spans`): the run takes them out.
    pin_spans: frozenset[tuple[int, int]] = frozenset()


def _pin_spans(root: Node, data: bytes, flag_key: str, source: str, language: str) -> frozenset[tuple[int, int]]:
    """The bytes of each boolean literal a helper call passes for a parameter
    (or an option) proven to feed the flag's override
    (:func:`~flag_cleanup.ts_param_pins.find_parameter_pins`), with the
    separator beside it: what the run takes out of ``renderWithFlag(false)``
    and ``renderGate({ on: false })``. Two calls that differ only there run
    the same code once the removal lands."""
    spans: set[tuple[int, int]] = set()
    for pin in find_parameter_pins(source, language, flag_key):
        for call in _pin_calls(root, data, pin.function):
            arguments = ts_option_params.elements(call.child_by_field_name("arguments"))
            argument = arguments[pin.index] if len(arguments) > pin.index else None
            if argument is None:
                continue
            target = argument
            if pin.option:
                passed = ts_option_params.passed(argument, pin.parameter, data)
                target = passed.pair if passed is not None else None
                if target is None:
                    continue
                value = target.child_by_field_name("value")
                if value is None or value.type not in ("true", "false"):
                    continue
            elif argument.type not in ("true", "false"):
                continue
            span = ts_option_params.element_span(target)
            if span is not None:
                spans.add(span)
    return frozenset(spans)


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


def _held(root, data, flag_key, file, leaves, hooks) -> frozenset[str] | None:
    """The names of the constants outside every test, hook and same-file
    helper that hold a value for the flag (``const FLAGS_ON = { 'k': true }``),
    or ``None`` when the file gives the flag a value anywhere else.

    A constant holding such a value may only be read by a test, a hook, a
    helper, or another constant (which then holds it too): any other read
    could hand it on out of sight, and the file is not decided. A test that
    reads one of these names is not decided either (see :func:`_value`), so
    the rest of the file can be.
    """
    closure = _helper_closure([*leaves, *hooks], file, set())
    if closure is None:
        return None
    covered = [*leaves, *hooks, *closure]

    def free(node: Node) -> bool:
        return not any(_contains(scope, node) for scope in covered)

    held: set[str] = set()
    for node in _walk(root):
        if _sets_key(node, data, flag_key) and free(node):
            name = _holding_constant(node, data)
            if name is None:
                return None
            held.add(name)
    grown = bool(held)
    while grown:
        grown = False
        for node in _walk(root):
            if node.type not in _NAMES or _text(node, data) not in held or not free(node):
                continue
            if node.parent is not None and node.parent.type == "variable_declarator" and (
                node.parent.child_by_field_name("name") == node
            ):
                continue  # the constant's own name
            name = _holding_constant(node, data)
            if name is None:
                return None
            if name not in held:
                held.add(name)
                grown = True
    return frozenset(held)


#: The nodes that read a name.
_NAMES = frozenset({"identifier", "shorthand_property_identifier"})


def _holding_constant(node: Node, data: bytes) -> str | None:
    """The name of the ``const`` whose value holds ``node``, or ``None``."""
    ancestor = node.parent
    while ancestor is not None and ancestor.type != "variable_declarator":
        if ancestor.type in ("arrow_function", "function_expression", "function_declaration", "class_body",
                             "statement_block", "call_expression", "new_expression", "assignment_expression"):
            return None  # computed, or inside code: not a value the constant just holds
        ancestor = ancestor.parent
    if ancestor is None:
        return None
    name = ancestor.child_by_field_name("name")
    value = ancestor.child_by_field_name("value")
    declaration = ancestor.parent
    if (
        name is None or name.type != "identifier" or value is None or not _contains(value, node)
        or declaration is None or declaration.type != "lexical_declaration"
        or not any(c.type == "const" for c in declaration.children)
    ):
        return None
    return _text(name, data)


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
    """The calls in ``scope`` that render: Testing Library's ``render``, a
    ``rerender`` (``rerender(…)``, ``view.rerender(…)``), or a same-file
    helper whose own body calls ``render``."""
    found = []
    for node in _walk(scope):
        if node.type != "call_expression":
            continue
        callee = node.child_by_field_name("function")
        if callee is not None and callee.type == "member_expression":
            prop = callee.child_by_field_name("property")
            if prop is not None and _text(prop, context.data) == "rerender":
                found.append(node)  # `view.rerender(<X />)`
            continue
        if callee is None or callee.type != "identifier":
            continue
        name = _text(callee, context.data)
        if name in context.renders or name == "rerender":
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


def _segments(part: list[Node], context: _Context) -> list[_Part] | None:
    """``part`` split before each statement that renders, with the branch
    each piece runs, when it renders more than once with nothing unmounted
    between (two ``render`` calls, or a ``rerender``); ``None`` otherwise, or
    when one statement renders twice. A ``rerender`` giving the flag no value
    of its own runs the branch the render before it ran (:func:`_value`)."""
    starts = []
    for n, statement in enumerate(part):
        rendered = _render_calls(statement, context)
        if len(rendered) > 1:
            return None
        if rendered:
            starts.append((n, rendered[0]))
    if len(starts) < 2:
        return None
    segments = []
    for index, (start, call) in enumerate(starts):
        end = starts[index + 1][0] if index + 1 < len(starts) else len(part)
        pieces = part[: end] if index == 0 else part[start:end]
        inherits = _rerender(part[start], context)
        previous = segments[-1].value if inherits and segments else None
        if inherits and previous is None:
            return None
        segments.append(_Part(pieces, _value(pieces, context, inherits=previous)))
    return segments


def _rerender(statement: Node, context: _Context) -> bool:
    """Whether the render ``statement`` holds is a ``rerender``."""
    rendered = _render_calls(statement, context)
    callee = rendered[0].child_by_field_name("function") if len(rendered) == 1 else None
    if callee is not None and callee.type == "member_expression":
        callee = callee.child_by_field_name("property")
    return callee is not None and _text(callee, context.data) == "rerender"


def _gives_value(scope: Node, context: _Context) -> bool:
    """Whether ``scope`` could give this flag, or another, a value."""
    keys = (context.flag_key, *context.default.siblings)
    return any(_sets_key(n, context.data, key) for n in _walk(scope) for key in keys) or any(
        (n.type == "string" and _literal_text(n, context.data) in keys)
        or (n.type in _NAMES and _text(n, context.data) in context.held)
        for n in _walk(scope)
    )


def _value(part: list[Node], context: _Context, *, inherits: str | None = None) -> str:
    """Which branch ``part`` runs: from its own overrides and the helpers it
    calls, or the registry's default when it gives the flag no value. A
    ``rerender`` keeps the tree's wrapper, so one giving no value of its own
    runs the branch before it, ``inherits``."""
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
            if node.type in _NAMES and _text(node, data) in context.held and not _in_type(node, scope):
                # A constant holding a value for the flag: read it, and it is
                # the test's value, which this does not follow. `typeof` it
                # in a parameter's type reads nothing.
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
        if inherits is not None:
            return inherits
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
                # A spread of a name this file binds is that name's object,
                # trusted as the prop handed the name alone is; its own
                # pairs are read where they stand.
                if any(m.type == "spread_element" and not _bound_spread(m, context) for m in _plain(inner)):
                    return True
            elif inner.type != "identifier" or _text(inner, data) in context.file.imported:
                return True
    return False


def _bound_spread(spread: Node, context: _Context) -> bool:
    """Whether ``...name`` spreads a plain name this file binds."""
    argument = _plain(spread)
    return (
        len(argument) == 1 and argument[0].type == "identifier"
        and _text(argument[0], context.data) not in context.file.imported
    )


# --- Which flag a title is about ----------------------------------------------


def _about_this_flag(title: str, group: Node, root: Node, context: _Context) -> bool:
    """Whether a test that runs the removed branch says, in its title, that
    this is what it tests, and its group shows which flag "the flag" is.

    The title names a flag in the removed state, by a subject word ("the
    flag is off") or a word of the key ("when analytics is off"), unhedged.
    Neither names THIS flag on its own: a test left at every flag's default
    runs the removed branch of each one defaulting there. The group settles
    it: the code directly in the test's innermost group (its own tests,
    hooks and constants, not a nested group's) sets this flag somewhere and
    no other the run knows of, so its tests are about this flag.
    """
    if ts_tests.hedged(title) or not ts_tests.says(
        _named_state_pattern(_words_of(context.flag_key), context.untreated, subjects=True), title
    ):
        return False
    # "When the dark flag is off" beside this flag's tests is about the flag
    # a word of whose key it names, which is not this one.
    others = set().union(*(_words_of(key) for key in context.default.siblings)) - _words_of(context.flag_key)
    if others and any(
        ts_tests.says(_named_state_pattern(others, state, subjects=False), title) for state in ts_tests._STATES
    ):
        return False
    keys = _keys_set_directly(group, root, context)
    return keys == {context.flag_key}


#: A subject noun that may follow a run of the key's words ("the permanence
#: gate is off").
_BARE_NOUNS = r"(?:feature[\s_-]+flag|flag|gate|feature)"
#: Verbs of being that may sit between the subject and the state.
_BEING = r"(?:[\s_-]+(?:is|are|was|were|stays?|remains?|still|gets|got|been|being|has))*"


def _flag_is_the_subject(title: str, context: _Context) -> bool:
    """Whether what ``title`` says is off is a flag: "the flag", "its gate",
    "the feature", or words of this flag's key, which other keys may have
    too ("when analytics is off"); not a UI noun ("when the toggle is
    switched off")."""
    words = [w for w in ts_tests._key_words(context.flag_key) if len(w) > 1 and not w.isdigit()]
    subjects = [_BARE_NOUNS, *(re.escape(w) for w in words)]
    state = rf"[\s_-]+(?:{ts_tests._STATES[context.untreated]})\b"
    pattern = re.compile(
        rf"\b(?:{'|'.join(subjects)})(?:[\s_-]+{_BARE_NOUNS})?\b{_BEING}{state}", re.IGNORECASE
    )
    return any(pattern.search(text) for text in (title, ts_tests.as_prose(title)))


def _names_this_flag_off(title: str, group: Node, root: Node, context: _Context) -> bool:
    """Whether ``title`` says THIS flag is off, in words of its key that no
    other key could be, for a test deleted on its title with no pair beside
    it.

    The subject is the key itself (``when web-flag-permanence is off``) or
    all its words (``when web flag permanence is off``), a flag noun after
    them or not; or a shorter run of the key's words that includes one no
    other key the run knows of has, in any inflection
    (:func:`ts_tests.shares_a_word`), followed by a flag
    noun (``when the permanence gate is off``). Only verbs of being may
    stand between the subject and the state. A bare "the flag", "its gate" or "the
    feature" never is: it can be another flag's, or no flag at all ("renders
    nothing when the gate is disabled"); :func:`_loosely_names_this_flag_off`
    decides such a title.
    """
    if ts_tests.hedged(title):
        return False
    flag_key, untreated = context.flag_key, context.untreated
    if ts_tests.title_verdict(title, *ts_tests.title_patterns(flag_key, untreated, generic=False)) is not None:
        return True
    state = rf"[\s_-]+(?:{ts_tests._STATES[untreated]})\b"
    words = ts_tests._key_words(flag_key)
    if not words:
        return False
    texts = {title, ts_tests.as_prose(title)}
    others = [set(ts_tests._key_words(key)) for key in context.default.siblings if key != flag_key]
    # The key's words in full, its namespace or not, are the key spelled out,
    # bounded as the key is (`web-flag-permanence-v2` is another key) and
    # followed by nothing but a flag noun and verbs of being before the state.
    # Without the namespace, only when no other key has every one of them
    # (`flag-permanence` beside `web-flag-permanence`).
    whole = {
        r"[\s_-]+".join(map(re.escape, words[i:]))
        for i in (0, 1)
        if i == 0 or (len(words) > 2 and not any(set(words[1:]) <= other for other in others))
    }
    spelled = re.compile(
        rf"{_KEY_START}(?:{'|'.join(sorted(whole, key=len, reverse=True))}){_KEY_END}"
        rf"(?:[\s_-]+{_FLAG_NOUNS})?{_BEING}{state}",
        re.IGNORECASE,
    )
    if any(spelled.search(text) for text in texts):
        return True
    # A shorter run of the key's words names it only as a flag: a flag noun
    # right after it ("when the permanence flag is off"). Alone, the word may
    # be a permission or a plan's ("when export is disabled for viewers").
    shared = set().union(*others)
    distinctive = {
        w for w in words[1:] if len(w) > 1 and not w.isdigit() and not ts_tests.shares_a_word(w, shared)
    } - ts_tests._NOT_QUALIFIERS
    runs = {
        r"[\s_-]+".join(map(re.escape, words[i:j]))
        for i in range(len(words)) for j in range(i + 1, len(words) + 1)
        if distinctive & set(words[i:j])
    }
    if not runs:
        return False
    run = "|".join(sorted(runs, key=len, reverse=True))
    pattern = re.compile(
        rf"{_KEY_START}(?:{run})[\s_-]+{_FLAG_NOUNS}{_KEY_END}{_BEING}{state}", re.IGNORECASE
    )
    return any(pattern.search(text) for text in texts)


def _loosely_names_this_flag_off(
    title: str, group: Node, root: Node, context: _Context, state: str | None = None
) -> bool:
    """Whether ``title`` says a flag is off in words that may be this flag's
    but are not only its key's, in a group that sets this flag and no other
    (:func:`_keys_set_directly`), for a test deleted on its title alone and
    listed apart (:class:`TitleOnlyTest`).

    The subject is one of:

    * a run of the key's words holding one no other key THIS FILE names has
      (``when analytics is off``), a flag noun after it or not, when the file
      has no computed key (``{ [FLAG]: true }`` names a key it does not
      spell);
    * a bare ``the flag`` / ``the gate`` / ``the feature`` / ``the feature
      flag`` / ``its flag`` (or the noun alone after a conjunction, ``when
      flag off``) with no word between the article and the noun, and no word
      of another key's (but a generic one or one this key has too) where
      the subject can reach it: anywhere in the title for ``its``/``this``/
      ``that flag``, which point back past a comma ("hides the beta banner,
      when its flag is off" is about the banner's flag); in the clause saying
      it is off for ``the flag``.

    A UI noun ("the archive toggle off") is never the subject, nor a
    qualified one ("the beta flag"). Between the subject and the state only
    verbs of being may stand. ``state`` is the literal whose words the title
    must say, the removed one (``context.untreated``) unless given:
    :func:`kept_subject_titles` asks the same of the KEPT state.
    """
    if ts_tests.hedged(title):
        return False
    flag_key = context.flag_key
    if _keys_set_directly(group, root, context) != {flag_key} or _sets_an_unread_key(group, root, context):
        return False
    state = rf"[\s_-]+(?:{ts_tests._STATES[state or context.untreated]})\b"
    words = ts_tests._key_words(flag_key)
    siblings = [key for key in context.default.siblings if key != flag_key]
    texts = {title, ts_tests.as_prose(title)}
    source = context.data.decode("utf-8")
    named = [key for key in siblings if re.search(rf"{_KEY_START}{re.escape(key)}{_KEY_END}", source)]
    # Each other key's words but generic ones: a title holding all of them
    # names that key. Not a twin whose words are this key's own, generic ones
    # aside (`flag-triggers` beside `web-flag-triggers`): no title can name
    # one and not the other, so it points away from this key no more than to
    # it, and the group sets this key alone.
    def meaningful(key: str) -> set[str]:
        return {w for w in ts_tests._key_words(key) if len(w) > 1 and not w.isdigit()} - _GENERIC_KEY_WORDS

    own = meaningful(flag_key)
    spelled_out = [words_of for key in siblings if (words_of := meaningful(key)) and words_of != own]
    if words and not _computed_key(root, context.data):
        taken = {w for key in named for w in ts_tests._key_words(key)}
        distinctive = {
            w for w in words[1:] if len(w) > 1 and not w.isdigit() and not ts_tests.shares_a_word(w, taken)
        } - ts_tests._NOT_QUALIFIERS
        runs = {
            r"[\s_-]+".join(map(re.escape, words[i:j]))
            for i in range(len(words)) for j in range(i + 1, len(words) + 1)
            if distinctive & set(words[i:j])
        }
        if runs:
            run = "|".join(sorted(runs, key=len, reverse=True))
            pattern = re.compile(
                rf"{_KEY_START}(?:{run})(?:[\s_-]+{_FLAG_NOUNS})?{_KEY_END}{_BEING}{state}", re.IGNORECASE
            )
            # A run holding another key's every word is that key spelled out
            # ("the audit log flag" beside `web-audit-log`), whatever the file
            # names.
            for text in texts:
                for match in pattern.finditer(text):
                    said = {w.lower() for w in re.findall(r"[A-Za-z0-9]+", match.group(0))}
                    if not any(other <= said for other in spelled_out):
                        return True
    bare = re.compile(rf"{_BARE_LEADS}{_BARE_NOUNS}\b{_BEING}{state}", re.IGNORECASE)
    # "Its", "this" and "that" point back to whatever the title named, past a
    # comma or an "and" as readily, so the whole title is read; "the flag" is
    # its own clause's subject.
    scopes = [
        text if _POINTS_BACK.match(match.group(0)) else _clause(text, match)
        for text in texts for match in bare.finditer(text)
    ]
    if not scopes:
        return False
    # A scope holding another key's every word is about that key, though this
    # key has those words too ("hides the audit log when its flag is off"
    # beside `web-audit-log`, for `web-audit-log-export`).
    if any(
        other <= {w.lower() for w in re.findall(r"[A-Za-z0-9]+", scope)}
        for scope in scopes for other in spelled_out
    ):
        return False
    # Every word of every other key counts, its first one too, in a plural or
    # other ending ("banners" for `web-beta-banner`), except a generic one and
    # one this key has as well. A generic word of the title is no other key's
    # either: the subject's own "gate" is not `plan-gated-…`'s "gated".
    others = {
        w for key in siblings for w in ts_tests._key_words(key) if len(w) > 1 and not w.isdigit()
    } - _GENERIC_KEY_WORDS - set(words)
    return not any(
        _inflects(said, other)
        for scope in scopes for said in map(str.lower, re.findall(r"[A-Za-z0-9]+", scope))
        if said not in _GENERIC_KEY_WORDS
        for other in others
    )


def _inflects(word: str, other: str) -> bool:
    """Whether ``word`` is ``other`` or ``other`` with an ending
    ("banners", "checklists", "navs"); a word of four letters or more may
    also be ``other``'s beginning."""
    if word == other or (len(other) >= 4 and word.startswith(other)) or (len(word) >= 4 and other.startswith(word)):
        return True
    # A short word takes only a plural ("navs", "faqs", "boxes").
    return word in (other + "s", other + "es")


def _sets_an_unread_key(group: Node, root: Node, context: _Context) -> bool:
    """Whether the code of ``group``, or a same-file helper it calls, may set
    a flag whose key this cannot read: a computed key (``{ [AUDIT_LOG_FLAG]:
    true }``), or a call handing a name or member and then a boolean
    (``setFlag(AUDIT_LOG_FLAG, true)``). A name the file declares holding
    this flag's key is read. :func:`_keys_set_directly` sees literal keys
    only, so a group setting another flag through a constant would pass for
    one setting this flag alone."""
    data = context.data
    own = _names_holding(root, data, context.flag_key)

    def unread(node: Node) -> bool:
        if node.type == "computed_property_name":
            inner = node.named_children
            return not (
                len(inner) == 1
                and (inner[0].type == "string" or (inner[0].type == "identifier" and _text(inner[0], data) in own))
            )
        if node.type == "arguments":
            args = node.named_children
            return any(
                a.type in ("identifier", "member_expression")
                and b.type in ("true", "false")
                and _text(a, data) not in own
                for a, b in zip(args, args[1:])
            )
        return False

    calls = [n for n in _walk(group) if n.type == "call_expression"]
    nodes = list(_walk(group))
    for helper in _helper_closure(calls, context.file, set()) or []:
        nodes.extend(_walk(helper))
    return any(unread(node) for node in nodes)


def _names_holding(root: Node, data: bytes, flag_key: str) -> set[str]:
    """The names the file declares holding ``flag_key`` as a plain string
    (``const FLAG = 'web-flag-triggers'``)."""
    names: set[str] = set()
    for node in _walk(root):
        if node.type == "variable_declarator":
            name, value = node.child_by_field_name("name"), node.child_by_field_name("value")
            if name is not None and value is not None and name.type == "identifier" and value.type == "string":
                fragments = value.named_children
                if len(fragments) == 1 and _text(fragments[0], data) == flag_key:
                    names.add(_text(name, data))
    return names


#: What a bare noun may follow when no article does: a title's start, a
#: conjunction or preposition, or punctuation ("… when flag off").
_BARE_LEADS = (
    r"(?:\b(?:the|its|this|that)[\s_]+"
    r"|(?:^|\b(?:when|while|whilst|if|with|without|once|until|unless|and|but|as|because|for)[\s_]+|[,(;:]\s*))"
)

#: A bare subject that points back to something the title named.
_POINTS_BACK = re.compile(r"(?:its|this|that)\b", re.IGNORECASE)

#: Words of a key that name no flag in particular: a namespace, a subject or
#: a state. Every other word of every other key may be what a bare subject is.
_GENERIC_KEY_WORDS = frozenset(
    {"web", "app", "flag", "flags", "feature", "features", "toggle", "toggles", "gate", "gates",
     "enable", "enabled", "disable", "disabled", "on", "off", "is", "the", "true", "false"}
)

#: What ends a title's clause.
_CLAUSE_BREAK = re.compile(r"[,;]|\s(?:and|but)\s", re.IGNORECASE)


def _clause(text: str, match: re.Match[str]) -> str:
    """The clause of ``text`` holding ``match``: from the break before it to
    the break after it (:data:`_CLAUSE_BREAK`)."""
    start = max((m.end() for m in _CLAUSE_BREAK.finditer(text, 0, match.start())), default=0)
    after = _CLAUSE_BREAK.search(text, match.end())
    return text[start : after.start() if after else len(text)]


def _computed_key(root: Node, data: bytes) -> bool:
    """Whether an object, pattern or member of the file has a computed key
    that is not a plain string (``[FLAG]``, ``["web-" + "x"]``)."""
    for node in _walk(root):
        if node.type == "computed_property_name":
            inner = node.named_children
            if not (len(inner) == 1 and inner[0].type == "string"):
                return True
    return False


#: What may sit between the key's words and the state.
_FLAG_NOUNS = r"(?:feature[\s_-]+flag|flag|toggle|gate)"
#: The bounds of a key, or of its words, in a title: `\b` fires at a hyphen,
#: so it would let `web-flag-permanence-v2` stand for `web-flag-permanence`.
_KEY_START = r"(?<![A-Za-z0-9_-])"
_KEY_END = r"(?![A-Za-z0-9_-])"


def _words_of(flag_key: str) -> set[str]:
    """The words of ``flag_key`` that can name it in a title: not its first
    (usually a namespace), nor a subject, state or generic word."""
    words = {w for w in ts_tests._key_words(flag_key)[1:] if len(w) > 1 and not w.isdigit()}
    return words - ts_tests._NOT_QUALIFIERS


def _agrees(parts: list[_Part], kept: dict, data: bytes) -> bool:
    """Whether every assertion of ``parts`` is a query the group's kept-branch
    tests assert the same way: what such a test checks holds on the branch
    that stays, so its title is no sign that it fails."""
    asserting = [
        statement for part in parts for statement in part.statements
        if any(n.type == "call_expression" and _text(n.child_by_field_name("function") or n, data) == "expect"
               for n in _walk(statement))
    ]
    if not asserting:
        return False
    for statement in asserting:
        found = _branch_assertions(statement, data)
        if not found or any(kept.get(key) != sense for _n, sense, key in found):
            return False
    return True


def _named_state_pattern(words: set[str], state: str, *, subjects: bool) -> re.Pattern[str]:
    """A title naming a flag in ``state`` by one of ``words`` ("when analytics
    is off", "the dark flag is off"), or, with ``subjects``, by a subject word
    too ("when the flag is off")."""
    names = sorted(map(re.escape, words))
    subject = "|".join([ts_tests._SUBJECTS, *names] if subjects else names)
    state_words = rf"(?:{ts_tests._STATES[state]})"
    return re.compile(
        rf"\b(?:{subject})\b(?:\W+\w+){{0,2}}?\W+{state_words}\b|\b{state_words}\W+(?:{subject})\b",
        re.IGNORECASE,
    )


def _keys_set_directly(group: Node, root: Node, context: _Context) -> set[str]:
    """The flags, of this one and the ones the run knows of, that the code
    directly in ``group`` sets: by an override, a constant holding one, or a
    helper call pinning this flag, or through a same-file helper it calls
    (``renderWithPermanence()``, its override written outside the group). A
    nested group's code is its own."""
    data = context.data
    keys = (context.flag_key, *context.default.siblings)
    found: set[str] = set()
    nested = [n for n in _walk(group) if n.id != group.id and n.type == "call_expression" and _is_group(n, data)]
    calls: list[Node] = []
    for node in _walk(group):
        if any(_contains(inner, node) for inner in nested):
            continue
        for key in keys:
            if _sets_key(node, data, key):
                found.add(key)
        if node.type == "call_expression":
            calls.append(node)
            if (node.start_byte, node.end_byte) in context.calls:
                found.add(context.flag_key)
    for helper in _helper_closure(calls, context.file, set()) or []:
        if _contains(group, helper):
            continue
        for node in _walk(helper):
            for key in keys:
                if _sets_key(node, data, key):
                    found.add(key)
    return found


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
    cuts: list[tuple[int, int]] = [
        span for span in context.pin_spans
        if statement.start_byte <= span[0] and span[1] <= statement.end_byte
    ]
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
            elif verb in ("get", "find"):
                # `expect(screen.getByRole(…)).toHaveAttribute(…)`: whatever
                # the matcher says, its subject threw unless the element was
                # there, so the statement asserts presence too.
                sense = "present"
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
    def trimmed(cut: list[Node]):
        stranded = _stranded_locals([s for s in order if s not in cut], cut, data)
        if stranded is None:
            return None
        ordered = sorted([*cut, *stranded], key=lambda s: index[s.id])
        return (
            tuple(index[s.id] for s in ordered),
            tuple(_loose(_unpinned_text(s, context), context.flag_key) for s in ordered),
        )

    base = trimmed(cut)
    if base is None:
        return None
    # The setup only the cut part used is an extra: it goes when the trim
    # still holds with it, and never stops one that holds without it.
    setup = _overridden_setup(preamble, parts, context)
    extended = trimmed([*cut, setup]) if setup is not None else None
    return (base[0], len(order), base[1], extended)


def _overridden_setup(preamble: list[Node], parts: list[_Part], context: _Context) -> Node | None:
    """The setup call that only a cut part used: the last statement before
    the test's first render, when the removed-branch part comes right after
    it and the kept-branch part right after that starts by overwriting what
    it set (``mockConfigs([dev, prod])`` … ``unmount()``,
    ``mockConfigs([dev])`` …). Left in, it is dead.

    "Overwriting" is known, never guessed from a shared callee: both
    statements set the whole return of the same mock
    (:func:`_overwritten_mock`). A shallow merge (``setState``), a keyed
    write (``setQueryData``, ``stubEnv``), a queued answer
    (``mockReturnValueOnce``) or a handler list (``server.use``) adds to what
    the first call set, so the call stays.
    """
    if not preamble or len(parts) < 2 or parts[0].value != _REMOVED or parts[1].value != _KEPT:
        return None
    setup, again = preamble[-1], parts[1].statements[0]
    target = _overwritten_mock(setup, context)
    if target is None or target != _overwritten_mock(again, context):
        return None
    # Its arguments run with it: one that may write state the kept part
    # reads (a factory's sequence, a record store) keeps the call.
    return setup if _evaluates_quietly(setup, context) else None


#: Members that replace a mock's whole answer: what one call sets, the next
#: replaces. The ``…Once`` forms queue instead, so they are not here.
_OVERWRITING = frozenset({"mockReturnValue", "mockImplementation", "mockResolvedValue", "mockRejectedValue"})


def _overwritten_mock(statement: Node, context: _Context) -> str | None:
    """What ``statement`` replaces the whole answer of, or ``None``: the
    receiver's text, whitespace out, of a statement that is one call to an
    :data:`_OVERWRITING` member (``vi.mocked(useConfigs).mockReturnValue(…)``),
    or ``helper()`` for a call to a function of the same file declared once
    whose body is one such statement and nothing else, on a receiver that
    reads none of its parameters."""
    data = context.data
    call = _single_call(statement)
    if call is None:
        return None
    callee = call.child_by_field_name("function")
    if callee is None:
        return None
    receiver = _overwrite_receiver(callee, data)
    if receiver is not None:
        return _tokens(receiver, data)
    if callee.type != "identifier" or _text(callee, data) not in context.file.local_functions:
        return None
    name = _text(callee, data)
    helper = _declared_once(statement, name, data)
    if helper is None:
        return None
    body = helper.child_by_field_name("body")
    if body is None:
        return None
    if body.type == "statement_block":
        inner = _plain(body)
        if len(inner) != 1:
            return None
        only = inner[0]
        if only.type == "return_statement":
            returned = _plain(only)
            only = returned[0] if len(returned) == 1 else None
        elif only.type == "expression_statement":
            only = _single_call(only)
        else:
            only = None
    else:
        only = body
    if only is None or only.type != "call_expression":
        return None
    inner_callee = only.child_by_field_name("function")
    receiver = _overwrite_receiver(inner_callee, data) if inner_callee is not None else None
    if receiver is None:
        return None
    parameters = helper.child_by_field_name("parameters") or helper.child_by_field_name("parameter")
    names = {
        _text(n, data) for n in (_walk(parameters) if parameters is not None else [])
        if n.type in ("identifier", "shorthand_property_identifier_pattern")
    }
    if any(n.type == "identifier" and _text(n, data) in names for n in _walk(receiver)):
        return None
    return f"{name}()"


def _tokens(node: Node, data: bytes) -> str:
    """``node`` as its sequence of leaf tokens: whitespace between tokens
    dropped, whitespace inside a string kept."""
    return "\x00".join(_text(leaf, data) for leaf in _walk(node) if not leaf.child_count)


def _evaluates_quietly(statement: Node, context: _Context) -> bool:
    """Whether every argument the setup call ``statement`` evaluates, and,
    through a same-file helper, every argument of the overwriting call in
    it, is quiet (:func:`_quiet`)."""
    data = context.data
    call = _single_call(statement)
    if call is None:
        return False
    callees = [call]
    callee = call.child_by_field_name("function")
    if callee is not None and callee.type == "identifier":
        helper = _declared_once(statement, _text(callee, data), data)
        body = helper.child_by_field_name("body") if helper is not None else None
        if body is None or not _quiet_defaults(helper, context, frozenset()):
            return False
        callees.extend(n for n in _walk(body) if n.type == "call_expression" and _overwrite_receiver(
            n.child_by_field_name("function") or n, data) is not None)
    for each in callees:
        arguments = each.child_by_field_name("arguments")
        if arguments is not None and not all(_quiet(a, context, frozenset()) for a in _plain(arguments)):
            return False
    return True


#: Operators whose evaluation calls nothing of the program's.
_QUIET_OPERATORS = frozenset({"===", "!==", "&&", "||", "??", "!", "typeof"})


def _quiet(value: Node, context: _Context, seen: frozenset[str]) -> bool:
    """Whether evaluating ``value`` writes nothing anything else reads: an
    inert value (:func:`_inert`); an array or object literal, a strict
    comparison, a logical or conditional expression of quiet parts; a call
    to a name the customer declared side-effect free; or a call to a
    function of the same file, declared once, whose body only returns a
    quiet value. A factory from another file may count a sequence or fill a
    store, so it is quiet only when declared."""
    data = context.data
    if _inert(value, data):
        return True
    kind = value.type
    if kind in ("parenthesized_expression", "as_expression", "satisfies_expression", "non_null_expression"):
        return bool(value.named_children) and _quiet(value.named_children[0], context, seen)
    if kind == "spread_element":
        # Spreading runs an iterator (`[...it]`) or getters (`{...obj}`):
        # only a literal, or a const of the file bound to one, is known not to.
        operand = value.named_children[0] if value.named_children else None
        if operand is not None and operand.type == "identifier":
            operand = _const_literal(value, _text(operand, data), data)
        return operand is not None and operand.type in ("array", "object") and _quiet(operand, context, seen)
    if kind == "array":
        return all(_quiet(c, context, seen) for c in value.named_children if c.type != "comment")
    if kind == "object":
        for member in value.named_children:
            if member.type == "pair":
                key = member.child_by_field_name("key")
                if key is not None and key.type == "computed_property_name":
                    return False
                if not _quiet(member.child_by_field_name("value"), context, seen):
                    return False
            elif member.type == "spread_element":
                if not _quiet(member, context, seen):
                    return False
            elif member.type not in ("shorthand_property_identifier", "method_definition", "comment"):
                return False
        return True
    if kind == "unary_expression" and value.child_by_field_name("operator") is not None and _text(
        value.child_by_field_name("operator"), data
    ) == "-":
        return all(c.type == "number" for c in value.named_children)
    if kind in ("binary_expression", "unary_expression"):
        operator = value.child_by_field_name("operator")
        return (
            operator is not None
            and _text(operator, data) in _QUIET_OPERATORS
            and all(_quiet(c, context, seen) for c in value.named_children)
        )
    if kind == "ternary_expression":
        return all(_quiet(c, context, seen) for c in value.named_children)
    if kind != "call_expression":
        return False
    callee = value.child_by_field_name("function")
    arguments = value.child_by_field_name("arguments")
    if callee is None or arguments is None or arguments.type != "arguments":
        return False
    if not all(_quiet(a, context, seen) for a in _plain(arguments)):
        return False
    name = re.sub(r"\s", "", _text(callee, data))
    # A name the file binds itself is judged by what it binds, whatever a
    # declared name elsewhere would allow.
    own = (
        callee.type == "identifier"
        and name in context.file.declared
        and name not in context.file.imported
        and name not in _GLOBALS
    )
    if not own and (name in _INERT_CALLS or name in inert_calls.declared()):
        return True
    if not own or name in seen:
        return False
    helper = _declared_once(value, name, data)
    body = helper.child_by_field_name("body") if helper is not None else None
    if body is None or helper.type not in ("arrow_function", "function_expression", "function",
                                            "function_declaration"):
        return False
    if not _quiet_defaults(helper, context, seen | {name}):
        return False
    if body.type == "statement_block":
        inner = _plain(body)
        if len(inner) != 1 or inner[0].type != "return_statement" or len(_plain(inner[0])) != 1:
            return False
        body = _plain(inner[0])[0]
    return _quiet(body, context, seen | {name})


def _quiet_defaults(function: Node, context: _Context, seen: frozenset[str]) -> bool:
    """Whether every default of ``function``'s parameters, destructured ones
    included, is quiet: a default runs at call time (``id = ++n``)."""
    parameters = function.child_by_field_name("parameters") or function.child_by_field_name("parameter")
    if parameters is None:
        return True
    for node in _walk(parameters):
        default = None
        if node.type in ("required_parameter", "optional_parameter"):
            default = node.child_by_field_name("value")
        elif node.type in ("assignment_pattern", "object_assignment_pattern"):
            default = node.child_by_field_name("right")
        if default is not None and not _quiet(default, context, seen):
            return False
    return True


def _const_literal(anywhere: Node, name: str, data: bytes) -> Node | None:
    """The array or object literal ``name`` is bound to, when the file binds
    it once, by ``const``, and never assigns it."""
    root = _root(anywhere)
    found = [
        n for n in _walk(root)
        if n.type == "variable_declarator"
        and (label := n.child_by_field_name("name")) is not None
        and label.type == "identifier"
        and _text(label, data) == name
    ]
    if len(found) != 1 or not _is_const(found[0], data) or _assigned(root, name, data):
        return None
    value = found[0].child_by_field_name("value")
    return value if value is not None and value.type in ("array", "object") else None


def _root(node: Node) -> Node:
    while node.parent is not None:
        node = node.parent
    return node


def _is_const(declarator: Node, data: bytes) -> bool:
    parent = declarator.parent
    return (
        parent is not None
        and parent.type == "lexical_declaration"
        and parent.child_count > 0
        and _text(parent.children[0], data) == "const"
    )


def _assigned(root: Node, name: str, data: bytes) -> bool:
    """Whether the file assigns ``name`` anywhere: ``=``, ``+=``, ``++``, a
    destructuring target (``({ name } = o)``, ``[name] = a``,
    ``({ x: name } = o)``) or a ``for (name of …)`` / ``for (name in …)``."""
    for node in _walk(root):
        target = None
        if node.type in ("assignment_expression", "augmented_assignment_expression", "for_in_statement"):
            target = node.child_by_field_name("left")
        elif node.type == "update_expression":
            target = node.child_by_field_name("argument")
        if target is None:
            continue
        if node.type == "for_in_statement" and node.child_by_field_name("kind") is not None:
            continue  # `for (const x of …)` declares a new binding.
        for inner in _walk(target):
            if inner.type in ("identifier", "shorthand_property_identifier_pattern") and _text(inner, data) == name:
                parent = inner.parent
                # `{ name: x }` targets `x`; `name` there is only the key.
                if parent is not None and parent.type == "pair_pattern" and parent.child_by_field_name("key") == inner:
                    continue
                return True
    return False


def _single_call(statement: Node) -> Node | None:
    """The call an expression statement is, and nothing else; ``None`` otherwise."""
    if statement.type != "expression_statement" or len(_plain(statement)) != 1:
        return None
    call = _plain(statement)[0]
    return call if call.type == "call_expression" else None


def _overwrite_receiver(callee: Node, data: bytes) -> Node | None:
    """The object of ``callee`` when it is ``<object>.<an overwriting member>``."""
    if callee.type != "member_expression":
        return None
    member = callee.child_by_field_name("property")
    if member is None or _text(member, data) not in _OVERWRITING:
        return None
    return callee.child_by_field_name("object")


def _declared_once(anywhere: Node, name: str, data: bytes) -> Node | None:
    """The function ``name`` is declared as, when the file declares that name
    exactly once (a ``function``, or a ``const`` bound to one) and never
    assigns it."""
    root = _root(anywhere)
    found = []
    for node in _walk(root):
        if node.type in ("function_declaration", "generator_function_declaration"):
            label = node.child_by_field_name("name")
            if label is not None and _text(label, data) == name:
                found.append(node)
        elif node.type == "variable_declarator":
            label = node.child_by_field_name("name")
            if label is not None and label.type == "identifier" and _text(label, data) == name:
                value = node.child_by_field_name("value")
                function = value is not None and value.type in ("arrow_function", "function_expression", "function")
                found.append(value if function and _is_const(node, data) else node)
    if len(found) != 1 or found[0].type == "variable_declarator" or _assigned(root, name, data):
        return None
    return found[0]


#: Calls whose result a test binds without anything else depending on the
#: call having run: a mock function, a user-event session.
_INERT_CALLS = frozenset({"vi.fn", "jest.fn", "userEvent.setup"})


def _stranded_locals(remaining: list[Node], cut: list[Node], data: bytes) -> list[Node] | None:
    """The declarations among ``remaining`` (a test body's statements the cut
    leaves) that only the cut statements read: they go with the cut, or the
    unused local fails lint. ``None`` when one cannot go: its initializer
    may do something the kept code depends on (``vi.spyOn(…)``), or it
    declares a name something kept still reads beside one nothing does.
    A local nothing read before the cut either is the file's own business.
    """
    gone = list(cut)
    while True:
        left = [s for s in remaining if s not in gone]
        found = None
        for statement in left:
            names = _declares(statement, data)
            if not names or statement.type not in ("lexical_declaration", "variable_declaration"):
                continue
            others = [o for o in left if o != statement]
            unread = {n for n in names if not _reads(others, n, data)}
            if not unread or not any(_reads(gone, n, data) for n in unread):
                continue
            if unread != names or not all(_inert(d.child_by_field_name("value"), data) for d in _declarators(statement)):
                return None
            found = statement
            break
        if found is None:
            return [s for s in gone if s not in cut]
        gone.append(found)


def _declarators(statement: Node) -> list[Node]:
    return [c for c in statement.named_children if c.type == "variable_declarator"]


def _reads(scopes: list[Node], name: str, data: bytes) -> bool:
    """Whether ``scopes`` mention ``name`` anywhere but as a declared name."""
    for scope in scopes:
        for node in _walk(scope):
            if node.type in ("identifier", "shorthand_property_identifier") and _text(node, data) == name:
                parent = node.parent
                if parent is not None and parent.type == "variable_declarator" and parent.child_by_field_name("name") == node:
                    continue
                return True
    return False


def _inert(value: Node | None, data: bytes) -> bool:
    """Whether evaluating ``value`` does nothing anything else could see."""
    if value is None:
        return True
    kind = value.type
    if kind in ("arrow_function", "function_expression", "function", "string", "number", "true", "false",
                "null", "undefined", "identifier", "regex"):
        return True
    if kind == "template_string":
        return not any(c.type == "template_substitution" for c in value.named_children)
    if kind in ("parenthesized_expression", "as_expression", "satisfies_expression", "non_null_expression"):
        return bool(value.named_children) and _inert(value.named_children[0], data)
    if kind == "array":
        return all(_inert(c, data) for c in value.named_children)
    if kind == "object":
        for member in value.named_children:
            if member.type == "pair":
                if not _inert(member.child_by_field_name("value"), data):
                    return False
            elif member.type not in ("shorthand_property_identifier", "method_definition", "comment"):
                return False
        return True
    if kind == "call_expression":
        callee = value.child_by_field_name("function")
        arguments = value.child_by_field_name("arguments")
        return (
            callee is not None
            and re.sub(r"\s", "", _text(callee, data)) in _INERT_CALLS
            and (arguments is None or all(_inert(c, data) for c in arguments.named_children))
        )
    return False


def _unpinned_text(statement: Node, context: _Context) -> str:
    """``statement``'s text without the arguments through which a helper
    call pins the flag (:func:`_pin_spans`), which the run takes out."""
    raw = context.data[statement.start_byte : statement.end_byte]
    base = statement.start_byte
    inside = [s for s in context.pin_spans if base <= s[0] and s[1] <= statement.end_byte]
    for start, end in sorted(_outermost(inside), reverse=True):
        raw = raw[: start - base] + raw[end - base :]
    return raw.decode("utf-8")


def _observes(statement: Node, context: _Context) -> bool:
    """A statement that renders with Testing Library's own ``render``, waits,
    queries, asserts or unmounts, and calls nothing else. A same-file helper
    called inside the render's own arguments (a wrapper factory), or one that
    renders in its place, may only declare and return."""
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
            if any(r.id == node.id for r in _render_calls(statement, context)) and _declares_only(
                name, node, context
            ):
                # A same-file render helper that only declares and returns.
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
