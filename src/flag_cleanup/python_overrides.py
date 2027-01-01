"""Resolve django-waffle's test pins of the flag: ``override_flag`` and kin.

A Django test states the branch it exercises by pinning the flag, not by
mocking a read:

.. code-block:: python

    @override_flag("new-checkout", active=False)
    def test_old_checkout(self): ...

    with override_flag("new-checkout", active=True):
        ...

``override_switch`` and ``override_sample`` (from ``waffle.testutils``) take
the same ``(name, active)``. The name may be a constant instead of a
literal (``@override_flag(KEY, active=False)``): :mod:`flag_cleanup.python_pin_keys`
tells what it holds. What is decided is what :mod:`flag_cleanup.mock_stubs`
decides for a stub. A pin of the KEPT value is dead once the flag is gone: a
decorator's line goes, and a ``with`` hands its body back to the block around
it. A test holding a pin of the REMOVED value is about code this removal
deletes, so the whole test goes, the same thing the fold did to the branch.

A test CLASS decorated with a pin of the removed value runs every test in it
on that value, so the whole class goes, the way a TypeScript ``describe`` or a
Kotlin ``context`` that runs the removed value does. Only a module-level class
the repository spells nowhere else (no subclass, import or other mention: the
class decorator is inherited, so a subclass would run the removed value too and
lose its base), in which every other pin of the flag is on one of its tests
and can be read, and, when it holds the module's only tests, whose module no
other file names; any other class pin of the removed value is left. A test in
it pinning only the kept value, by its own decorators, is about the branch
that stays: it is kept, and the class loses its pin and its other tests, when
:mod:`flag_cleanup.python_override_classes` shows nothing else the class pin
covers can reach the flag; otherwise the class is left. A test pinning the
kept value with a ``with`` in its body ran what is outside that ``with`` on
the removed value: when that may reach the read, the test pinned both values
and goes with the class; when it is inert and the ``with`` sits in a loop over
literal rows, the test is kept like one pinned by its decorator
(:func:`flag_cleanup.python_override_classes.kept_with_shape`).

A pin inside a test whose ``active=`` is a name is read through the rows
that bind it (:mod:`flag_cleanup.python_override_values`): a loop over
literal rows, or the test's parametrization. A test whose rows can pin the
removed value goes whole, as one pinning it literally does; one whose rows
all pin the kept value loses the pin. A pin held as a value in a test (a row
of contexts it enters later) takes the test with it the same way.

A module-level helper pinning the removed value (a ``@contextmanager``
wrapping ``override_flag``) runs that value in every test that calls it. When
the only mentions of the helper in the whole checkout are calls inside this
file's tests, those tests go and the helper, called by nothing left, goes with
them.

A pin this cannot settle is left: one whose value cannot be read, one on a
class this does not delete or in a function that is not a test (a pytest
fixture), and one in a shape this does not read. :func:`refusal_reason` finds what is left after the
transform, and a removed or unknown value there refuses the flag, because a
test still pinned to the removed branch fails once it is gone. A kept-value pin
left over does nothing and is only a remaining mention of the key.
"""

from __future__ import annotations

import ast
import bisect
import os
import re
import subprocess
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from pathlib import Path

from tree_sitter import Node

from flag_cleanup import (
    mock_stubs,
    python_override_classes,
    python_override_values,
    python_patches,
    python_pin_keys,
    source_index,
    syntax,
)
from flag_cleanup.mock_stubs import KEPT_VALUE_TEST, STUB, TEST, TEST_CLASS, Removal

#: The pins ``waffle.testutils`` provides, all ``(name, active)``.
_PINS = python_pin_keys.PINS
_LITERALS = {"true": True, "false": False}


@dataclass
class _Pin:
    #: The decorator, or the ``with_item``.
    node: Node
    call: Node
    #: The value it pins; ``None`` when that is not a literal.
    value: bool | None
    #: Every value it can pin (:mod:`flag_cleanup.python_override_values`);
    #: ``None`` when that cannot be read.
    values: frozenset[bool] | None = None


@dataclass
class _Test:
    node: Node
    name: str
    #: The whole statement, decorators included.
    outer: Node
    pins: list[_Pin] = field(default_factory=list)
    #: For a class deleted whole: what the report says of it.
    whole: python_patches.DeletedClass | None = None
    #: Whether it goes from a class that stays although it set the kept value.
    kept_value: bool = False


def _text(node: Node | None) -> str:
    return "" if node is None else node.text.decode("utf-8", "replace")


def _pin_name(call: Node, aliases: dict[str, str] | None = None) -> str | None:
    """Which pin ``call`` is; ``aliases`` (:func:`python_pin_keys.aliases`) is
    worked out from its file when not given."""
    function = call.child_by_field_name("function")
    if function is None:
        return None
    if function.type == "attribute":
        name = _text(function.child_by_field_name("attribute"))
        return name if name in _PINS else None
    if function.type != "identifier":
        return None
    if aliases is None:
        root = call
        while root.parent is not None:
            root = root.parent
        aliases = python_pin_keys.aliases(root, root.text)  # root-text-ok: searched, never sliced
    return aliases.get(_text(function))


@dataclass(frozen=True)
class _Keyed:
    """How the pins of one file are asked whose they are."""

    flag_key: str
    #: Further spellings of the key there, proven by the cross-file resolution.
    texts: frozenset[str]
    keys: python_pin_keys.PinKeys
    source: str
    path: str | None

    def pins(self, call: Node) -> bool | None:
        """Whether the pin ``call`` names this flag; ``None`` when that is not proven."""
        name = _key_of(call)
        if name is None:
            return None
        if name.type == "string" and _text(name)[:1] in ("'", '"'):
            written = python_patches._string(name)
            if written == self.flag_key or "\\" not in _text(name):
                return written == self.flag_key
        if name.type in ("identifier", "attribute") and _text(name) in self.texts:
            return True
        if name.type == "identifier" and self.keys.another(_text(name)):
            return False
        value = self.keys.value(name, self.source, self.path)
        return None if value is None else value == self.flag_key


def _key_of(call: Node) -> Node | None:
    """The argument a pin takes its name from; ``None`` for none, or a splat."""
    positional, keywords = python_patches._arguments(call)
    name = positional[0] if positional else keywords.get("name")
    return None if name is None or name.type in ("list_splat", "dictionary_splat") else name


def _answer(call: Node) -> Node | None:
    """The expression the pin's call hands ``active``, when nothing else in
    the call can change what it pins."""
    positional, keywords = python_patches._arguments(call)
    if len(positional) > 2 or set(keywords) - {"name", "active"}:
        return None
    if len(positional) == 2 and "active" in keywords:
        return None
    return keywords.get("active") if len(positional) < 2 else positional[1]


def _value(call: Node) -> bool | None:
    """What the pin sets, when its call says so as a literal and nothing else
    can change it."""
    answer = _answer(call)
    return None if answer is None else _LITERALS.get(answer.type)


def _pin_calls(root: Node, keyed: _Keyed) -> tuple[list[Node], list[Node], list[Node]]:
    """The pins of this flag, those not proven to name it or another one, and
    another flag's."""
    data = keyed.source.encode("utf-8")
    aliases = python_pin_keys.aliases(root, data)
    # Only what holds a pin's name is looked into.
    names = re.compile(rb"\b(?:" + "|".join(map(re.escape, aliases)).encode() + rb")\b")
    spelled = [m.start() for m in names.finditer(data)]
    mine: list[Node] = []
    unproven: list[Node] = []
    others: list[Node] = []
    work = [root]
    while work:
        node = work.pop()
        at = bisect.bisect_left(spelled, node.start_byte)
        if at == len(spelled) or spelled[at] >= node.end_byte:
            continue
        work.extend(reversed(node.children))
        if node.type != "call" or _pin_name(node, aliases) is None:
            continue
        pins = keyed.pins(node)
        if pins:
            mine.append(node)
        else:
            (unproven if pins is None else others).append(node)
    return mine, unproven, others


def _with_item_of(call: Node) -> Node | None:
    item = call.parent
    return item if item is not None and item.type == "with_item" else None


def _decorator_of(call: Node) -> Node | None:
    decorator = call.parent
    return decorator if decorator is not None and decorator.type == "decorator" else None


def _test_owning(node: Node, tests: dict[int, _Test]) -> _Test | None:
    """The test ``node`` is a decorator of, or sits inside."""
    current: Node | None = node
    while current is not None:
        if current.id in tests:
            return tests[current.id]
        if current.type == "decorated_definition":
            inner = current.child_by_field_name("definition")
            if inner is not None and inner.id in tests:
                return tests[inner.id]
        current = current.parent
    return None


def _kept_edit(pin: _Pin, data: bytes) -> tuple[int, int, bytes] | None:
    if pin.node.type == "call":
        return None  # held as a value: nothing to unwrap
    if pin.node.type == "decorator":
        return (
            python_patches._line_start(data, pin.node.start_byte),
            python_patches._line_after(data, pin.node.end_byte),
            b"",
        )
    alias = pin.node.child_by_field_name("value")
    if alias is not None and alias.type == "as_pattern":
        return None
    return python_patches._with_edit(pin.node, data)


def _mentions(
    text: str,
    name: str,
    word: re.Pattern[str],
    skip: tuple[int, int] | None,
    harmless: Callable[[Node], bool] | None = None,
) -> int:
    """How many times ``text``'s code mentions ``name``: as an identifier, or
    inside a string that is not a docstring. Comments and docstrings only
    describe it; ``skip`` is a byte span not to count (the class itself), and
    a string ``harmless`` accepts is not counted either."""
    root = syntax._parse(text, "python")
    if root.has_error:
        return len(word.findall(text))
    count = 0
    for node in mock_stubs._walk(root):
        if skip is not None and skip[0] <= node.start_byte < skip[1]:
            continue
        if node.type == "identifier" and _text(node) == name:
            count += 1
        elif node.type == "string" and word.search(_text(node)):
            parent = node.parent
            docstring = parent is not None and parent.type == "expression_statement" and len(parent.named_children) == 1
            count += 0 if docstring or harmless is not None and harmless(node) else 1
    return count


#: A Python file that is test code: a runner may collect it, and what it spells may select a test.
_TEST_PATH = re.compile(
    r"(?:^|/)(?:tests?|testing)/|(?:^|/)(?:test_|tests_)[^/]*\.py$|_tests?\.py$|(?:^|/)tests?\.py$"
    r"|(?:^|/)conftest\.py$"
)


def _names_kept_data(text: str, name: str, kept_data: frozenset[str], gone: frozenset[str]) -> bool:
    """Whether every spelling of class ``name`` in ``text`` is ``name.<ATTR>``
    for a data attribute the class keeps (a whole identifier), and ``text``
    spells no test this removal deletes."""
    if gone and re.search(r"(?<![\w])(?:" + "|".join(re.escape(g) for g in sorted(gone)) + r")(?![\w])", text):
        return False
    found = False
    for match in re.finditer(r"(?<![\w])" + re.escape(name) + r"(?![\w])", text):
        found = True
        after = match.end()
        attribute = re.match(r"\.([A-Za-z_]\w*)", text[after:])
        if attribute is None or attribute.group(1) not in kept_data:
            return False
        if text[after + len(attribute.group(0)) : after + len(attribute.group(0)) + 1] == ".":
            return False
    return found


def _selects_nothing(
    string: Node,
    name: str,
    kept_data: frozenset[str],
    test_file: bool,
    gone: frozenset[str] = frozenset(),
    texts: list[str] | None = None,
    foreign: Callable[[str], bool] | None = None,
) -> bool:
    """Whether every spelling of class ``name`` in ``string`` is followed by
    something that cannot be one of the class's tests: ``.<ATTR>`` for a data
    attribute the class keeps. A formatted string of a file that is not test
    code may also open a placeholder there (``Cls.{registry}``, a message
    naming which registry of the class to edit) only when that is PROVABLY
    no selection: every string it can evaluate to, with the strings it is
    implicitly concatenated with, is a finite set
    (:func:`python_override_classes.formatted_values`), each of them names
    only kept data and no deleted test (``gone``), and its module spells
    nothing that may run a command or a test runner
    (:func:`python_override_classes.runs_commands`). A class that loses only
    some tests is still there for a runner handed its name; only a deleted
    test, a subclass or a lookup of the class by name could go wrong."""
    raw = string.text
    start = next((c for c in string.children if c.type == "string_start"), None)
    formatted = start is not None and b"f" in start.text.lower()
    placeholders = {c.start_byte - string.start_byte for c in string.named_children if c.type == "interpolation"}
    opens = any(
        raw[m.end() : m.end() + 1] == b"." and m.end() + 1 in placeholders
        for m in re.finditer(rb"(?<![\w])" + re.escape(name.encode()) + rb"(?![\w])", raw)
    )
    if not opens:
        return _names_kept_data(raw.decode("utf-8", "replace"), name, kept_data, frozenset())
    if not formatted or test_file:
        return False
    unit = string.parent if string.parent is not None and string.parent.type == "concatenated_string" else string
    values = python_override_classes.formatted_values(unit, texts, foreign)
    if values is None:
        return False
    root = unit
    while root.parent is not None:
        root = root.parent
    if python_override_classes.runs_commands(root):
        return False
    return all(_names_kept_data(v, name, kept_data, gone) for v in values)


#: Text files bigger than this are not read for a class's name.
_MAX_TEXT_BYTES = 1 << 20
_SKIPPED_DIRS = frozenset({".git", "node_modules", ".venv", "venv", "__pycache__", ".tox", ".nox"})
_MARKDOWN = (".md", ".markdown")


def _other_text_files(repo_dir: str) -> list[Path]:
    """Every file of the checkout that is not ignored, not Python and not
    Markdown: anything may name a test class to run (a test selection, a CI
    job, a Dockerfile, a list of labels). git's list, or the directory tree
    when it is not a git checkout. Binaries are skipped by the reader."""
    root = Path(source_index.checkout_root(repo_dir))
    try:
        listed = subprocess.run(
            ["git", "-C", str(root), "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
            capture_output=True, check=True,
        ).stdout
        names = [root / n for n in set(listed.decode("utf-8", "surrogateescape").split("\0")) if n]
    except (OSError, subprocess.CalledProcessError):
        names = []
        for directory, subdirectories, files in os.walk(root):
            subdirectories[:] = [d for d in subdirectories if d not in _SKIPPED_DIRS]
            names += [Path(directory) / f for f in files]
    return sorted(p for p in names if p.suffix not in (".py", ".pyi", *_MARKDOWN))


def _read_text(file: Path) -> str | None:
    """``file``'s text, or ``None`` for a binary or one over
    :data:`_MAX_TEXT_BYTES`. Raises ``OSError`` when it cannot be read."""
    if file.stat().st_size > _MAX_TEXT_BYTES:
        return None
    raw = file.read_bytes()
    if b"\0" in raw[:8192]:
        return None
    return raw.decode("utf-8", "replace")


def _spelled_elsewhere(
    repo_dir: str,
    name: str,
    path: str | None,
    span: tuple[int, int],
    kept_data: frozenset[str] | None = None,
    gone: frozenset[str] = frozenset(),
) -> bool:
    """Whether anything in the checkout names class ``name`` outside ``span``
    of ``path`` (the class, decorators included): a Python file's code (a
    subclass, an import, a string), or any other text file at all
    (:func:`_other_text_files`). A file that cannot be read counts as one.
    ``kept_data`` (a class that stays, losing some tests) holds its data
    attributes: a Python string naming only those, or a placeholder after the
    class (:func:`_selects_nothing`), is not counted."""
    word = re.compile(rf"(?<![\w]){re.escape(name)}(?![\w])")
    own = str(Path(path).resolve()) if path is not None else None
    root_dir = Path(source_index.checkout_root(repo_dir)).resolve()
    try:
        python = [Path(f.path) for f in source_index.files(repo_dir, (".py", ".pyi"), with_ignored=True)]
    except ValueError:
        python = [Path(f.path) for f in source_index.files(repo_dir, (".py",), with_ignored=True)]
    # Every Python text, for a placeholder free in its function
    # (:func:`python_override_classes.formatted_values`).
    texts: list[str] = []
    for file in python:
        try:
            texts.append(file.read_text(encoding="utf-8"))
        except FileNotFoundError:
            continue
        except (OSError, UnicodeDecodeError):
            return True
    # For a placeholder another file only reads as `module.NAME`
    # (:func:`python_override_classes._attribute_loads_only`).
    checkout = python_override_classes._Checkout(repo_dir)
    for file in python:
        try:
            text = file.read_text(encoding="utf-8")
        except FileNotFoundError:
            continue  # listed but gone from the worktree
        except (OSError, UnicodeDecodeError):
            return True
        if not word.search(text):
            continue
        mine = own is not None and str(file.resolve()) == own
        harmless = None
        if kept_data is not None:
            try:
                relative = file.resolve().relative_to(root_dir).as_posix()
            except ValueError:
                relative = file.as_posix()
            test_file = _TEST_PATH.search(relative) is not None

            def harmless(node: Node, test_file: bool = test_file, file: Path = file) -> bool:
                return _selects_nothing(
                    node, name, kept_data, test_file, gone, texts,
                    lambda free: python_override_classes._attribute_loads_only(free, str(file), checkout),
                )

        if _mentions(text, name, word, span if mine else None, harmless):
            return True
    for file in _other_text_files(repo_dir):
        try:
            text = _read_text(file)
        except FileNotFoundError:
            continue
        except OSError:
            return True
        if text is not None and word.search(text):
            return True
    return own is None


def _names_spelled_elsewhere(
    repo_dir: str, names: set[str], path: str, spans: list[tuple[int, int]], cls: str
) -> bool:
    """Whether any of ``names`` (tests this removal deletes from class ``cls``)
    is spelled in the checkout outside ``spans`` of ``path`` (their own code):
    in any Python file's text (an identifier, a string, a comment) or any other
    text file. A file that cannot be read counts as one. The name of a ``def``
    is another function's, not a use of the deleted test, unless the class
    around it may inherit from ``cls``
    (:func:`flag_cleanup.python_override_classes.defines_its_own`). A spelling followed by ``.py``
    (``tests/test_v2_pages.py``, a module file) names a module, which cannot
    select a method, so it is not counted; ``Cls.test_x``, ``::test_x`` and
    ``-k test_x`` are."""
    if not names:
        return False
    word = re.compile(
        r"(?<![\w])(?:" + "|".join(re.escape(n) for n in sorted(names)) + r")(?![\w])(?!\.py\b)"
    )
    own = str(Path(path).resolve())
    checkout = python_override_classes._Checkout(repo_dir)
    for f in source_index.files(repo_dir, (".py",), with_ignored=True):
        try:
            data = f.path.read_bytes()
        except FileNotFoundError:
            continue
        except OSError:
            return True
        file = str(f.path.resolve())
        if file == own:
            for start, end in sorted(spans, reverse=True):
                # Blanked, not cut: what is left has to parse.
                data = data[:start] + re.sub(rb"[^\r\n]", b" ", data[start:end]) + data[end:]
        found = [m.start() for m in word.finditer(data.decode("utf-8", "replace"))]
        if found and not python_override_classes.defines_its_own(data, found, file, (own, cls), checkout):
            return True
    for file in _other_text_files(repo_dir):
        try:
            text = _read_text(file)
        except FileNotFoundError:
            continue
        except OSError:
            return True
        if text is not None and word.search(text):
            return True
    return False


def _module_named_elsewhere(repo_dir: str, path: str) -> bool:
    """Whether a non-Python text file of the checkout names test module
    ``path``: by its path from the checkout root (``tests/test_checkout.py``),
    its dotted module (``tests.test_checkout``) or its bare name
    (``test_checkout``). A runner handed a module with no test left fails."""
    root = Path(source_index.checkout_root(repo_dir))
    try:
        relative = Path(path).resolve().relative_to(root.resolve())
    except ValueError:
        return True
    dotted = ".".join(relative.with_suffix("").parts)
    spellings = {relative.as_posix(), dotted, relative.stem}
    word = re.compile(
        r"(?<![\w.])(?:" + "|".join(re.escape(s) for s in sorted(spellings, key=len, reverse=True)) + r")(?![\w])"
    )
    for file in _other_text_files(repo_dir):
        try:
            text = _read_text(file)
        except FileNotFoundError:
            continue
        except OSError:
            return True
        if text is not None and word.search(text):
            return True
    return False


@dataclass
class _Partial:
    """A class pinned to the removed value whose kept-value tests stay: the
    rest of its tests go, and so does the class pin."""

    drop: list[_Test]
    pin: _Pin


def _removed_value_class(
    pin: _Pin,
    calls: list[Node],
    tests: dict[int, _Test],
    treatment: bool,
    repo_dir: str | None,
    path: str | None,
    root: Node | None = None,
    flag_key: str = "",
) -> _Test | _Partial | None:
    """The test class ``pin`` decorates, when it pins the removed value and
    goes whole, or loses every test but those pinned to the kept value (see
    the module docstring); ``None`` leaves it."""
    if repo_dir is None or pin.node.type != "decorator" or pin.value is None or pin.value is treatment:  # identity: bools
        return None
    outer = pin.node.parent
    if outer is None or outer.type != "decorated_definition" or outer.parent is None or outer.parent.type != "module":
        return None
    definition = outer.child_by_field_name("definition")
    if definition is None or definition.type != "class_definition":
        return None
    inside = [t for t in tests.values() if outer.start_byte <= t.outer.start_byte < outer.end_byte]
    pinned = {p.call.id for t in inside for p in t.pins}
    for call in calls:
        if call.id == pin.call.id or not outer.start_byte <= call.start_byte < outer.end_byte:
            continue
        # A pin of the flag outside its tests (a fixture, `setUp`): left, as anywhere.
        if call.id not in pinned:
            return None
    # A pin in it this cannot read leaves the class.
    if any(p.values is None for t in inside for p in t.pins):
        return None
    # A test pinning only the kept value is about the branch that stays, and
    # part of it ran the class's removed value: it stays only when that part
    # is shown not to reach the flag (python_override_classes).
    kept: list[_Test] = []
    # A test whose pin of the kept value is not one of the shapes judged below
    # may have run outside it on the removed value: it may reach the read, and
    # goes with the class (user ruling 2026-12-17), listed in the report.
    reached: list[_Test] = []
    for test in inside:
        if not test.pins or any((not treatment) in p.values for p in test.pins):
            continue
        # The test's own pin must be the class pin's kind: a switch and a flag
        # of one name are two things, and only the pinned one is the read's.
        if path is None or root is None or not all(
            p.node.type in ("decorator", "with_item") and p.value is treatment and _pin_name(p.call) == _pin_name(pin.call)  # identity: bools
            for p in test.pins
        ):
            reached.append(test)
            continue
        if any(p.node.type == "with_item" for p in test.pins):
            # Pinned in its body: what runs outside the `with` ran the class's
            # removed value. A test that read there pinned both values and
            # goes with the class's other tests.
            if any(p.node.type != "with_item" for p in test.pins):
                reached.append(test)
                continue
            shape = python_override_classes.kept_with_shape(
                test.node, [p.node for p in test.pins], definition, root, repo_dir
            )
            if shape == python_override_classes.BOTH:
                continue
            if shape is None:
                reached.append(test)
                continue
        kept.append(test)
    name = _text(definition.child_by_field_name("name"))
    if kept:
        closed = python_override_classes.survivors(
            outer, pin.node, [t.node for t in kept], path, root, repo_dir, frozenset({flag_key})
        )
        # A window this cannot show inert is run by every test of the class,
        # and a kept test whose own window is not closed runs it too: a test
        # that may reach the read goes (user ruling 2026-12-17), and is listed.
        survivors = [t for t in kept if closed is not None and any(t.node.id == c.id for c in closed)]
        reached += [t for t in kept if t not in survivors]
        kept = survivors
    # Everything below judges the FINAL deletion set (after the survivors).
    body = definition.child_by_field_name("body")
    own = [t for t in inside if t not in kept and body is not None and t.outer.parent is not None and t.outer.parent.id == body.id]
    kept_data = frozenset(python_override_classes.class_data(definition)) if kept else None
    if kept:
        # The strings naming the class's data are no selection only while no
        # test this deletes is spelled anywhere else: a runner handed one
        # would then fail.
        if _names_spelled_elsewhere(
            repo_dir, {t.name for t in own if t.name}, path, [(t.outer.start_byte, t.outer.end_byte) for t in own], name
        ):
            kept_data = None
    elif reached and _names_spelled_elsewhere(
        repo_dir, {t.name for t in inside if t.name}, path, [(outer.start_byte, outer.end_byte)], name
    ):
        # A kept-value test the class takes with it, named by a runner elsewhere.
        return None
    if not name or _spelled_elsewhere(
        repo_dir, name, path, (outer.start_byte, outer.end_byte), kept_data,
        frozenset(t.name for t in inside if t not in kept and t.name),
    ):
        return None
    if kept:
        # Only the class's own tests go: a test function nested in a kept
        # test is part of it.
        body = definition.child_by_field_name("body")
        drop = [t for t in inside if t not in kept and body is not None and t.outer.parent is not None and t.outer.parent.id == body.id]
        for test in drop:
            test.kept_value = any(test is r for r in reached)  # identity: the _Test records themselves
        return _Partial(drop, pin)
    # A module whose only tests these are is left with none: a runner told to
    # run it by name (a CI job, a label list) would fail.
    if path is None or (
        all(outer.start_byte <= t.outer.start_byte < outer.end_byte for t in tests.values())
        and _module_named_elsewhere(repo_dir, path)
    ):
        return None
    whole = _Test(definition, name, outer)
    # The class goes whole: every test of it is named, nested classes' too. A
    # `test*` function inside a function is part of that one.
    listed, _ = python_override_classes.class_tests(definition)
    set_kept = {
        python_patches._label(t.node, t.name, definition) for t in reached if not python_patches._in_function(t.node, definition)
    }
    inherited, unread = python_override_classes.inherited_tests(definition, path, root, repo_dir)
    whole.whole = python_patches.DeletedClass(
        python_patches._label(definition, name), listed, [t for t in listed if t in set_kept], inherited, unread
    )
    return whole


#: Decorators a helper may carry and still be called only for what it does.
_HELPER_DECORATORS = frozenset({"contextmanager", "contextlib.contextmanager"})


#: Statements that can pass over what follows them. A nested ``def`` or
#: ``class`` only binds a name (one that raised would have failed the test).
_COMPOUND = frozenset(
    {"if_statement", "for_statement", "while_statement", "try_statement", "with_statement", "match_statement"}
)


def _unconditional(pin: _Pin, function: Node, outer: Node) -> bool:
    """Whether every call of helper ``function`` runs ``pin`` (a ``with``
    item) and, for a ``@contextmanager``, hands control back to the caller
    inside it: the ``with`` is a direct statement of the body, nothing that
    can skip it comes first, and the only ``yield`` is in its body."""
    if pin.node.type != "with_item":
        return False
    statement = pin.node.parent
    while statement is not None and statement.type != "with_statement":
        statement = statement.parent
    body = function.child_by_field_name("body")
    if statement is None or body is None or statement.parent is None or statement.parent.id != body.id:
        return False
    for before in body.named_children:
        if before.id == statement.id:
            break
        if before.type in _COMPOUND or before.type in ("return_statement", "raise_statement"):
            return False
        if any(n.type in ("yield", "await") and n.is_named for n in mock_stubs._walk(before)):
            return False
    yields = [
        n for n in mock_stubs._walk(body)
        if n.type == "yield" and n.is_named and python_override_values._function_of(n) is not None and python_override_values._function_of(n).id == function.id
    ]
    if outer.id != function.id:  # a @contextmanager
        inner = statement.child_by_field_name("body")
        return len(yields) == 1 and inner is not None and python_override_values._inside(yields[0], inner)
    return not yields


def _removed_value_helper(
    pin: _Pin,
    tests: dict[int, _Test],
    treatment: bool,
    repo_dir: str | None,
    path: str | None,
    root: Node,
    source: str,
) -> tuple[_Test, list[_Test]] | None:
    """The module-level helper holding ``pin`` (a removed-value literal) and
    the tests that call it, when every mention of the helper anywhere in the
    checkout is a call inside one of this file's tests: each of them runs the
    removed value, so they go, and the helper, called by nothing left, goes
    with them. ``None`` leaves the pin (and the refusal) as it was."""
    if repo_dir is None or path is None or pin.value is None or pin.value is treatment:  # identity: bools
        return None
    function = pin.call.parent
    while function is not None and function.type != "function_definition":
        if function.type == "class_definition":
            return None
        function = function.parent
    if function is None or function.id in tests:
        return None
    outer = function.parent if function.parent is not None and function.parent.type == "decorated_definition" else function
    if outer.parent is None or outer.parent.type != "module":
        return None
    for decorator in (c for c in outer.children if c.type == "decorator"):
        inner = [c for c in decorator.named_children if c.type != "comment"]
        if len(inner) != 1 or "".join(_text(inner[0]).split()) not in _HELPER_DECORATORS:
            return None
    name = _text(function.child_by_field_name("name"))
    if not name or not _unconditional(pin, function, outer):
        return None
    uses = [
        n for n in mock_stubs._walk(root)
        if n.type == "identifier" and _text(n) == name and not outer.start_byte <= n.start_byte < outer.end_byte
    ]
    callers: dict[int, _Test] = {}
    for use in uses:
        call = use.parent
        if call is None or call.type != "call" or call.child_by_field_name("function") is None or call.child_by_field_name("function").id != use.id:
            return None
        test = _test_owning(use, tests)
        if test is None:
            return None
        callers[test.outer.id] = test
    word = re.compile(rf"(?<![\w]){re.escape(name)}(?![\w])")
    # A string naming it in this file (``__all__``, a patch target) is a use
    # this cannot follow; the calls are the only mentions allowed.
    if not callers or _mentions(source, name, word, (outer.start_byte, outer.end_byte)) != len(uses):
        return None
    if _spelled_elsewhere(repo_dir, name, path, (0, len(source.encode("utf-8")))):
        return None
    # A module left with no test fails a runner told to run it by name.
    if len(callers) == len({t.outer.id for t in tests.values()}) and _module_named_elsewhere(repo_dir, path):
        return None
    return _Test(function, name, outer), list(callers.values())


def resolve(
    source: str,
    flag_key: str,
    treatment: bool,
    key_texts: Iterable[str] = (),
    repo_dir: str | None = None,
    path: str | None = None,
    keys: python_pin_keys.PinKeys | None = None,
) -> tuple[str, list[Removal]]:
    """``source`` with every decidable waffle pin of ``flag_key`` resolved; what went.

    ``repo_dir`` is the checkout, and ``path`` this file in it: a test class
    pinned to the removed value is looked up there before it is deleted, and
    without them none is. ``keys`` tells what a key that is no literal holds
    (:mod:`flag_cleanup.python_pin_keys`), kept by a caller with many files."""
    if not any(name in source for name in _PINS):
        return source, []
    keys = keys or python_pin_keys.PinKeys(flag_key, repo_dir)
    if flag_key not in source and not key_texts and keys.settled(source):
        return source, []
    data = source.encode("utf-8")
    root = keys.root(source)
    calls, unproven, _ = _pin_calls(root, _Keyed(flag_key, frozenset(key_texts), keys, source, path))
    if not calls:
        return source, []
    tests = {
        t.node.id: _Test(t.node, t.name, t.outer) for t in python_patches._tests(root)
    }
    # A pin outside any test (on a class, in a fixture or a helper) cannot
    # take a test with it, so only the kept value is resolved there.
    loose: list[_Pin] = []
    for call in calls:
        node = _decorator_of(call) or _with_item_of(call)
        test = _test_owning(call, tests)
        if node is None:
            # A pin held as a value inside a test (a row of contexts it
            # enters later) can still take the test with it.
            if test is not None:
                value = _value(call)
                test.pins.append(_Pin(call, call, value, _values(call, test, root)))
            continue
        if test is None or (
            node.type == "decorator" and node.parent is not None and node.parent.id != test.outer.id
        ):
            loose.append(_Pin(node, call, _value(call)))
            continue
        test.pins.append(_Pin(node, call, _value(call), _values(call, test, root)))

    # Each kept-value edit beside the line it is reported as.
    stubs: list[tuple[tuple[int, int, bytes], Removal]] = []
    deleted: list[_Test] = []
    for test in tests.values():
        if not test.pins or any(pin.values is None for pin in test.pins):
            continue
        # A pin that can hand the removed value (a literal, or a row of a
        # loop or a parametrization) runs the branch that goes. Rows of a
        # parametrization are tests of their own: only those go when they can.
        if any((not treatment) in pin.values for pin in test.pins):
            rows = _kept_rows(test, treatment, root, data)
            if rows is None:
                deleted.append(test)
            else:
                stubs += rows
            continue
        kept = [_kept_edit(pin, data) for pin in test.pins]
        if any(edit is None for edit in kept) or python_patches._overlap(kept):
            continue
        stubs += [(edit, Removal(STUB, " ".join(_text(pin.node).split()))) for edit, pin in zip(kept, test.pins)]
    # A class pinned to the removed value runs every test in it on that value,
    # so it goes whole, its tests with it.
    helpers: list[_Test] = []
    dropped_class_pins: list[_Pin] = []
    for pin in loose:
        # A pin in the class that may name this flag is one it cannot read.
        doubtful = [
            c for c in unproven
            if pin.node.parent is not None
            and pin.node.parent.start_byte <= c.start_byte < pin.node.parent.end_byte
            and keys.reaches(_key_of(c), source, path)
        ] if pin.node.type == "decorator" and pin.value is (not treatment) else []  # identity: bools
        whole = _removed_value_class(pin, [*calls, *doubtful], tests, treatment, repo_dir, path, root, flag_key)
        if isinstance(whole, _Partial):
            for test in whole.drop:
                if not any(t.outer.id == test.outer.id for t in deleted):
                    deleted.append(test)
            dropped_class_pins.append(whole.pin)
        elif whole is not None and not any(t.outer.id == whole.outer.id for t in deleted):
            deleted.append(whole)
        # A helper pinning the removed value takes every test that calls it,
        # and goes with them.
        found = _removed_value_helper(pin, tests, treatment, repo_dir, path, root, source)
        if found is not None:
            helper, callers = found
            for test in (*callers, helper):
                if not any(t.outer.id == test.outer.id for t in deleted):
                    deleted.append(test)
            helpers.append(helper)
    # A test inside another deleted test goes with it, and so does any edit
    # there: overlapping spans would cut the text twice.
    deleted = [
        t for t in deleted
        if not any(o is not t and o.outer.start_byte <= t.outer.start_byte < o.outer.end_byte for o in deleted)  # identity: tests of one list
    ]
    # Whole lines, decorators included: a stub edit starts at its line's start,
    # before the `@` the test's own span begins at.
    gone = [
        (python_patches._line_start(data, t.outer.start_byte), python_patches._line_after(data, t.outer.end_byte))
        for t in deleted
    ]
    stubs = [(e, r) for e, r in stubs if not any(a <= e[0] < b or a < e[1] <= b for a, b in gone)]
    for pin in loose:
        dropped = any(p is pin for p in dropped_class_pins)  # identity: pins of one list
        if (pin.value is not treatment and not dropped) or any(a <= pin.node.start_byte < b for a, b in gone):  # identity: bools
            continue
        edit = _kept_edit(pin, data)
        if edit is None or python_patches._overlap([*(e for e, _ in stubs), edit]):
            continue
        stubs.append((edit, Removal(STUB, " ".join(_text(pin.node).split()))))
    edits = [edit for edit, _ in stubs]
    # No stub edit may touch a line a deleted test takes: the two would cut the same text.
    if python_patches._overlap([*edits, *((a, b, b"") for a, b in gone)]):
        return source, []
    removals: list[Removal] = []
    for test in deleted:
        if test.whole is not None:
            removals.append(Removal(TEST_CLASS, test.whole.row()))
        elif any(h.outer.id == test.outer.id for h in helpers):
            removals.append(Removal(STUB, f"def {test.name}"))
        else:
            removals.append(
                Removal(KEPT_VALUE_TEST if test.kept_value else TEST, python_patches._label(test.node, test.name))
            )
    removals = python_patches._with_definitions(removals, root, deleted)
    removals += [
        removal
        for i, (_, removal) in enumerate(stubs)
        if not removal.text.startswith("the rows of ") or removal not in [r for _, r in stubs[:i]]
    ]
    if not removals:
        return source, []
    result = source
    # A block every statement of which goes keeps a `pass` in place of its
    # first test: Python has no empty suite.
    emptied: dict[int, _Test] = {}
    by_block: dict[int, list[_Test]] = {}
    for test in deleted:
        if test.outer.parent is not None:
            by_block.setdefault(test.outer.parent.id, []).append(test)
    for tests_in_block in by_block.values():
        block = tests_in_block[0].outer.parent
        statements = [c for c in block.named_children if c.type != "comment"]
        if block.type == "block" and len(statements) == len(tests_in_block):
            first = min(tests_in_block, key=lambda t: t.outer.start_byte)
            emptied[first.outer.id] = first
    # Last first, so every earlier span's offsets still hold.
    spans: list[tuple[int, int, bytes | _Test]] = [
        *edits,
        *(
            _filler(t.outer, data) if t.outer.id in emptied
            else (mock_stubs._with_leading_comments(t.outer, data), t.outer.end_byte, t)
            for t in deleted
        ),
    ]
    for start, end, payload in sorted(spans, key=lambda span: span[0], reverse=True):
        if isinstance(payload, _Test):
            result = _delete_lines(result, start, end)
        else:
            encoded = result.encode("utf-8")
            result = (encoded[:start] + payload + encoded[end:]).decode("utf-8")
    if mock_stubs._parse_errors(syntax._parse(result, "python")) > mock_stubs._parse_errors(root):
        return source, []
    return result, removals


def _filler(outer: Node, data: bytes) -> tuple[int, int, bytes]:
    """The edit replacing ``outer``'s whole lines with a ``pass`` at its indent."""
    start = python_patches._line_start(data, outer.start_byte)
    end = python_patches._line_after(data, outer.end_byte)
    return start, end, data[start : outer.start_byte] + b"pass\n"


def _delete_lines(source: str, start: int, end: int) -> str:
    """``source`` without the whole lines ``start``..``end`` cover, leaving the
    blank lines a formatter would: as many as the wider gap beside it held
    (one between methods, two between top-level definitions), none after a
    block's ``:`` and none at the end of the file."""
    data = source.encode("utf-8")
    start = data.rfind(b"\n", 0, start) + 1
    end = python_patches._line_after(data, max(end - 1, start))
    before = start
    while before > 0:
        previous = data.rfind(b"\n", 0, before - 1) + 1
        if data[previous:before].strip():
            break
        before = previous
    after = end
    while after < len(data):
        following = python_patches._line_after(data, after)
        if data[after:following].strip():
            break
        after = following
    opener = data[:before].rstrip().endswith(b":")
    gap = 0 if opener or after >= len(data) else max(
        data[before:start].count(b"\n"), data[end:after].count(b"\n")
    )
    return (data[:before] + b"\n" * gap + data[after:]).decode("utf-8")


def _kept_rows(
    test: _Test, treatment: bool, root: Node, data: bytes
) -> list[tuple[tuple[int, int, bytes], Removal]] | None:
    """The edits keeping the rows of ``test`` that pin the kept value, when
    its only pin of the flag is a ``with`` handed a parameter whose
    parametrization can drop the others; ``None`` deletes the test."""
    if len(test.pins) != 1 or test.pins[0].node.type != "with_item":
        return None
    pin = test.pins[0]
    rows = python_override_values.row_edits(_answer(pin.call), pin.call, test.node, root, data, not treatment)
    kept = _kept_edit(pin, data)
    if rows is None or kept is None or python_patches._overlap([*rows, kept]):
        return None
    # One row of the report for the rows, however many spans they took.
    report = Removal(STUB, f"the rows of {test.name} passing {not treatment}")
    return [*((edit, report) for edit in rows), (kept, Removal(STUB, " ".join(_text(pin.node).split())))]


def _values(call: Node, test: _Test, root: Node) -> frozenset[bool] | None:
    """Every value ``call`` (a pin in ``test``) can set. A decorator's
    argument is evaluated where the test is defined, so only a literal is
    read there."""
    value = _value(call)
    if value is not None:
        return frozenset({value})
    if _decorator_of(call) is not None:
        return None
    return python_override_values.values(_answer(call), call, test.node, root)


def _owner(node: Node) -> str:
    """`` on class X`` / `` in function f``: where a pin sits, by name rather
    than by line, since the line is the transformed file's and the refusal
    hands the customer's back."""
    current = node.parent
    while current is not None:
        if current.type in ("class_definition", "function_definition"):
            kind = "class" if current.type == "class_definition" else "function"
            return f" in {kind} {_text(current.child_by_field_name('name'))}"
        if current.type == "decorated_definition":
            inner = current.child_by_field_name("definition")
            if inner is not None:
                kind = "class" if inner.type == "class_definition" else "function"
                return f" on {kind} {_text(inner.child_by_field_name('name'))}"
        current = current.parent
    return ""


def refusal_reason(
    source: str,
    flag_key: str,
    treatment: bool,
    key_texts: Iterable[str] = (),
    keys: python_pin_keys.PinKeys | None = None,
    path: str | None = None,
) -> str | None:
    """Why a pin of ``flag_key`` left in ``source`` stops the removal, or ``None``.

    Asked after the transform, of a run that folded a read: a pin of the
    removed value, or of a value that is not a literal, keeps a test on the
    branch that is gone.
    """
    if not any(name in source for name in _PINS):
        return None
    keys = keys or python_pin_keys.PinKeys(flag_key, None)
    calls, _, _ = _pin_calls(syntax._parse(source, "python"), _Keyed(flag_key, frozenset(key_texts), keys, source, path))
    for call in calls:
        value = _value(call)
        if value is treatment:  # identity: bools
            continue
        return _left_reason(call, value)
    return None


def _left_reason(call: Node, value: bool | None) -> str:
    where = " ".join(_text(call).split())
    what = "the removed value" if value is not None else "a value this run cannot read"
    return (
        f"{where}{_owner(call)} pins the flag to {what} outside a single test this run "
        "can delete, so the tests it covers would fail once the branch is gone"
    )


@dataclass(frozen=True)
class Left:
    """A pin the pass left that would keep a test on the removed branch: its
    text, by which it is found again after the transform, what it is on or in
    (:func:`_owner`), and why."""

    text: str
    owner: str
    reason: str


def left(
    source: str, path: str, treatment: bool, keys: python_pin_keys.PinKeys, key_texts: Iterable[str] = ()
) -> list[Left]:
    """The pins of ``source`` whose key is no plain literal and which would
    keep a test on the branch that goes: one proven to name this flag, and one
    that may (:meth:`python_pin_keys.PinKeys.reaches`). Asked before the
    transform, which may delete the constants they name."""
    if keys.settled(source):
        return []
    root = keys.root(source)
    keyed = _Keyed(keys.flag_key, frozenset(key_texts), keys, source, path)
    calls, unproven, others = _pin_calls(root, keyed)
    found = [
        Left(" ".join(_text(call).split()), _owner(call), _left_reason(call, _value(call)))
        for call in calls
        if _value(call) is not treatment  # identity: bools
    ]
    for call in unproven:
        if _value(call) is treatment:  # identity: bools
            continue
        handed = keys.reaches(_key_of(call), source, path)
        if handed and None not in handed and all(_hands_kept(keys, c, call, treatment, source, path) for c in handed):
            continue
        if handed:
            text = " ".join(_text(call).split())
            found.append(Left(text, _owner(call), _doubt(text + _owner(call))))
    written = {(c.start_point[0] + 1, c.start_point[1]) for c in (*calls, *unproven, *others)}
    for call in keys.handed_on(source, path):
        if (call.lineno, call.col_offset) in written:
            continue
        booleans = {n.value for n in ast.walk(call) if isinstance(n, ast.Constant) and isinstance(n.value, bool)}
        if booleans == {treatment}:
            continue
        text = " ".join((ast.get_source_segment(source, call) or "").split())
        found.append(Left(text, "", _doubt(text)))
    return found


def left_in(
    repo_dir: str, treatment: bool, originals: dict[str, str], keys: python_pin_keys.PinKeys
) -> dict[str, list[Left]]:
    """:func:`left` for every file of the checkout, as the test-double pass
    leaves it. ``originals`` holds the customer's text of each file it changed,
    whose lines the reasons give."""
    keys.edited(originals)
    found: dict[str, list[Left]] = {}
    for path, source in keys.pin_files():
        pins = left(source, path, treatment, keys)
        if not pins:
            continue
        before = originals.get(os.path.abspath(path), source)
        lines = _pin_lines(before, keys.root(before), pins)
        found[path] = [
            replace(p, reason=f"line {lines[p.text, p.owner]}: {p.reason}") if (p.text, p.owner) in lines else p
            for p in pins
        ]
    keys.release()
    return found


def _pin_lines(source: str, root: Node, pins: list[Left]) -> dict[tuple[str, str], int]:
    """The first line in ``source`` of the call each of ``pins`` is, by its text and what it is
    on or in (and by its text alone, under ``""``)."""
    wanted = {pin.text for pin in pins}
    starts = "|".join(re.escape(text.split("(")[0].strip()).replace(r"\ ", r"\s*") for text in wanted)
    spelled = [m.start() for m in re.finditer(starts.encode(), source.encode("utf-8"))]
    found: dict[tuple[str, str], int] = {}
    work = [root]
    while work:
        node = work.pop()
        at = bisect.bisect_left(spelled, node.start_byte)
        if at == len(spelled) or spelled[at] >= node.end_byte:
            continue
        work.extend(node.children)
        if node.type == "call" and (text := " ".join(_text(node).split())) in wanted:
            line = node.start_point[0] + 1
            for owner in {_owner(node), ""}:
                found[text, owner] = min(line, found.get((text, owner), line))
    return found


def still_left(path: str, pins: list[Left]) -> str | None:
    """The reason of the first of ``pins`` that ``path`` still holds."""
    try:
        text = " ".join(Path(path).read_text(encoding="utf-8").split())
    except (OSError, UnicodeDecodeError):
        return None
    return next((pin.reason for pin in pins if pin.text in text), None)


def _hands_kept(
    keys: python_pin_keys.PinKeys, handed: ast.Call, pin: Node, treatment: bool, source: str, path: str
) -> bool:
    """Whether ``handed``, a call giving the key to the helper around ``pin``,
    also gives it the kept value for ``active``."""
    value = keys.parameter(handed, _answer(pin), source, path)
    return isinstance(value, ast.Constant) and value.value is treatment  # identity: bools


def _doubt(where: str) -> str:
    return (
        f"{where} may pin this flag, by a name this run cannot settle, to a value other than "
        "the one it keeps, so the tests it covers may fail once the branch is gone"
    )
