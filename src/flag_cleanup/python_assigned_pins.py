"""Test code that puts something in the accessor's place itself, with no patching library.

.. code-block:: python

    @pytest.fixture
    def off():
        was = service.is_enabled
        service.is_enabled = lambda *a: False
        yield
        service.is_enabled = was

Every way to store a value under the accessor's name counts (:func:`pins`): an assignment, a
swap, ``setattr``, a module's ``__dict__``. Putting the real one back doesn't.

What becomes of a test that runs with one is decided by what it asserts
(:mod:`flag_cleanup.python_asserted_reads`), not by where the assignment is written:

* every assertion fails on the kept value, and the test does nothing else: it is about the removed
  state only, and goes (:func:`decided`);
* some assertion surely fails: the flag is refused, and the test named (:func:`judged`);
* it reaches, or may reach, a removed read, and nothing says what it expects: the removal goes on
  and the pull request lists the test (:data:`REPLACING_TEST`).
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Iterable, Iterator, Mapping
from pathlib import Path
from typing import TYPE_CHECKING

from tree_sitter import Node

from flag_cleanup import mock_stubs, python_accessor_patches as patches, python_patches, syntax
from flag_cleanup.mock_stubs import TEST, Removal
from flag_cleanup.python_accessor_patches import Patch
from flag_cleanup.python_asserted_reads import Expectations

if TYPE_CHECKING:
    from flag_cleanup.python_accessor_patches import Context
    from flag_cleanup.python_flag_overrides import Override
    from flag_cleanup.python_test_reach import Reach, _Test

#: ``bindings`` kind: a test that may run a removed read with the accessor replaced. The text is its label.
REPLACING_TEST = "test replacing the flag accessor"

_text = patches._text

#: What can't be called, and so stands in for no accessor (``row.is_enabled = False``).
_NOT_CALLED = frozenset({
    "true", "false", "none", "string", "concatenated_string", "integer", "float", "list", "tuple", "dictionary", "set",
    "comparison_operator", "not_operator", "list_comprehension", "dictionary_comprehension", "set_comprehension",
})


# --- finding them -------------------------------------------------------------------------


def _stores(root: Node, names: frozenset[str]) -> Iterator[tuple[str, Node, Node, Node | None]]:
    """``(accessor, node, holder, value)`` for each place that stores a value under the name of
    an accessor on something: ``node`` is the assignment or the call."""
    for node in mock_stubs._walk(root):
        if node.type == "delete_statement":
            for target in [n for c in node.named_children for n in (c.named_children if c.type == "expression_list" else [c])]:
                if target.type == "attribute" and _text(target.child_by_field_name("attribute")) in names:
                    yield _text(target.child_by_field_name("attribute")), node, target.child_by_field_name("object"), None
        elif node.type == "assignment":
            value = node.child_by_field_name("right")
            if value is None or node.parent.type == "assignment":
                continue  # an annotation alone, or a link of `a.has = b.has = f`, taken with the first
            targets = [node.child_by_field_name("left")]
            while value.type == "assignment":
                targets.append(value.child_by_field_name("left"))
                value = value.child_by_field_name("right")
            for target in targets:
                for stored, given in _paired(target, value):
                    if stored.type == "attribute" and _text(stored.child_by_field_name("attribute")) in names:
                        yield _text(stored.child_by_field_name("attribute")), node, stored.child_by_field_name("object"), given
                    elif stored.type == "subscript" and (holder := patches._namespace_of(stored.child_by_field_name("value"))) is not None:
                        name = python_patches._string(stored.child_by_field_name("subscript"))
                        if name in names:
                            yield name, node, holder, given
        elif node.type == "call":
            function = node.child_by_field_name("function")
            positional, keywords = python_patches._arguments(node)
            if function.type == "identifier" and _text(function) == "setattr" and len(positional) == 3:
                name = python_patches._string(positional[1])
                if name in names:
                    yield name, node, positional[0], positional[2]
                continue
            if function.type == "identifier" and _text(function) == "delattr" and len(positional) == 2:
                if (name := python_patches._string(positional[1])) in names:
                    yield name, node, positional[0], None
                continue
            around = [function.child_by_field_name("object")] if function.type == "attribute" else []
            for held in [*positional[:1], *around]:  # `patch.dict(vars(views), {"has": f})`, `vars(views).update(has=f)`
                holder = patches._namespace_of(held)
                if holder is None:
                    continue
                given = dict(keywords)
                for argument in positional:
                    for pair in argument.named_children if argument.type == "dictionary" else ():
                        if pair.type == "pair" and (key := python_patches._string(pair.child_by_field_name("key"))) is not None:
                            given[key] = pair.child_by_field_name("value")
                for name in sorted(names & set(given)):
                    yield name, node, holder, given[name]


def _paired(target: Node, value: Node) -> list[tuple[Node, Node | None]]:
    """Each target of an assignment with what it gets: ``None`` when that isn't written there."""
    several = ("pattern_list", "tuple_pattern", "list_pattern")
    if target.type not in several:
        return [(target, value)]
    targets = [c for c in target.named_children if c.type != "comment"]
    values = [c for c in value.named_children if c.type != "comment"] if value.type in ("expression_list", "tuple", "list") else []
    plain = len(values) == len(targets) and not any(c.type in ("list_splat", "list_splat_pattern") for c in [*targets, *values])
    return [p for i, t in enumerate(targets) for p in (_paired(t, values[i]) if plain else [(t, None)])]


class _Given:
    """What each name of one file is given, collected once."""

    def __init__(self, root: Node) -> None:
        self._values: dict[str, list[Node | None]] = {}
        #: What :func:`_is_the_real_one` said of a name.
        self.real: dict[tuple[str, str, int], bool] = {}
        for node in mock_stubs._walk(root):
            if node.type == "assignment" and node.child_by_field_name("right") is not None:
                for target, value in _paired(node.child_by_field_name("left"), node.child_by_field_name("right")):
                    self._values.setdefault(_text(target), []).append(value)

    def to(self, name: str) -> list[Node | None]:
        return self._values.get(name, [])


def _is_the_real_one(value: Node, name: str, held: _Given, bindings: Mapping[str, str], depth: int = 4) -> bool:
    """Whether ``value`` is the accessor as something held it: ``was`` after ``was = views.has``."""
    if value.type == "attribute" and _text(value.child_by_field_name("attribute")) == name:
        return True
    if value.type == "subscript" and patches._namespace_of(value.child_by_field_name("value")) is not None:
        return python_patches._string(value.child_by_field_name("subscript")) == name
    if value.type == "call" and patches._callee(value) == "getattr":
        positional, _ = python_patches._arguments(value)
        return len(positional) > 1 and python_patches._string(positional[1]) == name
    if value.type not in ("identifier", "attribute") or depth == 0:
        return False
    if bindings.get(_text(value), "").rpartition(".")[2] == name:
        return True  # `from app.features import has as real`
    key = (_text(value), name, depth)
    if key not in held.real:
        given = held.to(key[0])
        held.real[key] = bool(given) and all(v is not None and _is_the_real_one(v, name, held, bindings, depth - 1) for v in given)
    return held.real[key]


def _function_around(node: Node) -> Node | None:
    while node is not None and node.type not in ("function_definition", "lambda"):
        node = node.parent
    return node


def _is_looked_at(value: Node, name: str, text: str) -> bool:
    """Whether the file asks a mock put in the accessor's place how it was called."""
    if value.type == "lambda" or value.type == "identifier" and patches._function(value) is not None:
        return False
    held = "|".join(re.escape(n) for n in {name, *([_text(value)] if value.type == "identifier" else [])})
    looked = "|".join(sorted(patches._VERIFYING))
    return re.search(rf"\b(?:{held})\s*\.\s*(?:assert_\w+|{looked})\b", text) is not None


def pins(source: str, names: frozenset[str], flag_key: str, path: str) -> list[Patch]:
    """What the test code ``source`` puts in the place of one of ``names``, valued for
    ``flag_key``. Its ``ends`` are where the real one is put back."""
    if not any(n in source and patches._may_set(source, n) for n in names):
        return []
    root = syntax._parse(source, "python")
    bindings = patches._bindings(root)
    tests, given, text = patches._tests(root, path, bindings), _Given(root), _text(root)
    found: list[Patch] = []
    ends: list[tuple[str, str, Node]] = []
    holders: list[str] = []
    for name, node, holder, value in _stores(root, names):
        if _is_taken_out(node) or value is not None and _is_the_real_one(value, name, given, bindings):
            ends.append((name, _text(holder), node))
            continue
        if value is not None and value.type in _NOT_CALLED or _text(holder) in ("self", "cls"):
            continue
        answer = patches._answer(value, flag_key)
        if answer is not None and _is_looked_at(value, name, text):
            answer = None
        statement = node.parent if node.parent is not None and node.parent.type == "expression_statement" else node
        holders.append(_text(holder))
        found.append(Patch(
            statement, node, name, patches._object_namespace(holder, bindings), answer, False,
            patches._owning_test(node, tests), decidable=False, reconfigured=False, given=value, assigned=True,
        ))
    ending: dict[tuple[str, str, int | None], set[int]] = {}
    for name, held, node in ends:
        ending.setdefault((name, held, _place(node)), set()).add(node.start_byte)
    places: dict[tuple[str, str], frozenset[int]] = {}
    for patch, holder in zip(found, holders):
        places[patch.name, holder] = places.get((patch.name, holder), frozenset()) | {patch.call.start_byte}
    elsewhere = _restorers(ends, zip(found, holders), tests)
    for patch, holder in zip(found, holders):
        patch.ends = frozenset(ending.get((patch.name, holder, _place(patch.call)), ()))
        ended = any(at > patch.call.start_byte for at in patch.ends)
        if not ended and not _ends_itself(patch.call) and not _put_back(patch, holder, elsewhere):
            patch.leaks = True
            patch.others = places[patch.name, holder] - {patch.call.start_byte}
    return found


def _place(node: Node) -> int | None:
    around = _function_around(node)
    return None if around is None else around.start_byte


def _class_around(node: Node | None) -> int | None:
    """Where the outermost class ``node`` is in starts."""
    found = None
    while node is not None:
        found = node.start_byte if node.type == "class_definition" else found
        node = node.parent
    return found


def _around(node: Node) -> list[int]:
    """Where each function ``node`` is in starts, from the inside out."""
    found = []
    while (function := _function_around(node)) is not None:
        found.append(function.start_byte)
        node = function.parent
    return found


#: ``(accessor, holder)`` -> the functions around each place that puts the real one back, and the class.
_Restorers = dict[tuple[str, str], list[tuple[list[int], int | None, bool]]]


def _restorers(ends: list[tuple[str, str, Node]], pinned: Iterable[tuple[Patch, str]], tests: list) -> _Restorers:
    """The places that put the real one back, each with whether it does so for another function:
    no test, nor one that puts something there itself (``tearDown``, a fixture that only cleans up)."""
    putting = {(p.name, holder, _place(p.call)) for p, holder in pinned}
    found: _Restorers = {}
    for name, holder, node in ends:
        around = _around(node)
        others = bool(around) and (name, holder, around[-1]) not in putting and patches._owning_test(node, tests) is None
        found.setdefault((name, holder), []).append((around, _class_around(node), others))
    return found


def _put_back(patch: Patch, holder: str, restorers: _Restorers) -> bool:
    """Whether something puts the real one back after ``patch``: a function in its own, one of its
    class or the module that cleans up, or what its function hands to ``addCleanup``. What its
    own function does itself is in ``ends``."""
    place, owner = _place(patch.call), _class_around(patch.call)
    for around, cls, others in restorers.get((patch.name, holder), ()):
        if place in around[1:] or others and cls in (None, owner):
            return True
    function = _function_around(patch.call)
    return function is not None and re.search(
        rf"\b(?:addCleanup|addClassCleanup|addfinalizer|callback|register)\b[^\n]*(?:\n[^\n]*)?\b{re.escape(patch.name)}\b", _text(function)
    ) is not None


def _is_taken_out(node: Node) -> bool:
    """Whether ``node`` takes what was put there out again: ``del client.has`` gives the class's back."""
    return node.type == "delete_statement" or node.type == "call" and patches._callee(node) == "delattr"


def _ends_itself(node: Node) -> bool:
    """Whether what ``node`` puts there is taken out by itself: ``patch.dict(vars(views), …)``."""
    return node.type == "call" and patches._callee(node) != "setattr" and not patches._callee(node).endswith(".update")


# --- the tests that run with one ----------------------------------------------------------


def _held(
    context: Context, folded: frozenset[str] | None, reach: Reach | None = None
) -> Iterator[tuple[str, Patch, frozenset[str]]]:
    """``(file, pin, modules)``: each pin in the test support of something but the kept value,
    and the modules whose read of the flag goes through the name it replaces (all of them, or
    those of ``folded``)."""
    names, reach = context.names, reach or context.reach
    for path, text in context.sources():
        if not any(n in text and patches._may_set(text, n) for n in names):
            continue
        file = reach.file(path)
        if file is None or not file.followed:
            continue
        for patch in context.assigned(reach.text_of(path) or "", path):
            if patch.value is context.treatment:  # identity: bools
                continue
            reading = frozenset(m for m in (context.keyed() if folded is None else folded) if context.looks_up(m, patch) or context.through_object(m, patch))
            if reading and not all(context.reads_without(m, patch.name) for m in reading):
                yield path, patch, reading


def _is_for_others(patch: Patch, path: str, context: Context, reach: Reach) -> Override | None:
    """What ``patch`` is when it leaves this flag's answer alone, or overrides only the flags its
    caller names. ``reach`` has the text it is parsed from. Before the run, the test that made it
    may have pinned the flag too, so what it hands on has to be older than any test."""
    from flag_cleanup import python_flag_overrides

    how = python_flag_overrides.override(patch, path, context, values=False) if patch.value is None else None
    if how is None or how.asks or python_flag_overrides.is_unseen(patch, path, context, reach):
        return how
    return how if reach.before and python_flag_overrides.hands_on_the_first(patch) else None


def _left_running(context: Context, folded: frozenset[str]) -> Iterator[tuple[str, Patch, frozenset[str], _Test, str | None]]:
    """``(file, pin, modules, test, why)``: each test of the finished files that ran, before the
    run, with a pin no code takes out, made by a test the run has deleted since."""
    from flag_cleanup.python_test_reach import Reach  # that module imports python_accessor_patches

    now, changed = context.reach, []
    for path, text in context.originals.items():
        after = now.text_of(path)
        if after is not None and after != text and any(p.leaks for p in context.assigned(text, path)):
            changed.append(path)
    if not changed:
        return
    before = Reach(context, before=True)
    tests: dict[str, dict[str, _Test]] = {}
    for path, patch, reading in _held(context, folded, before):
        if path not in changed or not patch.leaks or _is_for_others(patch, path, context, before) is not None:
            continue
        for test, why in before.running(path, patch, reading):
            if test.path not in tests:
                file = now.file(test.path)
                tests[test.path] = {_label(t): t for t in now._tests_of(file)} if file is not None else {}
            if (left := tests[test.path].get(_label(test))) is not None:
                yield path, patch, reading, left, why


def _label(test: _Test) -> str:
    return python_patches._label(test.test.node, test.test.name)


def decided(context: Context) -> dict[str, tuple[set[tuple[int, int]], set[str]]]:
    """File -> the spans of its tests that are about the removed state only, and the modules
    whose reads say so."""
    found: dict[str, tuple[set[tuple[int, int]], set[str]]] = {}
    expected = Expectations(context)
    for path, patch, reading in _held(context, None):
        if patch.value is None:
            continue
        for test, _ in context.reach.running(path, patch, reading):
            if test.unit.file.path != test.path:
                continue  # inherited: it goes with the file that has it
            wanted = expected.of(test, patch.name)
            # A read through the module's own constant may be left as it is, and with it the test.
            literal = all(context.texts(m) <= context.key_texts.get(m, frozenset()) for m in wanted.modules)
            if wanted.only_removed and wanted.modules <= reading and literal:
                spans, modules = found.setdefault(test.path, (set(), set()))
                spans.add((test.unit.node.start_byte, test.unit.node.end_byte))
                modules |= wanted.modules
    return found


def without(
    source: str, path: str, going: tuple[set[tuple[int, int]], set[str]] | None
) -> tuple[str, list[Removal], set[str]]:
    """``source`` without the tests :func:`decided` found in it, what went, and the modules
    that relied on."""
    if going is None:
        return source, [], set()
    root = syntax._parse(source, "python")
    deleted = [
        t for t in patches._tests(root, path) if (t.outer.start_byte, t.outer.end_byte) in going[0]
    ]
    result = patches._without(source, root, [], deleted) if deleted else None
    if result is None:
        return source, [], set()
    rows = [Removal(TEST, python_patches._label(t.node, t.name)) for t in deleted]
    return result, python_patches._with_definitions(rows, root, deleted), going[1]


def judged(
    context: Context, folded: frozenset[str], overriding: set[str], still_reads: Callable[[str], bool]
) -> tuple[dict[str, str], list[tuple[str, str, str]]]:
    """``(file -> why it stops the removal, rows of the tests to list)`` after a run that folded
    a read in ``folded``. ``overriding`` takes a file whose pin answers only for the flags its
    caller names (:mod:`flag_cleanup.python_flag_overrides`). In a module that ``still_reads``
    the flag nothing is certain."""
    reasons: dict[str, str] = {}
    rows: dict[tuple[str, int], tuple[str, str, str]] = {}
    expected = Expectations(context)
    repo = Path(context.repo_dir).resolve()

    def tell(path: str, patch: Patch, reading: frozenset[str], test: _Test, why: str | None) -> None:
        wanted = expected.of(test, patch.name)
        if wanted.fails is not None and wanted.modules <= reading and not any(map(still_reads, wanted.modules)):
            where = "" if path == test.path else f" of {os.path.relpath(path, repo)}"
            reasons.setdefault(test.path, (
                f"test {_label(test)} (line {test.unit.node.start_point[0] + 1}) runs with `{patch.name}` replaced by "
                f"`{' '.join(_text(patch.call).split())[:80]}`{where}, and `{wanted.fails}` fails once "
                "the flag has the kept value: change or delete it first"
            ))
        elif why is not None:
            rows[test.path, test.unit.node.start_byte] = (os.path.relpath(test.path, repo), REPLACING_TEST, _label(test))

    for path, patch, reading in _held(context, folded):
        others = _is_for_others(patch, path, context, context.reach)
        if others is not None:
            if others.asks:
                overriding.add(path)
            continue
        for test, why in context.reach.running(path, patch, reading):
            tell(path, patch, reading, test, why)
    for found in _left_running(context, folded):
        tell(*found)
    return reasons, list(dict.fromkeys(rows[k] for k in sorted(rows)))
