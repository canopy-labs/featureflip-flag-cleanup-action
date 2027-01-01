"""Which value of the flag each example of a Ruby spec may run with.

A spec sets the flag in more places than its ``before`` hooks: in a ``begin`` or an ``if``, a
helper method, a ``let!``, an ``around``, a hook with a filter, a shared context. :class:`Reach`
does not decide what such a write does. It asks two questions of every example, and answers yes
when it cannot tell:

* :meth:`Reach.may_keep`: may it run with the KEPT value? Then it may pass after the removal,
  and nothing holding it is deleted.
* :meth:`Reach.may_lose`: may it run with the REMOVED value? Then it may fail after the
  removal, and the pull request lists it when it is still there.

A write is CERTAIN when it runs whenever the example does: not under a condition, in a hook
with a filter, after an ``around`` has run the example, or in a lazy ``let``.
The last certain write to run overrules the ones before it: every ``before(:all)`` runs first,
then every ``around``, then every ``before(:each)``, and an outer hook before an inner one.

Which ``let``, ``subject`` or method a call means is decided by the example that is running, not
by where the call is written: the nearest definition from the example's own group outwards.
The kept value set in an example
overrules a hook only when nothing but setup comes before it. A write that only puts the flag
back counts for neither: one in an ``ensure`` or an after-hook, or with nothing but writes
after it.

A line in a group that calls something unknown (``it_behaves_like``, ``its``, a macro) may
define examples, so it counts as one.
"""

from __future__ import annotations

import re
from bisect import bisect_left
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from functools import cached_property

from tree_sitter import Node

from flag_cleanup import ruby_made_tests
from flag_cleanup.tree_walk import preorder
from flag_cleanup.unused import _walk

EXAMPLES = frozenset(
    {"it", "specify", "example", "scenario", "test", "fit", "fspecify", "fexample", "xit", "xspecify", "xexample"}
)
_SHARED = frozenset({"shared_examples", "shared_context", "shared_examples_for"})
GROUPS = _SHARED | {"context", "describe", "feature", "fcontext", "fdescribe", "xcontext", "xdescribe"}
#: Calls that run shared examples in a group of their own, which their block adds to.
_NESTED = frozenset({"it_behaves_like", "it_should_behave_like"})
#: Calls in a group that define examples, though not in a way the rest of the run reads.
_RUNNERS = _NESTED | {"include_examples", "its", "focus", "should"}
#: Calls that take shared code straight into the group they are in.
_TAKES_IN = frozenset({"include_context", "include_examples"})
#: What a call of the group's ``subject`` can look like.
_SUBJECT_WORDS = ("is_expected", "should", "should_not", "its")
_BEFORE = frozenset({"before", "setup", "prepend_before", "append_before", "background"})
_AFTER = frozenset({"after", "teardown", "prepend_after", "append_after"})
_HOOKS = _BEFORE | _AFTER
_LETS = frozenset({"let", "let!", "subject", "subject!"})
#: Calls in a group that define no example.
_PLAIN = EXAMPLES | GROUPS | _BEFORE | _AFTER | _LETS | {
    "around", "include", "extend", "prepend", "include_context", "require", "require_relative",
    "attr_accessor", "attr_reader", "attr_writer", "private", "public", "protected", "define_method", "raise", "puts",
}
#: What a hook may be handed and still run for every example.
_ONCE = frozenset({":all", ":context", ":suite"})
_EVERY = _ONCE | {":each", ":example"}
_WORDS = ("string", "simple_symbol", "hash_key_symbol")
_CONDITIONS = frozenset({
    "if", "unless", "elsif", "else", "if_modifier", "unless_modifier", "case", "when", "case_match", "in_clause", "while",
    "until", "while_modifier", "until_modifier", "for", "rescue", "rescue_modifier", "conditional", "binary",
})
_BRANCHES = frozenset({"if", "unless", "elsif", "conditional", "case", "case_match"})
_BODIES = frozenset({"body_statement", "block_body", "begin", "then", "else", "do_block", "block", "ensure", "program"})
#: The nodes that define, call or hold something.
_TOLD = _BODIES | {"call", "identifier", "method", "singleton_method", "class"}
_WRITE = re.compile(r"(?:enable|disable)(?:_\w+)?")
_ASSERTS = re.compile(r"(?:expect|assert|refute|should)")
#: Calls that prepare an example and look at nothing.
_PREPARES = re.compile(
    r"(?:create(?:!|_\w+)?|build(?:_stubbed|_list|_pair)?|insert\w*|new|sign_(?:in|up)\w*|log_?in\w*|travel\w*|freeze_time"
    r"|allow\w*|stub\w*|mock\w*|seed\w*|set_?up\w*|authenticate\w*|double|\w+_double|spy|[Ff]abricate|attributes_for"
    r"|(?:enable|disable)(?:_\w+)?)"
)

_LITERALS = frozenset({"nil", "true", "false", "integer", "float", "string", "simple_symbol"})

#: When a write runs, later ones last: before every hook that runs for each example, in one of
#: those, or in the example; by the depth of the hook's group, and
#: by the place of the hook in it.
Rank = tuple[float, ...]
_ONCE_PHASE, _AROUND_PHASE, _EACH_PHASE = 0, 1, 2
_IN_EXAMPLE: Rank = (3, 0, 0)
#: The examples something runs for, by id, and whether it does for sure.
_For = dict[int, bool]


@dataclass(frozen=True)
class _Held:
    """Where a piece of code sits: what it runs in, and whether it always runs there."""

    kind: str  #: ``example``, ``before``, ``after``, ``around``, ``let!``, ``helper``, ``macro`` or ``group``
    node: Node | None
    certain: bool
    ensure: bool


@dataclass(frozen=True)
class _Effect:
    kept: bool
    certain: bool
    rank: Rank
    #: The group whose hook makes it, or ``None`` for the example itself.
    group: Node | None
    #: Whether it runs when ``rank`` says, if it runs.
    placed: bool = True
    #: Whether no block, lambda or method in the test or hook holds it, which may never run.
    plain: bool = True
    #: The line in the test or hook that makes it.
    at: Node | None = None


class Reach:
    """``writes`` are the statements that set the flag, each with whether to the kept value.

    ``judged`` asks about the tests a class makes under names put together at run time
    (:mod:`flag_cleanup.ruby_made_tests`): each definition that may make one is an example then,
    and since the flag is refused for one, two more things count. Of writes in one straight line
    the last does, and a ``def setup`` runs for a class built on its own only where that class does
    not have another, or calls ``super`` in it. ``runs_in``, a class: the tests of the classes it
    is built on are asked about as it runs them, with its hooks and helpers."""

    def __init__(
        self, root: Node, writes: Iterable[tuple[Node, bool]], judged: bool = False, runs_in: Node | None = None
    ) -> None:
        self._root = root
        self._runs_in = runs_in
        self._judged = judged
        self._makes = ruby_made_tests.may_make_test if judged else ruby_made_tests.makes_test
        writes = list(writes)
        nodes = [n for n in preorder(root) if n.type in _TOLD]
        calls = [n for n in nodes if n.type == "call"]
        with_block = [(n, name) for n in calls if (name := _callee(n)) is not None]
        methods = [n for n in nodes if n.type in ("method", "singleton_method")]
        self._shared = [n for n, name in with_block if name in _SHARED]
        examples = [n for n, name in with_block if name in EXAMPLES] + [n for n in [*methods, *calls] if self._makes_test(n)]
        #: The lines in a group that may define an example.
        self._maybe: dict[int, Node] = {}
        if writes:
            known = sorted([n.start_byte for n in examples] + [n.start_byte for n, name in with_block if name in GROUPS])
            for body in nodes:  # An outer one comes first, and holds what is in its block.
                if body.type in _BODIES:
                    self._find_unknown(body, known)
        self.examples = sorted([*examples, *self._maybe.values()], key=lambda n: n.start_byte)
        self._starts = [e.start_byte for e in self.examples]
        self.effects: dict[int, list[_Effect]] = {e.id: [] for e in self.examples}
        self._classes = {_text(n.child_by_field_name("name")): n for n in nodes if n.type == "class"}
        #: The ``def setup`` of each class.
        self._setups = {
            g.id: m for m in methods
            if m.type == "method" and _helper_name(m) == "setup" and (g := _group_of(m)) is not None
        }
        #: The groups each example runs in, its own first.
        self._groups = {e.id: self._groups_of(e) for e in self.examples}
        #: The examples of each group.
        self._under: dict[int, list[Node]] = {}
        for example in self.examples:
            for group in self._groups[example.id]:
                self._under.setdefault(group.id, []).append(example)
        self._helpers: dict[str, list[Node]] = {}
        for node in sorted([*methods, *(n for n, name in with_block if name in _LETS)], key=lambda n: n.start_byte):
            self._helpers.setdefault(_helper_name(node) or "", []).append(node)
        #: Where the file calls each of them.
        self._calls: dict[str, list[Node]] = {name: [] for name in [*self._helpers, "subject", *_SUBJECT_WORDS]}
        for node in nodes:
            if node.type == "identifier" and (held := self._calls.get(_text(node))) is not None and not _is_name(node):
                held.append(node)
        for call in calls:  # `setup :sign_in`
            for symbol in _named_hooks(call):
                if (held := self._calls.get(_word(symbol))) is not None:
                    held.append(symbol)
        #: The same by the group each is in, ``None`` for one no example runs in.
        self._calls_in: dict[str, dict[int | None, list[Node]]] = {}
        #: What :meth:`_beyond` and :meth:`_through_shared` have answered.
        self._next: dict[tuple[int, frozenset[int]], list[Node]] = {}
        self._reached: dict[tuple[int | None, frozenset[int]], set[int]] = {}
        #: Where a hook may ask for a ``let``, by its name.
        self._asked: dict[str, list[Node]] = {}
        #: What :meth:`_serves` has answered.
        self._served: dict[tuple[int, str], _For] = {}
        #: What :meth:`_each_line` has answered.
        self._plain: dict[tuple[str, str], bool] = {}
        #: The writes of the removed value a hook, a ``let`` or a helper makes.
        self.shared: list[Node] = []
        #: Every write of the removed value.
        self.removed: list[Node] = [statement for statement, kept in writes if not kept]
        for statement, kept in writes:
            self._spread(statement, kept)

    def may_keep(self, test: Node) -> bool:
        """Whether an example in ``test`` may run with the kept value. One without an example
        the code shows may."""
        found = self._in(test)
        return not found or any(self._may(e, True) for e in found)

    def may_lose(self, test: Node, plain: bool = False) -> bool:
        """Whether an example in ``test`` may run with the removed value. ``plain``: a line that
        sets the kept value overrules one before it only outside of any inner block."""
        return any(self._may(e, False, plain) for e in self._in(test))

    def ends_lost(self, test: Node) -> bool:
        """Whether an example in ``test`` may be given the removed value by a line that none
        setting the kept value comes after, however that one is held."""
        for example in self._in(test):
            effects = self.effects[example.id]
            kept = [e for e in effects if e.kept and e.placed]
            for lost in effects:
                if not lost.kept and not (
                    lost.placed and any(k.rank > lost.rank and not either_or(lost.at, k.at) for k in kept)
                ):
                    return True
        return False

    def sets_itself(self, test: Node) -> bool:
        """Whether an example in ``test`` sets the removed value in its own code, or by a call there."""
        return any(not e.kept and e.group is None for example in self._in(test) for e in self.effects[example.id])

    def names_itself(self, example: Node) -> bool:
        """Whether ``example`` is one for sure, or a line that has a title to list it by."""
        return example.id not in self._maybe or _name(example) in _RUNNERS or _titled(example)

    def group_of(self, example: Node) -> Node | None:
        """The group whose hook gives ``example`` the removed value, else the one it is in."""
        held = [e for e in self.effects[example.id] if not e.kept and e.group is not None]
        return max(held, key=lambda e: e.rank).group if held else _group_of(example)

    def _in(self, test: Node) -> list[Node]:
        first, last = bisect_left(self._starts, test.start_byte), bisect_left(self._starts, test.end_byte)
        return [e for e in self.examples[first:last] if _within(e, test)]

    def _may(self, example: Node, kept: bool, plain: bool = False) -> bool:
        effects = self.effects[example.id]
        against = max((e.rank for e in effects if e.kept != kept and e.certain and (e.plain or not plain)), default=None)
        if kept and against is None and (example.id not in self._maybe or _name(example) in _RUNNERS):
            return True  # Nothing says the removed value always holds.
        return any(e.kept == kept and (against is None or not e.placed or e.rank >= against) for e in effects)

    def _find_unknown(self, body: Node, known: list[int]) -> None:
        """Notes the lines of ``body`` that call something unknown, if it is a group's. ``known``
        is where the examples and groups start."""
        group: Node | None = None
        for node in body.named_children:
            name = _name(node)
            if name is None or name in _PLAIN:
                continue
            block = node.child_by_field_name("block") if node.type == "call" else None
            if block is not None and name not in _RUNNERS and bisect_left(known, block.start_byte) < bisect_left(known, block.end_byte):
                continue
            if group is None:
                group = _group_of(node)
                if group is None or self._held(node).kind != "group":
                    return
            if group.type == "call" or block is not None and _titled(node):
                self._maybe[node.id] = node

    def _spread(self, statement: Node, kept: bool) -> None:
        """Record what ``statement`` does to each example it, or a call that leads to it, runs for."""
        #: Each helper followed, by the name it was called by, and for which examples.
        followed: dict[tuple[int, str, bool], _For] = {}
        # Beside each place: the examples it may run for (``None`` for any), whether the write
        # surely runs, whether it is undone when the call returns, whether it is what undoes one,
        # whether a ``let`` makes it, which runs once for an example, wherever it is called first,
        # and whether it is in no inner block.
        todo: list[tuple[Node, _For | None, bool, bool, bool, bool, bool]] = [(statement, None, True, False, False, False, True)]
        while todo:
            node, able, certain, scoped, undoes, single, plain = todo.pop()
            held = self._held(node)
            plain = plain and not (self._judged and _in_a_block(node, held.node))
            certain = certain and held.certain
            undoes = undoes or held.ensure
            if held.kind == "after" or undoes and held.kind not in ("example", "helper"):
                continue
            if held.kind in ("example", "around", "helper", "macro"):
                own, before, after = _beside(node, held.node)
                more = any(not self._only_writes(s) for s in after)
                if undoes and not more and held.kind == "example":
                    continue
                if held.kind != "helper" and not more and self._resets(node, own, statement) and any(
                    not self._only_writes(s) for s in before
                ):
                    continue
                # What ran before a kept write may be about the removed value, and a removed
                # write nothing looks at says nothing of what ran before it.
                looks = kept or all(self._prepares(s) for s in after)
                if undoes or scoped and more or looks and any(not self._prepares(s) for s in before):
                    certain = False
            if held.kind in ("example", "macro"):
                if able is None or held.node.id in able:
                    sure = certain and (able is None or able[held.node.id])
                    rank = (*_IN_EXAMPLE, node.start_byte) if self._judged else _IN_EXAMPLE
                    self.effects[held.node.id].append(_Effect(kept, sure, rank, None, plain=plain, at=node))
                if held.kind == "example":
                    continue
            if not kept and not undoes and statement not in self.shared:
                self.shared.append(statement)
            single = single or held.kind == "let!" or held.kind == "helper" and _callee(held.node) in _LETS
            if held.kind == "let!" and any(self._elsewhere(n, held.node) for n in _names(held.node)):
                certain = False
            if held.kind == "helper":
                scoped = any(n.type == "yield" for n in _walk(held.node))
                for name in _names(held.node):
                    seen = followed.setdefault((held.node.id, name, undoes), {})
                    new = {
                        e: certain and sure and (able is None or able[e])
                        for e, sure in self._serves(held.node, name).items() if able is None or e in able
                    }
                    new = {e: sure for e, sure in new.items() if e not in seen or sure and not seen[e]}
                    seen.update(new)
                    remembered = _callee(held.node) in _LETS
                    for call in self._calls_for(held.node, name, new) if new else ():
                        first = not (remembered and self._elsewhere(name, call))
                        todo.append((call, new, certain and first, scoped, undoes, single, plain))
                continue
            hook = held.node if held.node is not None else node
            maker = _method_around(hook) if held.kind != "group" else None
            if maker is not None:  # A method that adds the hook to each group calling it.
                for call in self._calls.get(_helper_name(maker) or "", ()):
                    self._affect(_group_of(call), able, kept, False, (_EACH_PHASE, 0), False)
                continue
            placed = held.kind in ("before", "let!") or held.kind == "around" and _before_it_runs(node, hook)
            phase = _AROUND_PHASE if held.kind == "around" else _ONCE_PHASE if _runs_once(hook) else _EACH_PHASE
            self._affect(_group_of(hook), able, kept, certain and placed, (phase, _place(hook)), placed, single, hook, node, plain)

    def _inherited(self, hook: Node, group: Node, example: Node) -> tuple[Rank, bool] | None:
        """Where among the hooks of ``example``'s class one of ``group``, a class it is built on,
        runs, and whether that is sure; ``None`` when another ``setup`` takes its place."""
        groups = self._groups[example.id]
        above, depth = [g.id for g in groups], _depth(groups[0])
        distance = above.index(group.id)
        earlier: Rank = (depth - distance / 1000,)  # before the hooks of its own class
        if hook.type != "method" or _helper_name(hook) != "setup":
            return earlier, True
        nearer = [self._setups[g] for g in above[:distance] if g in self._setups]
        for own in nearer:
            called = [n for n in _walk(own) if n.type == "super" and n.is_named]
            if not called:
                return None
            lines = _lines(own)
            line = next((s for s in lines if len(called) == 1 and _text(s) in ("super", "super()") and _within(called[0], s)), None)
            if line is None:
                return earlier, False
            if _is(line, lines[0]):
                continue
            # Among the lines of the one that calls it, when no other does.
            of_own = next(i for i, g in enumerate(above) if self._setups.get(g) == own)
            return (depth - of_own / 1000, float("inf"), line.start_byte), len(nearer) == 1
        return earlier, True

    def _makes_test(self, node: Node) -> bool:
        """Whether ``node`` is a test method, or a ``define_method`` that makes one."""
        if node.type == "method":
            return _text(node.child_by_field_name("name")).startswith("test_")
        return self._makes(node)

    def _elsewhere(self, name: str, at: Node) -> bool:
        """Whether a hook may run the ``let`` called ``name`` for the examples of ``at`` as well,
        and not ``at``: RSpec remembers its value, so only the first of them runs it."""
        if name not in self._asked:
            makers = [h for h in self._defined(name) if _callee(h) in ("let!", "subject!")]
            self._asked[name] = makers + [c for c in self._calls.get(name, ()) if self._held(c).kind != "example"]
        group = _group_of(at)
        for other in self._asked[name]:
            if other.id != at.id:
                into = _group_of(other)
                if group is None or into is None or self._in_shared(other) or _within(other, group) or _within(at, into):
                    return True
        return False

    def _affect(
        self, group: Node | None, able: _For | None, kept: bool, certain: bool, when: tuple[int, float], placed: bool,
        single: bool = False, hook: Node | None = None, node: Node | None = None, plain: bool = True,
    ) -> None:
        """A write in a hook of ``group``, made for the examples ``able``, ``single`` if in a ``let``."""
        rank: Rank = (when[0], _depth(group), when[1])
        if self._judged and node is not None:
            rank = (*rank, node.start_byte)
        for example in self.examples if group is None else self._under.get(group.id, ()):
            if able is None or example.id in able:
                # A hook of a class this one is built on may be overridden here.
                own = group is None or _within(example, group) and self._groups[example.id][0] != self._runs_in
                sure = certain and own and (able is None or able[example.id])
                if self._judged and not own and hook is not None:
                    known = self._inherited(hook, group, example)
                    if known is None:
                        continue
                    where, runs = known
                    sure = certain and runs and (able is None or able[example.id])
                    self.effects[example.id].append(_Effect(kept, sure, (rank[0], *where, *rank[2:]), group, placed and runs, plain, node))
                    continue
                self.effects[example.id].append(_Effect(kept, sure, rank, group or self._root, placed and own, plain, node))
        if not self._shared:
            return
        # What takes the group's shared code straight in has the hook as if it were its own. Not a
        # `let`: another of that name may have been called before it.
        ranked = group is not None and placed and not single and when[1] != float("inf")
        taken: set[int] = set()
        names: set[int] = set()
        for name, call, into in self._taken_in(group) if ranked else ():
            names.add(name.id)
            place = call.start_byte + (abs(when[1]) - group.start_byte) / (group.end_byte - group.start_byte + 1)
            rank_there = (when[0], _depth(into), -place if when[1] < 0 else place)
            for example in self._under.get(into.id, ()):
                if (able is None or example.id in able) and _within(example, into):
                    sure = certain and (able is None or able[example.id])
                    taken.add(example.id)
                    self.effects[example.id].append(_Effect(kept, sure, rank_there, group))
        others = self._through_shared(group, frozenset(names)) if names else set()
        for example in self._through_shared(group):
            if group is not None and _within(self._by_id[example], group) or able is not None and example not in able:
                continue
            if example not in taken or example in others:
                self.effects[example].append(_Effect(kept, False, rank, group, False))

    def _taken_in(self, group: Node) -> list[tuple[Node, Node, Node]]:
        """``(the name, the call, the group it is in)`` where a group takes in the shared code
        ``group``, always and by a name only it has."""
        word = _helper_name(group)
        at = next((i for i, d in enumerate(self._shared) if d.id == group.id), None)
        if at is None or sum(_helper_name(d) == word for d in self._shared) != 1:
            return []
        found = []
        for name in self._definitions[at][1]:
            held = name.parent
            call = held.parent if held is not None and held.type == "argument_list" else None
            if call is None or _word(name) != word or _name(call) not in _TAKES_IN or self._in_shared(call):
                continue
            into, place = _group_of(call), self._held(call)
            if into is not None and into.type == "call" and place.kind == "group" and place.certain and not place.ensure:
                found.append((name, call, into))
        return found

    @cached_property
    def _by_id(self) -> dict[int, Node]:
        return {e.id: e for e in self.examples}

    def _groups_of(self, example: Node) -> list[Node]:
        """The groups ``example`` runs in, its own first; a class before those it is built on."""
        found: list[Node] = []
        group = example if _callee(example) in _NESTED else _group_of(example)
        if self._runs_in is not None and group in self.built_on(self._runs_in):
            group = self._runs_in
        while group is not None:
            found += [g for g in (group, *self.built_on(group)) if g not in found]
            group = _group_of(group)
        return found

    def built_on(self, group: Node) -> list[Node]:
        """The classes of this file ``group`` is built on, the nearest first."""
        found = [group]
        while found[-1].type == "class" and (name := found[-1].child_by_field_name("superclass")) is not None:
            above = self._classes.get(_text(name).lstrip("< "))
            if above is None or above in found:
                break
            found.append(above)
        return found[1:]

    def _defined(self, name: str) -> list[Node]:
        """The definitions of ``name``; every ``subject`` answers to that word as well."""
        if name != "subject":
            return self._helpers.get(name, [])
        return [h for held in self._helpers.values() for h in held if name in _names(h)]

    def _serves(self, helper: Node, name: str) -> _For:
        """The examples for which a call of ``name`` runs ``helper``."""
        key = (helper.id, name)
        if key not in self._served:
            others = self._defined(name)
            calls_outer = {h.id for h in others if any(n.type == "super" for n in _walk(h))}
            for h in others:
                self._served[h.id, name] = {}
            by_group: dict[int | None, list[Node]] = {}
            for h in others:
                by_group.setdefault(g.id if (g := _group_of(h)) is not None else None, []).append(h)
            for example in self.examples:
                sure = True
                for group in [*(g.id for g in self._groups[example.id]), None]:
                    same = by_group.get(group, ())
                    for h in same:
                        self._served[h.id, name][example.id] = sure and len(same) == 1
                    if same and not any(h.id in calls_outer for h in same):
                        break
                    sure = sure and not same
                else:  # A method of a module or a class the example may take in.
                    if not any(example.id in self._served[h.id, name] for h in others):
                        for h in others:
                            if _callee(h) not in _LETS:
                                self._served[h.id, name][example.id] = len(others) == 1
            for h in others if self._shared else ():
                if self._in_shared(h):  # It may take the place of the one found above.
                    for example in self._through_shared(_group_of(h)):
                        for other in others:
                            if example in self._served[other.id, name]:
                                self._served[other.id, name][example] = False
                        self._served[h.id, name][example] = False
        return self._served[key]

    def _calls_for(self, helper: Node, name: str, able: _For) -> Iterator[Node]:
        """Each call of ``name`` that may run ``helper`` for an example of ``able``."""
        words = [name]
        if name == "subject" and _callee(helper) in ("subject", "subject!"):
            words += _SUBJECT_WORDS
        groups = {g.id for e in able for g in self._groups[e]}
        for word in words:
            if word not in self._calls_in:
                held = self._calls_in[word] = {}
                for call in self._calls.get(word, ()):
                    if word in ("should", "should_not") and not _is_bare(call):
                        continue
                    group = _group_of(call)
                    known = group is None or group.id in self._under and not self._in_shared(call)
                    held.setdefault(group.id if known and group is not None else None, []).append(call)
            held = self._calls_in[word]
            for group in [None, *(g for g in held if g in groups)]:
                yield from (call for call in held.get(group, ()) if not _within(call, helper))

    def _held(self, node: Node) -> _Held:
        certain, ensure = True, False
        child, holder = node, node.parent
        if node.type == "simple_symbol" and holder is not None and holder.parent is not None and node in _named_hooks(holder.parent):
            hook = holder.parent
            alone = all(c.type == "simple_symbol" for c in holder.named_children)  # no `if:`
            return _Held("before" if _name(hook) in _BEFORE else "after", hook, alone, False)
        while holder is not None:
            if holder.type == "ensure":
                ensure = True
            elif holder.type in _CONDITIONS:
                certain = False
            elif holder.type == "method":
                name = _text(holder.child_by_field_name("name"))
                kind = (
                    "example" if name.startswith("test_") else "before" if name == "setup"
                    else "after" if name == "teardown" else "helper"
                )
                return _Held(kind, holder, certain, ensure)
            elif holder.type == "singleton_method":
                return _Held("helper", holder, certain, ensure)
            elif holder.type in ("class", "module"):
                return _Held("group", child, certain, ensure)
            elif self._makes(holder):
                return _Held("example", holder, certain, ensure)
            elif holder.type == "call" and _is(holder.child_by_field_name("block"), child):
                name = _callee(holder)
                if name in GROUPS or name in _NESTED:
                    return _Held("group", child, certain, ensure)
                if name in EXAMPLES or holder.id in self._maybe:
                    return _Held("example" if name in EXAMPLES | _RUNNERS else "macro", holder, certain, ensure)
                if name in _BEFORE:
                    return _Held("before", holder, certain and not _filtered(holder), ensure)
                if name in _AFTER:
                    return _Held("after", holder, certain, ensure)
                if name == "around":
                    return _Held("around", holder, certain and not _filtered(holder), ensure)
                if name in _LETS:
                    now = name.endswith("!")
                    return _Held("let!" if now else "helper", holder, certain and now, ensure)
            child, holder = holder, holder.parent
        return _Held("group", None, certain, ensure)

    def _resets(self, node: Node, own: Node | None, statement: Node) -> bool:
        """Whether ``node``, in the line ``own``, does nothing but set the flag."""
        if own is None or _is(own, statement):
            return True
        return self._only_writes(own)

    def _only_writes(self, statement: Node) -> bool:
        """Whether ``statement`` sets a flag and does nothing else, itself or by a helper of the file."""
        if statement.type in ("if_modifier", "unless_modifier"):
            body = statement.child_by_field_name("body")
            return body is not None and self._only_writes(body)
        if _is_write(statement):
            return True
        name = _name(statement)
        return name is not None and statement.child_by_field_name("block") is None and self._each_line(name, self._only_writes)

    def _each_line(self, name: str, holds: Callable[[Node], bool]) -> bool:
        """Whether ``name`` is a helper of the file, and ``holds`` of all it does."""
        key = (name, holds.__name__)
        if key not in self._plain:
            self._plain[key] = False  # For a helper that calls itself.
            lines = [_lines(h) for h in self._helpers.get(name, ())]
            self._plain[key] = bool(lines) and all(held and all(holds(s) for s in held) for held in lines)
        return self._plain[key]

    def _prepares(self, statement: Node) -> bool:
        """Whether ``statement`` only sets an example up, so nothing in it can fail for the flag."""
        if statement.type == "assignment":
            value = statement.child_by_field_name("right")
            return value is not None and (not any(n.type in ("call", "identifier") for n in _walk(value)) or self._prepares(value))
        if self._only_writes(statement) or (name := _name(statement)) is not None and self._each_line(name, self._prepares):
            return True
        if statement.type in _LITERALS:
            return True
        if statement.type == "identifier":
            return _PREPARES.fullmatch(_text(statement)) is not None
        if statement.type != "call":
            return False
        name, receiver = _text(statement.child_by_field_name("method")), statement.child_by_field_name("receiver")
        block = statement.child_by_field_name("block")
        if block is not None and not all(self._prepares(s) for s in _lines(statement)):
            return False
        if name == "to" and receiver is not None:
            return _text(receiver).startswith("allow")
        held = statement.child_by_field_name("arguments")
        # `users(:one)`: a fixture.
        fixture = receiver is None and re.fullmatch(r"\w+[^s]s", name) is not None and held is not None and all(
            c.type == "simple_symbol" for c in held.named_children
        )
        return fixture or _PREPARES.fullmatch(name) is not None

    @cached_property
    def _definitions(self) -> list[tuple[Node, list[Node]]]:
        """Each set of shared examples and each shared context, with where the file names it or
        a tag of it."""
        words: dict[str, list[Node]] = {}
        for node in _walk(self._root) if self._shared else ():
            if node.type in _WORDS:
                words.setdefault(_word(node), []).append(node)
        result = []
        for node in self._shared:
            held = node.child_by_field_name("arguments")
            own = [n for n in _walk(held) if n.type in _WORDS] if held is not None else []
            names = [m for word in {_word(n) for n in own} for m in words[word] if not _within(m, held)]
            # One without a name to look for may run anywhere.
            result.append((node, names if own else [self._root]))
        return result

    @cached_property
    def _mentions(self) -> tuple[list[int], list[tuple[Node, Node]]]:
        """Where the names of the shared code are, in order: the places, and ``(name, code)``."""
        found = sorted(((n, d) for d, names in self._definitions for n in names), key=lambda m: m[0].start_byte)
        return [n.start_byte for n, _ in found], found

    @cached_property
    def _shared_spans(self) -> list[tuple[int, int]]:
        return [(d.start_byte, d.end_byte) for d in self._shared]

    def _in_shared(self, node: Node) -> bool:
        start, end = (node.start_byte, node.end_byte) if self._shared else (0, 0)
        return any(first <= start and end <= last for first, last in self._shared_spans)

    def _beyond(self, area: Node, skip: frozenset[int]) -> list[Node]:
        """What runs with ``area`` through what the file shares: who takes in the shared code it
        is in, but by the names ``skip``, and the shared code it takes in."""
        key = (area.id, skip)
        if key not in self._next:
            start, end = area.start_byte, area.end_byte
            found = [
                self._user(name) for (first, last), (_, names) in zip(self._shared_spans, self._definitions)
                if area.type != "program" and first <= start and end <= last for name in names if name.id not in skip
            ]
            places, mentions = self._mentions
            found += [
                d for n, d in mentions[bisect_left(places, start) : bisect_left(places, end)]
                if n.id != self._root.id or area.type == "program"
            ]
            self._next[key] = list({n.id: n for n in found}.values())
        return self._next[key]

    def _through_shared(self, group: Node | None, skip: frozenset[int] = frozenset()) -> set[int]:
        """The examples outside ``group`` its hooks may run for, through what the file shares:
        those of the groups that take ``group`` in, and those ``group`` takes in."""
        key = (group.id if group is not None else None, skip)
        if key not in self._reached:
            areas, seen, found = [group or self._root], set(), set()
            while areas:
                area = areas.pop()
                if area.id in seen:
                    continue
                seen.add(area.id)
                areas += self._beyond(area, skip)
                inside = self.examples[bisect_left(self._starts, area.start_byte) : bisect_left(self._starts, area.end_byte)]
                found |= {e.id for e in inside}
            self._reached[key] = found
        return self._reached[key]

    def _user(self, name: Node) -> Node:
        """What runs the shared code ``name`` names: an example, a group or the file."""
        holder = name
        while holder is not None:
            if self._makes(holder) or holder.type == "call" and (_callee(holder) in EXAMPLES or _name(holder) in _NESTED and holder.id in self._maybe):
                return holder
            if holder.type in ("class", "module") or _callee(holder) in GROUPS:
                return holder
            holder = holder.parent
        return self._root


def _beside(node: Node, holder: Node) -> tuple[Node | None, list[Node], list[Node]]:
    """The line of ``holder`` that ``node`` is in, and the lines that run before and after it.
    An assertion around it runs after it."""
    own: Node | None = None
    before: list[Node] = []
    after: list[Node] = []
    child, parent = node, node.parent
    while parent is not None and not _is(holder, child):
        if parent.type in _BODIES:
            lines = _statements(parent)
            at = next((i for i, c in enumerate(lines) if _is(c, child)), None)
            if at is not None:
                before += lines[:at]
                after += lines[at + 1 :]
                if own is None:
                    own = child
                elif _ASSERTS.match(_text(child)):
                    after.append(child)
        child, parent = parent, parent.parent
    return own, before, after


def _statements(body: Node) -> list[Node]:
    return [c for c in body.named_children if c.type not in ("comment", "ensure", "rescue", "block_parameters")]


def _lines(node: Node) -> list[Node]:
    """The statements of a method or of a call's block."""
    body = node.child_by_field_name("body") if node.type != "call" else node.child_by_field_name("block")
    while body is not None and body.type in ("do_block", "block"):
        inner = next((c for c in body.named_children if c.type in ("body_statement", "block_body")), None)
        if inner is None:
            return []
        body = inner
    if body is None:
        return []
    if body.type not in _BODIES:
        return [body]
    # An `ensure` or a `rescue` is more than the lines before it.
    return [c for c in body.named_children if c.type != "comment"]


def _is_write(node: Node) -> bool:
    if node.type != "call" or node.child_by_field_name("block") is not None:
        return False
    receiver = node.child_by_field_name("receiver")
    if receiver is not None and receiver.type == "element_reference":
        receiver = receiver.child_by_field_name("object") or receiver.named_children[0]
    return _text(receiver).removeprefix("::") == "Flipper" and _WRITE.fullmatch(_text(node.child_by_field_name("method"))) is not None


def _filtered(hook: Node) -> bool:
    held = hook.child_by_field_name("arguments")
    return held is not None and any(c.type != "comment" and _text(c) not in _EVERY for c in held.named_children)


def _before_it_runs(node: Node, around: Node) -> bool:
    """Whether ``node`` in ``around`` comes before the example is run."""
    block = around.child_by_field_name("block")
    held = block.child_by_field_name("parameters") if block is not None else None
    if held is None or not held.named_children:
        return False
    name = _text(held.named_children[0])
    runs = [n.start_byte for n in _walk(block) if n.type == "identifier" and _text(n) == name and not _within(n, held)]
    return bool(runs) and node.end_byte <= min(runs)


def _place(hook: Node) -> float:
    """What orders the hooks of one group: a `def setup` runs after its `setup do` blocks."""
    if hook.type == "method":
        return float("inf")
    return -hook.start_byte if (_callee(hook) or "").startswith("prepend_") else hook.start_byte


def _runs_once(hook: Node) -> bool:
    held = hook.child_by_field_name("arguments") if hook.type == "call" else None
    return held is not None and any(_text(c) in _ONCE for c in held.named_children)


def _method_around(hook: Node) -> Node | None:
    holder = hook.parent
    while holder is not None and holder.type not in ("class", "module") and _callee(holder) not in GROUPS:
        if holder.type in ("method", "singleton_method"):
            return holder
        holder = holder.parent
    return None


def _group_of(node: Node) -> Node | None:
    holder = node.parent
    while holder is not None and not (
        holder.type in ("class", "module") or holder.type == "call" and _callee(holder) in GROUPS | _NESTED
    ):
        holder = holder.parent
    return holder


def either_or(one: Node | None, other: Node | None) -> bool:
    """Whether the two are in different branches of one condition, so that only one of them runs."""
    if one is None or other is None:
        return False
    inner, outer = one, one.parent
    while outer is not None and not _within(other, outer):
        inner, outer = outer, outer.parent
    if outer is None or outer.type not in _BRANCHES:
        return False
    asked = outer.child_by_field_name("condition") or outer.child_by_field_name("value")
    return not _within(other, inner) and (asked is None or not _within(one, asked) and not _within(other, asked))


def _in_a_block(node: Node, outer: Node | None) -> bool:
    """Whether a block, a lambda or a method in the body of ``outer`` holds ``node``."""
    found = 0 if outer is None or outer.type == "method" else -1  # the block that is its body
    holder = node.parent
    while holder is not None and holder != outer:
        if holder.type in ("lambda", "method") or holder.type in ("block", "do_block") and holder.parent.type != "lambda":
            found += 1
        holder = holder.parent
    return found > 0


def _depth(group: Node | None) -> int:
    depth = 0
    while group is not None:
        depth, group = depth + 1, _group_of(group)
    return depth


def _helper_name(node: Node) -> str | None:
    if node.type in ("method", "singleton_method"):
        return _text(node.child_by_field_name("name"))
    held = node.child_by_field_name("arguments")
    first = held.named_children[0] if held is not None and held.named_children else None
    return _text(first).strip(":\"'") if first is not None else _callee(node)


def _names(helper: Node) -> list[str]:
    """What ``helper`` is called by: ``subject(:page)`` answers to both words."""
    name = _helper_name(helper) or ""
    return [name, "subject"] if _callee(helper) in ("subject", "subject!") and name != "subject" else [name]


def _is_name(node: Node) -> bool:
    """Whether ``node`` is the name in a definition, not a use of it."""
    parent = node.parent
    return parent is not None and parent.type in ("method", "singleton_method") and _is(parent.child_by_field_name("name"), node)


def _name(node: Node) -> str | None:
    """The method a line calls on nothing."""
    if node.type == "identifier":
        return _text(node)
    if node.type != "call" or node.child_by_field_name("receiver") is not None:
        return None
    return _text(node.child_by_field_name("method"))


def _titled(node: Node) -> bool:
    held = node.child_by_field_name("arguments") if node.type == "call" else None
    return held is not None and bool(held.named_children) and held.named_children[0].type == "string"


def _named_hooks(call: Node) -> list[Node]:
    """The methods ``setup :sign_in, :seed`` names."""
    method = call.child_by_field_name("method") if call.type == "call" else None
    if method is None or _text(method) not in _HOOKS or call.child_by_field_name("block") is not None or _name(call) is None:
        return []
    held = call.child_by_field_name("arguments")
    if held is None:
        return []
    return [c for c in held.named_children if c.type == "simple_symbol"]


def _is_bare(name: Node) -> bool:
    """Whether the method ``name`` is called on nothing."""
    parent = name.parent
    return parent is None or parent.type != "call" or parent.child_by_field_name("receiver") is None


def _word(node: Node) -> str:
    return _text(node).strip(":\"'")


def _callee(node: Node) -> str | None:
    """The method a call with a block calls, on nothing or on ``RSpec``."""
    if node.type != "call":
        return None
    receiver = node.child_by_field_name("receiver")
    if node.child_by_field_name("block") is None or receiver is not None and _text(receiver) != "RSpec":
        return None
    return _text(node.child_by_field_name("method"))


def _within(node: Node, outer: Node) -> bool:
    return outer.start_byte <= node.start_byte and node.end_byte <= outer.end_byte


def _is(one: Node | None, other: Node) -> bool:
    return one is not None and one.id == other.id


def _text(node: Node | None) -> str:
    return node.text.decode("utf-8", "replace") if node is not None else ""
