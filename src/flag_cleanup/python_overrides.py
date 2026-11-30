"""Resolve django-waffle's test pins of the flag: ``override_flag`` and kin.

A Django test states the branch it exercises by pinning the flag, not by
mocking a read:

.. code-block:: python

    @override_flag("new-checkout", active=False)
    def test_old_checkout(self): ...

    with override_flag("new-checkout", active=True):
        ...

``override_switch`` and ``override_sample`` (from ``waffle.testutils``) take
the same ``(name, active)``. What is decided is what :mod:`flag_cleanup.mock_stubs`
decides for a stub. A pin of the KEPT value is dead once the flag is gone: a
decorator's line goes, and a ``with`` hands its body back to the block around
it. A test holding a pin of the REMOVED value is about code this removal
deletes, so the whole test goes, the same thing the fold did to the branch.

A test CLASS decorated with a pin of the removed value runs every test in it
on that value, so the whole class goes, the way a TypeScript ``describe`` or a
Kotlin ``context`` that runs the removed value does. Only a module-level class
the repository spells nowhere else (no subclass, import or other mention: the
class decorator is inherited, so a subclass would run the removed value too and
lose its base), in which no other pin of the flag sets another value (a test
pinning the kept value refuses the class), and, when it holds the module's
only tests, whose module no other file names; any other class pin of the
removed value is left.

A pin this cannot settle is left: one whose value is not a literal, one on a
class this does not delete or in a function that is not a test (a pytest
fixture), and one in a shape this does not read. :func:`refusal_reason` finds what is left after the
transform, and a removed or unknown value there refuses the flag, because a
test still pinned to the removed branch fails once it is gone. A kept-value pin
left over does nothing and is only a remaining mention of the key.
"""

from __future__ import annotations

import os
import re
import subprocess
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

from tree_sitter import Node

from flag_cleanup import mock_stubs, python_patches, source_index, syntax
from flag_cleanup.mock_stubs import STUB, TEST, Removal

#: The pins ``waffle.testutils`` provides, all ``(name, active)``.
_PINS = frozenset({"override_flag", "override_switch", "override_sample"})
_LITERALS = {"true": True, "false": False}


@dataclass
class _Pin:
    #: The decorator, or the ``with_item``.
    node: Node
    call: Node
    #: The value it pins; ``None`` when that is not a literal.
    value: bool | None


@dataclass
class _Test:
    node: Node
    name: str
    #: The whole statement, decorators included.
    outer: Node
    pins: list[_Pin] = field(default_factory=list)


def _text(node: Node | None) -> str:
    return "" if node is None else node.text.decode("utf-8", "replace")


def _pin_name(call: Node) -> str | None:
    function = call.child_by_field_name("function")
    if function is None:
        return None
    if function.type == "attribute":
        function = function.child_by_field_name("attribute")
    name = _text(function) if function is not None and function.type == "identifier" else None
    return name if name in _PINS else None


def _pins_key(call: Node, flag_key: str, key_texts: frozenset[str]) -> bool:
    """A pin call whose name argument is this flag's key."""
    if call.type != "call" or _pin_name(call) is None:
        return False
    positional, keywords = python_patches._arguments(call)
    name = positional[0] if positional else keywords.get("name")
    if name is None:
        return False
    if name.type == "string":
        return python_patches._string(name) == flag_key and not _text(name)[:1].lower() in ("f", "b")
    return name.type in ("identifier", "attribute") and _text(name) in key_texts


def _value(call: Node) -> bool | None:
    """What the pin sets, when its call says so as a literal and nothing else
    can change it."""
    positional, keywords = python_patches._arguments(call)
    if len(positional) > 2 or set(keywords) - {"name", "active"}:
        return None
    answer = keywords.get("active") if len(positional) < 2 else positional[1]
    if answer is None or (len(positional) == 2 and "active" in keywords):
        return None
    return _LITERALS.get(answer.type)


def _calls(root: Node, flag_key: str, key_texts: frozenset[str]) -> list[Node]:
    return [n for n in mock_stubs._walk(root) if _pins_key(n, flag_key, key_texts)]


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


def _mentions(text: str, name: str, word: re.Pattern[str], skip: tuple[int, int] | None) -> int:
    """How many times ``text``'s code mentions ``name``: as an identifier, or
    inside a string that is not a docstring. Comments and docstrings only
    describe it; ``skip`` is a byte span not to count (the class itself)."""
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
            count += 0 if docstring else 1
    return count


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


def _spelled_elsewhere(repo_dir: str, name: str, path: str | None, span: tuple[int, int]) -> bool:
    """Whether anything in the checkout names class ``name`` outside ``span``
    of ``path`` (the class, decorators included): a Python file's code (a
    subclass, an import, a string), or any other text file at all
    (:func:`_other_text_files`). A file that cannot be read counts as one."""
    word = re.compile(rf"(?<![\w]){re.escape(name)}(?![\w])")
    own = str(Path(path).resolve()) if path is not None else None
    try:
        python = [Path(f.path) for f in source_index.files(repo_dir, (".py", ".pyi"), with_ignored=True)]
    except ValueError:
        python = [Path(f.path) for f in source_index.files(repo_dir, (".py",), with_ignored=True)]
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
        if _mentions(text, name, word, span if mine else None):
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


def _removed_value_class(
    pin: _Pin, calls: list[Node], tests: dict[int, _Test], treatment: bool, repo_dir: str | None, path: str | None
) -> _Test | None:
    """The test class ``pin`` decorates, when it pins the removed value and
    goes whole (see the module docstring); ``None`` leaves it."""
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
    # Every other pin in it must be the removed value too: a test pinning the
    # kept value (or one this cannot read) is about the branch that stays, and
    # part of it ran the class's removed value, so the class is left.
    if any(p.value is not pin.value for t in inside for p in t.pins):  # identity: bools
        return None
    name = _text(definition.child_by_field_name("name"))
    if not name or _spelled_elsewhere(repo_dir, name, path, (outer.start_byte, outer.end_byte)):
        return None
    # A module whose only tests these are is left with none: a runner told to
    # run it by name (a CI job, a label list) would fail.
    if path is None or (
        all(outer.start_byte <= t.outer.start_byte < outer.end_byte for t in tests.values())
        and _module_named_elsewhere(repo_dir, path)
    ):
        return None
    return _Test(definition, name, outer)


def resolve(
    source: str,
    flag_key: str,
    treatment: bool,
    key_texts: Iterable[str] = (),
    repo_dir: str | None = None,
    path: str | None = None,
) -> tuple[str, list[Removal]]:
    """``source`` with every decidable waffle pin of ``flag_key`` resolved; what went.

    ``repo_dir`` is the checkout, and ``path`` this file in it: a test class
    pinned to the removed value is looked up there before it is deleted, and
    without them none is."""
    if not any(name in source for name in _PINS) or flag_key not in source and not key_texts:
        return source, []
    texts = frozenset(key_texts)
    data = source.encode("utf-8")
    root = syntax._parse(source, "python")
    calls = _calls(root, flag_key, texts)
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
        if node is None:
            continue
        test = _test_owning(call, tests)
        if test is None or (
            node.type == "decorator" and node.parent is not None and node.parent.id != test.outer.id
        ):
            loose.append(_Pin(node, call, _value(call)))
            continue
        test.pins.append(_Pin(node, call, _value(call)))

    # Each kept-value edit beside the line it is reported as.
    stubs: list[tuple[tuple[int, int, bytes], Removal]] = []
    deleted: list[_Test] = []
    for test in tests.values():
        if not test.pins or any(pin.value is None for pin in test.pins):
            continue
        if any(pin.value is not treatment for pin in test.pins):  # identity: bools
            deleted.append(test)
            continue
        kept = [_kept_edit(pin, data) for pin in test.pins]
        if any(edit is None for edit in kept) or python_patches._overlap(kept):
            continue
        stubs += [(edit, Removal(STUB, " ".join(_text(pin.node).split()))) for edit, pin in zip(kept, test.pins)]
    # A class pinned to the removed value runs every test in it on that value,
    # so it goes whole, its tests with it.
    for pin in loose:
        whole = _removed_value_class(pin, calls, tests, treatment, repo_dir, path)
        if whole is not None and not any(t.outer.id == whole.outer.id for t in deleted):
            deleted.append(whole)
    # A test inside another deleted test goes with it, and so does any edit
    # there: overlapping spans would cut the text twice.
    deleted = [
        t for t in deleted
        if not any(o is not t and o.outer.start_byte <= t.outer.start_byte < o.outer.end_byte for o in deleted)  # identity: tests of one list
    ]
    gone = [(t.outer.start_byte, t.outer.end_byte) for t in deleted]
    stubs = [(e, r) for e, r in stubs if not any(a <= e[0] < b for a, b in gone)]
    for pin in loose:
        if pin.value is not treatment or any(a <= pin.node.start_byte < b for a, b in gone):  # identity: bools
            continue
        edit = _kept_edit(pin, data)
        if edit is None or python_patches._overlap([*(e for e, _ in stubs), edit]):
            continue
        stubs.append((edit, Removal(STUB, " ".join(_text(pin.node).split()))))
    edits = [edit for edit, _ in stubs]
    removals = [Removal(TEST, t.name) for t in deleted] + [removal for _, removal in stubs]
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
    source: str, flag_key: str, treatment: bool, key_texts: Iterable[str] = ()
) -> str | None:
    """Why a pin of ``flag_key`` left in ``source`` stops the removal, or ``None``.

    Asked after the transform, of a run that folded a read: a pin of the
    removed value, or of a value that is not a literal, keeps a test on the
    branch that is gone.
    """
    if not any(name in source for name in _PINS):
        return None
    for call in _calls(syntax._parse(source, "python"), flag_key, frozenset(key_texts)):
        value = _value(call)
        if value is treatment:  # identity: bools
            continue
        where = " ".join(_text(call).split())
        what = "the removed value" if value is not None else "a value this run cannot read"
        return (
            f"{where}{_owner(call)} pins the flag to {what} outside a single test this run "
            "can delete, so the tests it covers would fail once the branch is gone"
        )
    return None
