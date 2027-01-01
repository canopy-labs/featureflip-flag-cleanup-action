"""Test helpers that override some flags and leave the others to the real accessor.

.. code-block:: python

    @contextmanager
    def feature(names):
        real = features.has

        def fake(name, *args, **kwargs):
            if name in names:
                return names[name]
            return real(name, *args, **kwargs)

        with patch("app.features.has") as has:
            has.side_effect = fake
            yield

Such a patch says nothing about a flag its caller doesn't name, so it does not stop a removal
(:func:`override`). A test that names the removed flag through one may fail once the read is
gone, unless it visibly hands over the kept value: the pull request lists it (:func:`rows`).

What such a function answers is read by :mod:`python_fake_answers`: for a name its caller did not
hand over it must end, on every path, with what the accessor it took before the patch answers for
the same arguments. Otherwise the patch is judged like one whose answer cannot be read.
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from tree_sitter import Node

from flag_cleanup import mock_stubs, python_accessor_patches as patches, python_fake_answers, python_patches, syntax
from flag_cleanup.python_fake_answers import HELD, functions_around, names_of, statements

if TYPE_CHECKING:
    from flag_cleanup.python_accessor_patches import Context, Patch
    from flag_cleanup.python_test_reach import Reach, _File, _Test, _Unit

#: ``bindings`` kind: a test that sets the removed flag through such a helper. The text is its label.
OVERRIDING_TEST = "test overriding the removed flag"

_text = patches._text


@dataclass(frozen=True)
class Override:
    #: What a flag handed over by its name alone (``feature("k")``) answers, when that is read.
    bare: bool | None = None
    #: Whether a flag handed over with a value (``{"k": True}``) answers that value.
    passes: bool = False
    #: What every flag handed over answers, whatever came with it.
    always: bool | None = None
    #: The parameter beside the names that holds the answer (``feature("k", True)``).
    beside: tuple[int, str] | None = None
    #: Whether the caller of a helper names the flags. A function that decides by names written
    #: in itself (``if name == "banner"``) says nothing of the removed flag to anyone.
    asks: bool = True

    def answers(self, given: bool | None) -> bool | None:
        """What a flag handed over with ``given`` answers, when that is read."""
        return self.always if self.always is not None else given if self.passes else None


def _fake(patch: Patch) -> tuple[Node | None, Node | None]:
    """The function that answers for the mock: handed to the patch, or set as the
    ``side_effect`` of a mock used for nothing else, and the assignment that sets it."""
    call = patch.call
    if patch.assigned:
        return _callable(patch.given) if patch.given is not None else None, None
    positional, keywords = python_patches._arguments(call)
    bindings = patches._bindings(_root(call))
    callee = patches._canonical(call, bindings)
    nothing = None, None
    if callee in patches._MULTIPLE:
        return nothing
    answer = patches._answer_node(call, callee, patch.name)
    if answer is not None:
        return _callable(answer) if "return_value" not in keywords else None, None
    around = next(functions_around(call), None)
    if patch.binding is None or around is None or "return_value" in keywords:
        return nothing
    uses = [n for n in names_of(around, patch.binding) if not patches._binds(n)]
    if len(uses) != 1:
        return nothing
    held = uses[0].parent
    if held.type != "attribute" or _text(held.child_by_field_name("attribute")) != "side_effect":
        return nothing
    given = held.parent
    if given.type != "assignment" or given.child_by_field_name("left") != held:
        return nothing
    # Set where the patch starts, before anything else runs under it.
    statement = given.parent
    block = statement.parent
    held_by = block.parent if block is not None else None
    if held_by is None or not (
        held_by.type == "with_statement" and held_by.start_byte <= call.start_byte < block.start_byte
        or patch.node.parent == block
    ):
        return nothing
    for before in statements(block):
        if before == statement:
            break
        if before.start_byte > call.start_byte and not (
            before.type == "expression_statement" and before.named_children[0].type == "assignment"
        ):
            return nothing
    right = given.child_by_field_name("right")
    return _callable(right) if right is not None else None, given


def _callable(node: Node) -> Node | None:
    """The function or lambda ``node`` is or names."""
    if node.type != "identifier":
        return node if node.type == "lambda" else None
    found = patches._function(node)
    if found is not None:
        return found
    root = _root(node)
    if any(n.type == "wildcard_import" for n in mock_stubs._walk(root)):
        return None
    bound = [n for n in names_of(root, _text(node)) if not patches._loaded(n)]
    given = bound[0].parent if len(bound) == 1 else None
    if given is None or given.type != "assignment" or given.child_by_field_name("left") != bound[0] or given.end_byte > node.start_byte:
        return None
    # Set by the module, or by a function around, whatever happens in it.
    around, block = next(functions_around(given), None), given.parent.parent
    if block.type != "module" and (around not in list(functions_around(node)) or block != around.child_by_field_name("body")):
        return None
    right = given.child_by_field_name("right")
    return right if right is not None and right.type == "lambda" else None


def _keeps_its_mock(patch: Patch, read: Node | None) -> bool:
    """Whether nobody gets the mock that ``patch`` puts in the accessor's place, and so nobody
    sees that the flag is no longer asked for. ``read``: the assignment :func:`_fake` has read."""
    if patch.assigned:
        return True  # a function: :func:`_fake` reads nothing else
    if patch.test is not None and patch.binding is None:
        return patch.inspected is False
    if patch.test is not None:
        # `features.has` is no use of a mock called `has`.
        return _only_starts([
            n for n in names_of(patch.test.node.child_by_field_name("body"), patch.binding)
            if not patches._binds(n)
        ], read)
    call, parent = patch.call, patch.call.parent
    callee = patches._canonical(call, patches._bindings(_root(call)))
    if callee in patches._SETATTR or patches._replacement(call, callee) is not None:
        return True
    if parent.type in ("with_item", "expression_statement"):
        return True
    if parent.type == "decorator":
        return patch.inspected is False
    if parent.type == "attribute":
        return _only_starts([call], read)
    if parent.type == "as_pattern":
        held, scope = parent.child_by_field_name("alias").named_children[0], next(functions_around(call), None)
    elif parent.type == "assignment":
        held, scope = parent.child_by_field_name("left"), next(functions_around(call), None)
    else:
        return False
    if held.type == "attribute":
        name = _text(held.child_by_field_name("attribute"))
        return _only_starts([
            n for n in mock_stubs._walk(_root(call))
            if n.type == "attribute" and n != held and _text(n.child_by_field_name("attribute")) == name
        ], read)
    return held.type == "identifier" and scope is not None and _only_starts([n for n in names_of(scope, _text(held)) if n != held], read)


def _only_starts(uses: list[Node], read: Node | None) -> bool:
    """Whether a patcher is only started, on a line of its own, and stopped, or a mock only
    given its ``side_effect`` by the assignment ``read``."""
    for use in uses:
        member = use.parent
        if member.type != "attribute" or member.child_by_field_name("object") != use:
            return False
        name, around = _text(member.child_by_field_name("attribute")), member.parent
        if name == "side_effect" and read is not None and around == read and around.child_by_field_name("left") == member:
            continue
        if name != "stop" and not (name == "start" and around.type == "call" and around.parent.type == "expression_statement"):
            return False
    return True


def _hands_on_defaults(parameters: list[tuple[str, str, Node | None]], patch: Patch, context: Context) -> bool:
    """Whether what the function fills in for an argument left out is what the real accessor
    would have: the function hands on all it takes."""
    if all(default is None for *_, default in parameters):
        return True
    found = [
        f[0][1] for path in (context.holders(patch.namespace) if patch.namespace is not None else ())
        if (f := context.definitions(path, patch.name))
    ]
    real = python_fake_answers.parameters(found[0]) if len(found) == 1 and found[0].type == "function_definition" else None
    if real is None:
        return False
    for at, (kind, name, default) in enumerate(parameters):
        if default is None:
            continue
        place = next((i for i, (_, other, _) in enumerate(real) if other == name), None)
        own = real[place][2] if place is not None else None
        if own is None or kind == "" and place != at or (own.type, _text(own)) != (default.type, _text(default)):
            return False
        if default.type not in ("true", "false", "none", "string", "integer", "float"):
            return False
    return True


def _root(node: Node) -> Node:
    while node.parent is not None:
        node = node.parent
    return node


def _same_arguments(call: Node, parameters: list[tuple[str, str]]) -> bool:
    given: list[tuple[str, str]] = []
    for argument in statements(call.child_by_field_name("arguments")):
        if argument.type == "keyword_argument":
            name, value = argument.child_by_field_name("name"), argument.child_by_field_name("value")
            if value.type != "identifier" or _text(name) != _text(value):
                return False
            given.append(("=", _text(value)))
            continue
        stars = {"list_splat": "*", "dictionary_splat": "**"}.get(argument.type, "")
        if stars:
            argument = argument.named_children[0]
        if argument.type != "identifier":
            return False
        given.append((stars, _text(argument)))
    if [n for _, n in sorted(given, key=lambda g: g[1])] != [n for _, n in sorted(parameters, key=lambda p: p[1])]:
        return False
    kinds = dict((n, k) for k, n in parameters)
    placed = [n for k, n in given if k == ""]
    return (
        placed == [n for k, n in parameters if k == ""][: len(placed)]
        and all(k == kinds[n] or k == "=" and kinds[n] == "" for k, n in given)
    )


def _is_set_by_a_module(name: str, root: Node, context: Context) -> bool:
    """Whether the file of ``root``, or a ``conftest.py``, gives the accessor ``name`` another
    value while it is imported: what a test takes for the real one is that then."""

    def sets(held: Node) -> bool:
        for _, node, _ in patches._resets(held, frozenset({name})):
            left = node.child_by_field_name("left") if node.type == "assignment" else None
            if next(functions_around(node), None) is None and (left is None or left.type != "identifier"):
                return True
        return False

    if (name, "conftest") not in context.told:
        context.told[name, "conftest"] = any(
            sets(file.root) for path, text in context.sources()
            if Path(path).name == "conftest.py" and name in text and (file := context.reach.file(path)) is not None
        )
    if (name, root.text) not in context.told:  # root-text-ok: compared whole, no offsets
        context.told[name, root.text] = sets(root)  # root-text-ok: compared whole, no offsets
    return context.told[name, "conftest"] or context.told[name, root.text]  # root-text-ok: compared whole, no offsets


def _is_looked_at_elsewhere(name: str, context: Context) -> bool:
    """Whether a file that nothing shows to be test support, so that its helpers are not
    followed, verifies a mock called ``name``."""
    if (name, "elsewhere") not in context.told:
        looked = re.compile(rf"\b{re.escape(name)}\s*\.\s*(?:assert_\w+|{'|'.join(sorted(patches._VERIFYING))})\b")
        context.told[name, "elsewhere"] = any(
            looked.search(text) and (file := context.reach.file(at)) is not None and not file.followed
            for at, text in context.sources() if name in text
        )
    return context.told[name, "elsewhere"]


def _taken(function: Node) -> Node | None:
    """The ``real = features.has`` that the callee ``function`` is given by."""
    bound = [
        n for n in names_of(_root(function), _text(function))
        if n.parent.type not in ("dotted_name", "aliased_import") and not patches._loaded(n)
    ]
    given = bound[0].parent if len(bound) == 1 else None
    return given if given is not None and given.type == "assignment" else None


def _taken_by(assignment: Node, name: str) -> bool:
    """Whether ``assignment`` only keeps the accessor ``name``: ``was = features.has``."""
    left, right = assignment.child_by_field_name("left"), assignment.child_by_field_name("right")
    return left.type == "identifier" and right is not None and right.type == "attribute" and (
        _text(right.child_by_field_name("attribute")) == name
    )


_TEAR_DOWNS = ("tearDown", "asyncTearDown", "tearDownClass", "teardown_method", "teardown_class", "teardown")
_MODULE_TEAR_DOWNS = ("teardown_function", "teardown_module", "tearDownModule")


def _family(reach: Reach, file: _File, owner: Node, depth: int = 8) -> list[tuple[_File, Node]] | None:
    """The class ``owner`` and all it is built on but a testing library's classes, or ``None``
    when one of those can't be told."""
    from flag_cleanup.python_test_reach import _LIBRARIES, _SUPPORT, _inner

    found = [(file, owner)]
    for base in statements(_inner(owner).child_by_field_name("superclasses")):
        if _text(base) == "object":
            continue
        if base.type not in ("identifier", "attribute") or not depth:
            return None
        origins = list(reach._named(file, base)) or list(reach._origins(file, _text(base)))
        for origin in origins:
            if isinstance(origin, str):
                if not (_LIBRARIES.search(origin) or _SUPPORT.search(origin)):
                    return None
                continue
            where, statement = origin
            if _inner(statement).type != "class_definition" or _inner(statement).id == _inner(owner).id:
                return None
            more = _family(reach, where, statement, depth - 1)
            if more is None:
                return None
            found += more
        if not origins:
            return None
    return found


def _torn_down(reach: Reach, test: _Test) -> list[_Unit] | None:
    """What may run once ``test`` is over, with a patch it started still in place: ``None``
    when a class it is built on can't be told."""
    from flag_cleanup.python_test_reach import _Unit

    owner = test.unit.owner
    family = _family(reach, *owner) if owner is not None else []
    if family is None:
        return None
    first = [_Unit(f, s, owner) for f, c in family for name in _TEAR_DOWNS for s in f.members(c).get(name, ())]
    for file in {f.path: f for f in (test.unit.file, reach.file(test.path)) if f is not None}.values():
        first += [reach._as_unit(f, s) for name in _MODULE_TEAR_DOWNS for f, s in reach._definitions(file, name)]
    return [u for unit in first for u in reach._all(unit)[0]]


def _is_named_elsewhere(owner: tuple[_File, Node], context: Context) -> bool:
    """Whether any file of the checkout has the name of the class ``owner`` outside that class,
    in whatever way. A class built on it runs the same tests, with what it overrides."""
    from flag_cleanup.python_test_reach import _Texts

    file, cls = owner
    name = _text(cls.child_by_field_name("name"))
    if context.words is None:
        context.words = _Texts(context.sources())
    if any(path != file.path for path in context.words.spelling({name})):
        return True
    around = file.root.text[: cls.start_byte] + b" " + file.root.text[cls.end_byte :]  # root-text-ok: offsets from the root
    return re.search(rf"(?<!\w){re.escape(name)}(?!\w)", around.decode("utf-8", "replace")) is not None


def is_unseen(patch: Patch, path: str, context: Context, reach: Reach | None = None) -> bool:
    """Whether nothing that runs under ``patch``, of the file at ``path``, spells the accessor,
    whatever for: it may look at the mock (``features.has.assert_called_with(...)``). The call
    that patches, the function it hands over and the ``real = features.has`` of that may."""
    from flag_cleanup.python_test_reach import _LIMIT

    reach = reach or context.reach  # of the text `patch` is parsed from
    fake, _ = _fake(patch)
    if fake is None:
        return False
    called = [n.child_by_field_name("function") for n in mock_stubs._walk(fake) if n.type == "call"]
    own = [patch.call, fake, *(t for f in called if f.type == "identifier" and (t := _taken(f)) is not None)]
    around = patch.test.node if patch.test is not None else next(functions_around(patch.call), None)
    name = patch.name
    if patch.assigned and around is not None:  # the ones that keep the real one, and put it back
        own += [n for n in mock_stubs._walk(around) if n.type == "assignment" and (
            n.start_byte in patch.ends or _taken_by(n, name)
        )]

    def spells(node: Node) -> bool:
        if node.type == "identifier":
            return _text(node) == name
        return node.type == "string_content" and _text(node).rpartition(".")[2] == name

    def within(node: Node, held: Node) -> bool:
        return held.start_byte <= node.start_byte and node.end_byte <= held.end_byte

    def is_own(node: Node) -> bool:
        # `as has`, and the one `has.side_effect = fake` that was read.
        held = node.type == "identifier" and _text(node) == patch.binding and patches._is_head(node)
        return any(within(node, o) for o in own) or held and around is not None and within(node, around)

    tests = reach.covered(path, patch)
    owners = {(o[0].path, o[1].start_byte): o for t in tests if (o := t.unit.owner) is not None}
    if any(_is_named_elsewhere(owner, context) for owner in owners.values()):
        return False
    judged: set[tuple] = set()
    for test in tests:
        units, after = reach._may_run(test), _torn_down(reach, test)
        if after is None or len(units) + len(after) > _LIMIT:
            return False
        for unit in [*units, *after]:
            if unit.key not in judged and any(
                spells(node) and not (unit.file.path == path and is_own(node)) for node in mock_stubs._walk(unit.node)
            ):
                return False
            judged.add(unit.key)
    return bool(tests) and not _is_looked_at_elsewhere(name, context)


def hands_on_the_first(patch: Patch) -> bool:
    """Whether every name the function of ``patch`` calls got what it is while its file was
    imported, before any test could put something in the accessor's place."""
    fake, _ = _fake(patch)
    if fake is None:
        return False
    called = {
        _text(f) for n in mock_stubs._walk(fake)
        if n.type == "call" and (f := n.child_by_field_name("function")).type == "identifier"
    }
    return all(
        patches._loaded(n) or next(functions_around(n), None) is None for name in called for n in names_of(_root(fake), name)
    )


def _is_real(function: Node, patch: Patch, fake: Node, context: Context) -> bool:
    """Whether the callee ``function`` is the accessor as it was before the patch."""
    if function.type != "identifier" or patch.namespace is None:
        return False
    root = _root(fake)
    bindings = patches._bindings(root)
    name = _text(function)

    def patched(namespace: str | None) -> bool:
        if namespace is None:
            return False
        return namespace == patch.namespace or bool(context.holders(namespace) & context.holders(patch.namespace))

    bound = [n for n in names_of(root, name) if n.parent.type not in ("dotted_name", "aliased_import") and not patches._loaded(n)]
    if not bound:
        # `from app.features import has as real` keeps the function a patch of the module replaces.
        namespace, _, member = bindings.get(name, "").rpartition(".")
        return member == patch.name and patched(namespace)
    if len(bound) != 1 or name in bindings:
        return False
    given = bound[0].parent
    right = given.child_by_field_name("right") if given.type == "assignment" else None
    if right is None or right.type != "attribute" or given.child_by_field_name("left") != bound[0]:
        return False
    if _text(right.child_by_field_name("attribute")) != patch.name:
        return False
    # Taken before the patch, in a function that surely ran it, or by the module.
    around = next(functions_around(given), None)
    block = given.parent.parent
    if block.type != "module" and (around is None or block != around.child_by_field_name("body")):
        return False
    if around is not None and not (
        around in list(functions_around(patch.call)) and given.end_byte <= patch.call.start_byte
    ):
        return False
    return patched(patches._object_namespace(right.child_by_field_name("object"), bindings))


def override(patch: Patch, path: str, context: Context, values: bool = True) -> Override | None:
    """What ``patch``, of the file at ``path``, is when it overrides only the flags its caller names, else ``None``. What it
    makes of the ``values`` handed over is read on request."""
    if patch.unnamed or patch.name in context.keyed_later:
        return None
    fake, read = _fake(patch)
    parameters = python_fake_answers.parameters(fake) if fake is not None else None
    if not parameters or not _hands_on_defaults(parameters, patch, context):
        return None
    names = [(kind, name) for kind, name, _ in parameters]
    text = _text(_root(fake))

    def real(node: Node) -> bool:
        return _is_real(node.child_by_field_name("function"), patch, fake, context) and _same_arguments(node, names)

    def string(node: Node) -> str | None:
        return context.constant(node, text, path)

    unnamed = python_fake_answers.answers(fake, real, False, context.flag_key, string)
    if unnamed is None or unnamed[0] != {python_fake_answers.REAL}:
        return None
    if not _keeps_its_mock(patch, read) or _is_set_by_a_module(patch.name, _root(fake), context):
        return None
    if not unnamed[1]:
        return Override(asks=False) if not patch.again and not unnamed[3] else None
    if patch.test is not None:
        return None
    named = python_fake_answers.answers(fake, real, True, context.flag_key, string) if values else None
    if named is None or len(named[0]) != 1 or len(named[1]) != 1:
        return Override()
    answer, holder = next(iter(named[0])), next(iter(named[1]))
    if answer is None or named[2] and (answer == HELD or holder.bare or holder.pinned is not None):
        return Override()
    if answer == HELD:
        return Override(next(iter(holder.bare)) if len(holder.bare) == 1 else None, passes=True)
    if answer[0] == "const" and isinstance(answer[1], bool):
        return Override(answer[1], always=None if named[2] else answer[1])
    if answer[0] == "given" and answer[1].function == holder.function and not answer[1].altered:
        taken = [name for _, name, _ in python_fake_answers.parameters(holder.function) or () if name != "self"]
        return Override(beside=(taken.index(answer[1].parameter), answer[1].parameter))
    return Override()


# --- the tests that name the flag ---------------------------------------------------------


class _Spelled:
    """Where test support spells the removed flag's key, and whether with the kept value."""

    def __init__(self, reach: Reach, context: Context) -> None:
        self.reach, self.context = reach, context
        given = re.compile(rf"""(?<![\w.])(\w+)\s*(?::[^=\n]+)?=\s*\(?\s*["']{re.escape(context.flag_key)}["']""")
        self.constants = {
            name for _, text in context.sources() if context.flag_key in text for name in given.findall(text)
        }
        self.near = self._naming()
        self._judged: dict[tuple, bool] = {}
        self._leading: dict[tuple, bool] = {}

    def _naming(self) -> set[str]:
        """The test files that can name the flag, by themselves or by what they use."""
        words = [re.escape(self.context.flag_key), *(rf"\b{re.escape(name)}\b" for name in sorted(self.constants))]

        def files(spelling: re.Pattern[str]) -> list[_File]:
            return [f for path, text in self.context.sources() if spelling.search(text) and (f := self.reach.file(path))]

        # A variable of the application may hold it for a test (`feature(DEFAULTS)`).
        held = {
            name for file in files(re.compile("|".join(words))) if not file.followed
            for name, statement in file.top.items()
            if statement.type == "expression_statement" and re.search("|".join(words), _text(statement))
        }
        spelling = re.compile("|".join([*words, *(rf"\b{re.escape(name)}\b" for name in sorted(held))]))
        support = [file for file in files(spelling) if file.followed]
        at = {
            file.path: [m.start() for m in re.finditer(spelling.pattern.encode(), file.root.text)]  # root-text-ok: offsets from the root
            for file in support
        }

        def holds(unit: _Unit) -> bool:
            return any(unit.node.start_byte <= start < unit.node.end_byte for start in at.get(unit.file.path, ()))

        return {f.path for f in support} | set(
            self.reach.leading([f for f in support if not self.reach.collects(f.path)], holds, set(), [])
        )

    def _spells(self, node: Node, file: _File) -> bool:
        if node.type == "string":
            return python_patches._string(node) == self.context.flag_key
        if node.type == "identifier":
            name = node if patches._is_head(node) else None
        else:
            name = node.child_by_field_name("attribute") if node.type == "attribute" else None
        if name is None or _text(name) not in self.constants:
            return False
        if node.parent.type == "attribute" and node.parent.child_by_field_name("object") == node:
            return False
        text = self.context.before(file.path)
        held = self.context.string(node, text, file.path) if text is not None else None
        return held is None or held == self.context.flag_key

    def _leads(self, call: Node, unit: _Unit, at: tuple[str, int]) -> bool:
        """Whether ``call`` calls the helper that patches at ``at``."""
        from flag_cleanup.python_test_reach import _Unit

        function = call.child_by_field_name("function")
        key = (unit.file.path, function.start_byte, function.end_byte, unit.owner and unit.owner[1].start_byte, at)
        if key not in self._leading:
            found, _ = self.reach._next(_Unit(unit.file, function, unit.owner))
            self.reach._edges.pop(_Unit(unit.file, function, unit.owner).key, None)
            self._leading[key] = any(u.holds(at) for f in found for u in self.reach._all(f)[0])
        return self._leading[key]

    def _keeps(self, node: Node, unit: _Unit, at: tuple[str, int], override: Override) -> bool:
        """Whether the key at ``node`` is handed over with the kept value, or not at all."""
        parent = node.parent
        treatment = self.context.treatment
        if parent.type == "pair" and parent.child_by_field_name("key") == node:
            given = patches._LITERALS.get(parent.child_by_field_name("value").type)
            return override.answers(given) is treatment and self._is_fixed(parent.parent)  # identity: bools
        if parent.type == "assignment" and node in (parent.child_by_field_name("left"), parent.child_by_field_name("right")):
            return True  # a constant: what counts is where it is used
        while parent.type in ("list", "tuple", "set"):
            node, parent = parent, parent.parent
        if parent.type != "argument_list" or not self._leads(parent.parent, unit, at):
            return False
        if override.beside is not None:
            positional, keywords = python_patches._arguments(parent.parent)
            index, name = override.beside
            value = keywords.get(name) or (positional[index] if index < len(positional) else None)
            plain = not any(a.type in ("list_splat", "dictionary_splat") for a in positional)
            return plain and value is not None and patches._LITERALS.get(value.type) is treatment  # identity: bools
        return override.bare is treatment  # identity: bools

    @staticmethod
    def _is_fixed(dictionary: Node) -> bool:
        """Whether a dictionary keeps what it is written with: it goes straight where it is
        used, or into a variable that is only read, or handed on."""
        parent = dictionary.parent
        if parent.type != "assignment":
            return True
        left, scope = parent.child_by_field_name("left"), parent.parent
        while scope.parent is not None and scope.type not in ("function_definition", "class_definition"):
            scope = scope.parent
        if left.type != "identifier":
            return left.type == "attribute"

        def is_meant(use: Node) -> bool:
            """Whether ``use`` reads this variable, not one of that name in a function in between."""
            inner = [f for f in functions_around(use) if f != scope and f.start_byte >= scope.start_byte]
            return not inner if scope.type == "class_definition" else not any(_text(left) in patches._scope_names(f) for f in inner)

        return all(
            use == left or use.parent.type in ("argument_list", "keyword_argument") or python_fake_answers.only_read(use, scope)
            for use in names_of(scope, _text(left)) if is_meant(use)
        )

    def _handed(self, node: Node, unit: _Unit, at: tuple[str, int]) -> bool:
        """Whether ``node`` is in an argument of a call of the helper."""
        while node.parent is not None and node.id != unit.node.id:
            if node.type == "argument_list" and node.parent.type == "call" and self._leads(node.parent, unit, at):
                return True
            node = node.parent
        return False

    def _brought(self, unit: _Unit, at: tuple[str, int]) -> Iterator[tuple[_File, Node]]:
        """The variables of the application that ``unit`` hands to the helper, by an import."""
        for node in patches._references(unit.node):
            if _text(node) not in unit.file.imported or not self._handed(node, unit, at):
                continue
            attribute = node.parent if node.parent is not None and node.parent.type == "attribute" else None
            for path, member in unit.file.imported.get(_text(node), ()):
                if member is None and attribute is not None:
                    member = _text(attribute.child_by_field_name("attribute"))
                other = self.reach.file(path) if member is not None else None
                if other is not None and member in other.top and other.top[member].type == "expression_statement":
                    yield other, other.top[member]

    def overrides(self, unit: _Unit, at: tuple[str, int], override: Override) -> bool:
        """Whether ``unit`` names the flag with anything but the kept value."""
        key = (unit.key, at)
        if key not in self._judged:
            self._judged[key] = self._judge(unit, at, override)
        return self._judged[key]

    def _judge(self, unit: _Unit, at: tuple[str, int], override: Override) -> bool:
        for file, node in [(unit.file, unit.node), *self._brought(unit, at)]:
            for n in mock_stubs._walk(node):
                if n.type in ("string", "identifier", "attribute") and self._spells(n, file) and not self._keeps(n, unit, at, override):
                    return True
        return False


def _label(node: Node, name: str) -> str:
    """``Class.test``, so that a test is told from its namesake in another class."""
    around = node.parent
    while around is not None:
        if around.type == "class_definition":
            name = f"{_text(around.child_by_field_name('name'))}.{name}"
        around = around.parent
    return name


def rows(patched: set[str], context: Context) -> list[tuple[str, str, str]]:
    """A row per test that is still there and names the flag, with anything but the kept value,
    through a helper of one of the files ``patched``. Judged on the files as they were before
    the run, which takes the flag out of what such a test hands over."""
    from flag_cleanup.python_test_reach import Reach

    reach = Reach(context, before=True)
    spelled = _Spelled(reach, context)
    if not spelled.near:
        return []
    repo = Path(context.repo_dir).resolve()
    found: dict[tuple[str, int], tuple[str, str, str]] = {}
    left: dict[str, dict[str, list[tuple[int, int]]]] = {}
    for path in sorted(patched):
        text = context.before(path)
        if text is None:
            continue
        for patch in [*context.patches(text, path), *context.assigned(text, path)]:
            how = override(patch, path, context)
            if how is None or not how.asks:
                continue
            at = (path, patch.call.start_byte)
            for test in reach._with(reach._adopted(path, patch.call), at, spelled.near):
                key = (test.path, test.unit.node.start_byte)
                if key in found or test.path not in spelled.near:
                    continue
                units = reach._may_run(test)
                if not any(u.holds(at) for u in units) or not any(spelled.overrides(u, at, how) for u in units):
                    continue
                name = _label(test.unit.node, test.test.name)
                if test.path not in left:
                    left[test.path] = _still_there(test.path)
                if name in left[test.path] or test.unit.file.path != test.path:
                    found[key] = (os.path.relpath(test.path, repo), OVERRIDING_TEST, name)
    return list(dict.fromkeys(found[k] for k in sorted(found)))


def lines(repo_dir: str, bindings) -> dict[str, tuple[frozenset[int], bool]]:
    """The lines of the tests :func:`rows` listed, by the file as listed, and whether it has others."""
    named: dict[str, set[str]] = {}
    for path, kind, name in bindings:
        if kind == OVERRIDING_TEST:
            named.setdefault(path, set()).add(name)
    told: dict[str, tuple[frozenset[int], bool]] = {}
    for path, names in named.items():
        tests = _still_there(str(Path(repo_dir).resolve() / path))
        spans = [span for name in names for span in tests.get(name, ())]
        told[path] = frozenset(line for first, last in spans for line in range(first, last + 1)), bool(tests.keys() - names)
    return told


def _still_there(path: str) -> dict[str, list[tuple[int, int]]]:
    """The tests of a file as it is now, with the first and last line of each."""
    try:
        text = Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return {}
    found: dict[str, list[tuple[int, int]]] = {}
    for test in patches._tests(syntax._parse(text, "python"), path):
        span = test.outer.start_point[0] + 1, test.outer.end_point[0] + 1
        found.setdefault(_label(test.outer, test.name), []).append(span)
    return found
