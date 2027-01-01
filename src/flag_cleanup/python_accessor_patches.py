"""Decide the test patches of a flag ACCESSOR: ``mock.patch("app.features.has", return_value=False)``.

A Python test often pins a flag by patching the function that reads it, not
the flag:

.. code-block:: python

    with mock.patch("app.views.has", return_value=False):
        assert checkout() == "old"

    @mock.patch.object(features, "has", return_value=True)
    def test_new(self, mock_has): ...

    def test_old(mocker):
        mocker.patch("app.views.has", return_value=False)

Once the run folds ``has("new-checkout")`` to the kept value, a test pinning
the accessor to the removed value runs the branch that stays, and fails. The
patch names no key, though: it answers EVERY key with one value. What may be
decided therefore depends on which reads it reaches.

* **A module's own binding** (``app.views.has``, where ``app/views.py`` imports
  ``has`` and nothing else looks it up there) reaches only that module's calls.
  When every one of them reads this flag, the patch pins this flag and nothing
  else, and it is decided like a waffle pin: a test pinning the removed value
  goes whole, a pin of the kept value is dropped (with the mock parameter it
  injects and the assertions that only verify it).
* **Anywhere else** (the accessor's defining module, a package re-export, an
  object, a library, a module whose calls read other flags too) the patch also
  pins other flags. Deleting the test would drop what it tests about them and
  dropping a kept-value patch would change their value, so neither is done.
  A kept-value patch is left (it still answers this flag the way the fold
  does). A patch of the removed value, one whose value cannot be read
  (``side_effect``, no ``return_value``, a callable) and a kept-value patch
  whose mock the test inspects (``mock_has.assert_called_once_with(...)``,
  which the fold leaves uncalled) refuse the flag.

Only patches the run's folds can reach are judged: a module's binding when that
module's read of the flag folded, anything else when the file holding the
patch folded a read, imports a module that did, or spells the key, or when the
module the patch names made the folded read through that name itself and the test
makes a request through a client. A test
reaching any other folded read only through a chain of imports is not seen; that is
the edge of this check.
"""

from __future__ import annotations

import ast
import fnmatch
import os
import re
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from tree_sitter import Node

from flag_cleanup import (
    mock_stubs,
    python_overrides,
    python_patches,
    python_pin_keys,
    python_sdk_modules,
    rule_synthesis,
    source_index,
    syntax,
)

if TYPE_CHECKING:
    from flag_cleanup.python_test_reach import Reach, _Texts
from flag_cleanup.mock_stubs import STUB, TEST, VERIFICATION, Removal

#: Calls patching a dotted string: ``patch("a.b.has", ...)``.
_STRING_PATCHES = python_patches._PATCHES | python_patches._MOCKER_PATCHES
#: Calls patching an object's attribute: ``patch.object(a.b, "has", ...)``.
_OBJECT_PATCHES = python_patches._OBJECT_PATCHES | frozenset({"mocker.patch.object"})
#: pytest's ``monkeypatch.setattr("a.b.has", f)`` / ``(a.b, "has", f)``.
_SETATTR = frozenset({"monkeypatch.setattr"})
_LITERALS = {"true": True, "false": False}
#: What a patch may say beside ``return_value`` without changing the answer.
_QUIET_KEYWORDS = frozenset({"return_value", "autospec"})

#: A string literal, triple-quoted or not (for cutting strings out of code).
_STRING = re.compile(r"'''[\s\S]*?'''|\"\"\"[\s\S]*?\"\"\"|'(?:\\.|[^'\\\n])*'|\"(?:\\.|[^\"\\\n])*\"")

#: Where a patch reaches.
MODULE = "module"
GLOBAL = "global"


@dataclass
class Patch:
    """One patch of an accessor."""

    #: The decorator, the ``with_item``, the statement (``mocker.patch(...)``,
    #: ``m = mocker.patch(...)``) or, in any other position, the call.
    node: Node
    call: Node
    #: The accessor's name.
    name: str
    #: The dotted name of what the attribute is set on; ``None`` when it
    #: cannot be told.
    namespace: str | None
    #: The answer, when a literal says it and nothing else changes it.
    value: bool | None
    #: Whether the test reads the mock other than to set its answer; ``None``
    #: when the patch injects a mock this cannot find.
    inspected: bool | None
    test: python_patches._Test | None = None
    #: The name the test holds the mock by, when it holds one.
    binding: str | None = None
    #: A shape this may resolve (not ``patch.multiple``, not an f-string target).
    decidable: bool = True
    #: The callable answering for the mock (``side_effect``, a setattr
    #: replacement), when there is one.
    answer: Node | None = None
    #: The one literal it answers for every key (``return_value``), when that
    #: is how it answers.
    constant: bool | None = None

    #: The test may answer the mock again (see :class:`_Configured`).
    reconfigured: bool = True
    #: The call also replaces names it does not spell (``patch.multiple(…, **fakes)``).
    unnamed: bool = False
    #: A replacement handed to ``patch``, or a function or mock of the file's: read to keep a
    #: test, never to delete one.
    replaced: bool = False
    #: The target is put together (``f"{MODULE}.has"``, ``MODULE + ".has"``).
    built: bool = False
    #: Something else sets the accessor's answer again in a test this covers.
    again: bool = False
    #: Test code puts :attr:`given` there itself (:mod:`flag_cleanup.python_assigned_pins`):
    #: ``call`` is the assignment, and the real one is back after those at :attr:`ends`.
    assigned: bool = False
    given: Node | None = None
    ends: frozenset[int] = frozenset()
    #: Where the file puts anything else in the same place, and whether it never puts the real
    #: one back: then the tests after the one that made it run with it too.
    others: frozenset[int] = frozenset()
    leaks: bool = False

    def answer_for(self, key: str) -> bool | None:
        """What this patch answers a read of ``key``; ``None`` when that
        cannot be read."""
        if self.answer is not None:
            return _answer(self.answer, key)
        return self.constant


@dataclass
class Scope:
    kind: str
    #: ``MODULE``: the module file whose own binding is patched.
    module: str | None = None


def _text(node: Node | None) -> str:
    return "" if node is None else node.text.decode("utf-8", "replace")


def accessor_names(accessors: Iterable[str]) -> frozenset[str]:
    """The names a patch of the run's reads spells: the configured accessors
    and the SDK reads the rules know."""
    names = {rule_synthesis.plain_name(a).rsplit(".", 1)[-1] for a in accessors}
    return frozenset(n for n in names | mock_stubs._PROFILES["python"].reads if n.isidentifier())


def keyed_later(accessors: Iterable[str]) -> frozenset[str]:
    """Those of :func:`accessor_names` whose key is not their first argument."""
    return frozenset(name.rsplit(".", 1)[-1] for name, at in rule_synthesis.positions_of(accessors).items() if at != 0)


def _mentions(source: str, names: frozenset[str]) -> bool:
    """Whether ``source`` can hold a patch of one of ``names``: a string
    ending in it, a ``patch.multiple`` keyword, or one handed a dictionary."""
    if not names:
        return False
    alternation = "|".join(re.escape(n) for n in sorted(names))
    if re.search(rf"""["'.](?:{alternation})["']""", source) is not None:
        return True
    return "multiple" in source and re.search(rf"\b(?:{alternation})\s*=|\bmultiple\([^()]*\*\*", source) is not None


# --- imports --------------------------------------------------------------


def _bindings(root: Node, imports: Iterable[Node] | None = None) -> dict[str, str]:
    """``name -> dotted module or object`` for every import binding of the file, whose import
    statements are ``imports`` when a caller has them."""
    found: dict[str, str] = {}
    for node in mock_stubs._walk(root) if imports is None else imports:
        if node.type == "import_statement":
            for child in node.named_children:
                if child.type == "dotted_name":
                    dotted = _text(child)
                    found[dotted.split(".", 1)[0]] = dotted.split(".", 1)[0]
                elif child.type == "aliased_import":
                    alias = child.child_by_field_name("alias")
                    found[_text(alias)] = _text(child.child_by_field_name("name"))
        elif node.type == "import_from_statement":
            module = node.child_by_field_name("module_name")
            if module is None or module.type != "dotted_name":
                continue
            base = _text(module)
            for child in node.children_by_field_name("name"):
                if child.type == "dotted_name":
                    found[_text(child)] = f"{base}.{_text(child)}"
                elif child.type == "aliased_import":
                    alias = child.child_by_field_name("alias")
                    found[_text(alias)] = f"{base}.{_text(child.child_by_field_name('name'))}"
    return found


def _python_files(repo_dir: str) -> list[str]:
    """The checkout's Python files, links followed; each directory's are asked for once."""
    real: dict[str, str] = {}
    found = []
    for f in source_index.files(repo_dir, (".py",)):
        directory, name = os.path.split(str(f.path))
        if directory not in real:
            real[directory] = os.path.realpath(directory)
        path = os.path.join(real[directory], name)
        found.append(os.path.realpath(path) if os.path.islink(path) else path)
    return found


class Modules:
    """The checkout's Python modules by dotted name. A repository's import
    root (``src/``, ``backend/``) is not known, so a module is named from
    every directory that could be one: any that is not itself a package (no
    ``__init__.py``), and the checkout itself for the names no other root has.
    ``app.views`` is ``…/app/views.py`` or
    ``…/app/views/__init__.py`` under such a directory; a bare ``types`` is
    never ``app/inbox/types.py``."""

    def __init__(self, repo_dir: str) -> None:
        self.by_name: dict[str, set[str]] = {}
        root = Path(source_index.checkout_root(repo_dir)).resolve()
        listed: list[tuple[str, ...]] = []
        packages: set[tuple[str, ...]] = set()
        inside = str(root).rstrip(os.sep) + os.sep
        for path in _python_files(repo_dir):
            if not path.startswith(inside):
                continue
            parts = tuple(path.removeprefix(inside).split(os.sep))
            listed.append(parts)
            if parts[-1] == "__init__.py":
                packages.add(parts[:-1])
        packaged: list[tuple[str, str]] = []
        for parts in listed:
            name = [*parts[:-1], parts[-1][: -len(".py")]]
            if name[-1] == "__init__":
                name = name[:-1]
            resolved = inside + os.sep.join(parts)
            for i in range(len(name)):
                if tuple(parts[:i]) in packages:
                    if i == 0:
                        packaged.append((".".join(name), resolved))
                    continue  # inside a package: not an import root
                self.by_name.setdefault(".".join(name[i:]), set()).add(resolved)
        # A checkout with an `__init__.py` at its root is still where its tests run from, but
        # a file a plain import root holds under the same name comes first.
        taken = set(self.by_name)
        for dotted, resolved in packaged:
            if dotted not in taken:
                self.by_name.setdefault(dotted, set()).add(resolved)

    def find(self, dotted: str) -> set[str]:
        return self.by_name.get(dotted, set())


# --- finding patches -----------------------------------------------------------


def _callee(call: Node) -> str:
    return python_patches._callee(call)


def _object_namespace(node: Node, bindings: Mapping[str, str]) -> str | None:
    """The dotted name an object expression of the file means, through its
    imports; ``None`` when it is not one."""
    if node.type == "identifier":
        return bindings.get(_text(node))
    if node.type == "attribute":
        head = node.child_by_field_name("object")
        inner = _object_namespace(head, bindings) if head is not None else None
        attribute = node.child_by_field_name("attribute")
        return None if inner is None or attribute is None else f"{inner}.{_text(attribute)}"
    return None


_MULTIPLE = frozenset({"patch.multiple", "mock.patch.multiple", "unittest.mock.patch.multiple", "mocker.patch.multiple"})
#: Every call that patches something.
_PATCHING = _STRING_PATCHES | _OBJECT_PATCHES | _SETATTR | _MULTIPLE
#: Decorators handing the test positional arguments of their own, ahead of a
#: patch's mock: with one in the stack, which parameter is the mock cannot be told.
_INJECTING = re.compile(r"(?:^|\.)(?:expand|parameterized|data|unpack|idata|file_data|given|named_parameters|parameters)$")
#: Decorators that make a ``test*`` function something other than a test.
_NOT_A_TEST = re.compile(r"(?:^|\.)(?:fixture|yield_fixture|contextmanager|asynccontextmanager)$")


def _canonical(call: Node, bindings: Mapping[str, str]) -> str:
    """``call``'s callee with an alias of the mock module undone:
    ``m.patch`` (``from unittest import mock as m``) is ``mock.patch``,
    ``p.object`` (``from unittest.mock import patch as p``) is ``patch.object``."""
    callee = _callee(call)
    head, dot, rest = callee.partition(".")
    target = bindings.get(head)
    if target in ("unittest.mock", "mock"):
        return "mock" + dot + rest
    if target in ("unittest.mock.patch", "mock.patch"):
        return "patch" + dot + rest
    return callee


def _constant_string(name: Node, root: Node) -> str | None:
    """The string a module-level ``NAME = "..."`` of the file binds ``name`` to."""
    for child in root.named_children:
        if child.type != "expression_statement" or not child.named_children:
            continue
        assignment = child.named_children[0]
        if assignment.type == "assignment" and _text(assignment.child_by_field_name("left")) == _text(name):
            return python_patches._string(assignment.child_by_field_name("right"))
    return None


def _targets(
    call: Node, callee: str, names: frozenset[str], bindings: Mapping[str, str], root: Node,
    string: Callable[[Node], str | None] | None = None,
) -> list[tuple[str, str | None, bool]]:
    """``(accessor, namespace, decidable)`` for each of ``names`` that ``call``
    patches: one, but for ``patch.multiple``. Not decidable: a shape this reads
    only to refuse (``patch.multiple``, a target it cannot spell out)."""
    positional, keywords = python_patches._arguments(call)
    if callee in _MULTIPLE:
        first = positional[0] if positional else keywords.get("target")
        target = None
        if first is not None:
            target = _spelled(first, root, bindings, string) or _object_namespace(first, bindings)
        spread = [name for name in _spread(call, names, root) if name not in keywords] if _splats(call) else []
        return [(name, target, False) for name in [*(k for k in keywords if k in names), *spread]]
    if callee in _STRING_PATCHES or (callee in _SETATTR and len(positional) == 2):
        argument = positional[0] if positional else keywords.get("target")
        if argument is None:
            return []
        target = _spelled(argument, root, bindings, string)
        if target is None:
            # `f"{MODULE}.has"`: the accessor, on something this cannot name.
            text = _text(argument).rstrip("\"')")
            name = text.rsplit(".", 1)[-1]
            built = argument.type in ("string", "concatenated_string", "binary_operator", "call", "parenthesized_expression")
            return [(name, None, False)] if built and "." in text and name in names else []
        if "." not in target:
            return []
        namespace, _, name = target.rpartition(".")
        return [(name, namespace, True)] if name in names else []
    if callee in _OBJECT_PATCHES or (callee in _SETATTR and len(positional) == 3):
        if len(positional) < 2:
            return []
        name = python_patches._string(positional[1])
        if name not in names:
            return []
        return [(name, _object_namespace(positional[0], bindings), True)]
    return []


def _is_built(call: Node, callee: str) -> bool:
    """Whether ``call`` puts its target together, instead of a string or a constant."""
    positional, keywords = python_patches._arguments(call)
    target = positional[0] if positional else keywords.get("target")
    if callee in _OBJECT_PATCHES or callee in _SETATTR and len(positional) == 3 or target is None:
        return False
    return target.type in ("binary_operator", "call") or target.type == "string" and python_patches._string(target) is None


def _spelled(
    node: Node, root: Node, bindings: Mapping[str, str], string: Callable[[Node], str | None] | None, depth: int = 6
) -> str | None:
    """The string ``node`` always is: a literal, a constant of the file or (``string``) of
    another, a module's ``__name__``, and those put together."""
    if depth == 0:
        return None

    def part(inner: Node | None) -> str | None:
        return None if inner is None else _spelled(inner, root, bindings, string, depth - 1)

    parts: list[str | None]
    if node.type == "string":
        plain = python_patches._string(node)
        if plain is not None or _text(node)[:1] not in "fF":
            return plain
        parts = []
        for child in node.named_children:
            if child.type == "string_content":
                parts.append(None if "{{" in _text(child) or "}}" in _text(child) else _text(child))
            elif child.type == "interpolation":
                parts.append(part(child.named_children[0]) if len(child.named_children) == 1 and "=" not in _text(child) else None)
    elif node.type in ("concatenated_string", "parenthesized_expression"):
        parts = [part(c) for c in node.named_children]
    elif node.type == "binary_operator" and _text(node.child_by_field_name("operator")) == "+":
        parts = [part(node.child_by_field_name("left")), part(node.child_by_field_name("right"))]
    elif node.type == "call" and (function := node.child_by_field_name("function")).type == "attribute":
        template = part(function.child_by_field_name("object"))
        positional, keywords = python_patches._arguments(node)
        if _text(function.child_by_field_name("attribute")) != "format" or template is None or keywords:
            return None
        pieces, given = template.split("{}"), [part(p) for p in positional]
        if len(pieces) != len(given) + 1 or any("{" in p or "}" in p for p in pieces) or None in given:
            return None
        parts = [pieces[0], *(x for pair in zip(given, pieces[1:]) for x in pair)]
    elif node.type in ("identifier", "attribute"):
        if node.type == "attribute" and _text(node.child_by_field_name("attribute")) == "__name__":
            return _object_namespace(node.child_by_field_name("object"), bindings)
        found = _constant_string(node, root) if node.type == "identifier" else None
        return found if found is not None or string is None else string(node)
    else:
        return None
    return None if None in parts else "".join(parts)


def _spread(call: Node, names: frozenset[str], root: Node) -> list[str]:
    """Those of ``names`` a call may be handed as ``**fakes``: the keys of the one dictionary
    the file writes out, or all of them when it does not say."""
    found: set[str] = set()
    for argument in call.child_by_field_name("arguments").named_children:
        if argument.type != "dictionary_splat":
            continue
        held = argument.named_children[0]
        if held.type == "identifier":
            given = [n for n in mock_stubs._walk(root) if n.type == "identifier" and n.text == held.text and n.id != held.id]
            stores = [n.parent for n in given if n.parent.type == "assignment" and n.parent.child_by_field_name("left") == n]
            others = [n for n in given if n.parent.type not in ("assignment", "dictionary_splat")]
            held = stores[0].child_by_field_name("right") if len(stores) == 1 and not others else held
        pairs = [c for c in held.named_children if c.type != "comment"] if held is not None and held.type == "dictionary" else [None]
        keys = [python_patches._string(c.child_by_field_name("key")) if c is not None and c.type == "pair" else None for c in pairs]
        if None in keys:
            return sorted(names)
        found |= names & set(keys)
    return sorted(found)


def _function(name: Node) -> Node | None:
    """The one plain ``def`` that the name read at ``name`` can mean: of the module or of a
    function around it, with no decorator, and nothing else in the file binding the name."""
    root = name
    while root.parent is not None:
        root = root.parent
    found = None
    for node in mock_stubs._walk(root):
        if node.type == "wildcard_import":
            return None  # it may bring another function of that name
        if node.type != "identifier" or node.text != name.text or not _is_head(node):
            continue
        parent = node.parent
        if parent is not None and parent.type == "function_definition" and parent.child_by_field_name("name") == node:
            if found is not None or parent.children[0].type == "async" or parent.parent.type == "decorated_definition":
                return None
            found = parent
        elif not _loaded(node):
            return None
    if found is None:
        return None
    scope = found.parent
    if scope.type == "block":
        scope = scope.parent
        if scope.type != "function_definition":
            return None  # a method, or one a condition decides
    return found if scope.start_byte <= name.start_byte < scope.end_byte else None


def _loaded(node: Node) -> bool:
    """Whether the identifier ``node`` is only read: a call's argument or callee, a value."""
    parent = node.parent
    if parent.type in ("argument_list", "return_statement"):
        return True
    if parent.type in ("call", "attribute"):
        return parent.child_by_field_name("function") == node or parent.child_by_field_name("object") == node
    return parent.type in ("keyword_argument", "assignment") and (
        parent.child_by_field_name("value") == node or parent.child_by_field_name("right") == node
    )


def _returned(function: Node) -> Node | None:
    """What ``function`` returns, when that is all its body does."""
    body = function.child_by_field_name("body")
    statements = [c for c in body.named_children if c.type != "comment"]
    if len(statements) == 2 and statements[0].type == "expression_statement" and statements[0].named_children[0].type == "string":
        statements = statements[1:]
    if len(statements) != 1 or statements[0].type != "return_statement" or not statements[0].named_children:
        return None
    return statements[0].named_children[0]


def _mock_answer(call: Node) -> bool | None:
    """What ``mock.Mock(return_value=True)`` answers."""
    root = call
    while root.parent is not None:
        root = root.parent
    head, _, rest = _callee(call).partition(".")
    named = ".".join(p for p in (_bindings(root).get(head, ""), rest) if p)
    if re.fullmatch(r"(?:unittest\.)?mock\.(?:mock\.)?(?:Magic)?Mock", named) is None:
        return None
    positional, keywords = python_patches._arguments(call)
    if positional or set(keywords) != {"return_value"} or _splats(call):
        return None
    return _LITERALS.get(keywords["return_value"].type)


def _answer(node: Node | None, flag_key: str) -> bool | None:
    """What a callable standing in for the accessor answers for ``flag_key``:
    ``lambda *a: False``, or one deciding by its first parameter alone
    (``lambda name: name == "k"``, ``!=``, ``in (...)``, ``not in``); a function of the file
    that does no more than return that; a ``Mock(return_value=False)``.
    ``None`` for anything else."""
    if node is not None and node.type == "call":
        return _mock_answer(node)
    if node is not None and node.type == "identifier":
        node = _function(node)
        body = None if node is None else _returned(node)
    else:
        body = None if node is None or node.type != "lambda" else node.child_by_field_name("body")
    if node is None or body is None:
        return None
    if body.type in _LITERALS:
        return _LITERALS[body.type]
    parameters = node.child_by_field_name("parameters")
    names = [] if parameters is None else [c for c in parameters.named_children if c.type != "comment"]
    if names and names[0].type == "typed_parameter":
        names[0] = names[0].named_children[0]
    if not names or names[0].type != "identifier" or body.type != "comparison_operator":
        return None
    operands = [c for c in body.named_children if c.type != "comment"]
    operators = [_text(c) for c in body.children if not c.is_named]
    operator = " ".join(operators)
    if len(operands) != 2 or operator not in ("==", "!=", "in", "not in"):
        return None
    parameter = _text(names[0])
    left, right = operands
    if operator in ("in", "not in"):
        if left.type != "identifier" or _text(left) != parameter or right.type not in ("tuple", "list", "set"):
            return None
        members = [c for c in right.named_children if c.type != "comment"]
        texts = [python_patches._string(m) for m in members]
        if any(t is None for t in texts):
            return None
        return (flag_key in texts) == (operator == "in")
    if left.type == "identifier" and _text(left) == parameter:
        literal = python_patches._string(right)
    elif right.type == "identifier" and _text(right) == parameter:
        literal = python_patches._string(left)
    else:
        return None
    if literal is None:
        return None
    return (literal == flag_key) == (operator == "==")


#: What reading a mock for a verification looks like.
_VERIFYING = frozenset({"called", "call_count", "call_args", "call_args_list", "mock_calls", "method_calls"})


@dataclass
class _Configured:
    #: The one answer the body gives the mock, when it gives exactly one this reads.
    value: bool | None = None
    #: How many times the body sets ``return_value`` or ``side_effect``.
    count: int = 0
    #: Whether the mock is read any other way.
    inspected: bool = False
    #: The right-hand side of the one answer, when there is one.
    answer: Node | None = None
    #: Whether the mock is used in a way that may answer again
    #: (``configure_mock``, ``reset_mock``, ``setattr``, handed to a call),
    #: not only verified (``assert_*``, ``called``, ``call_args``).
    reconfigured: bool = False


def _configured(test: python_patches._Test | None, binding: str | None, flag_key: str) -> _Configured:
    """What a bound mock's test body does with it: each ``m.return_value =
    <literal>`` / ``m.side_effect = <callable>`` (read by :func:`_answer`), and
    whether the mock is read any other way."""
    found = _Configured()
    if test is None or binding is None:
        return found
    body = test.node.child_by_field_name("body")
    if body is None:
        return found
    values: list[bool | None] = []
    configured = _switches(body, binding)
    for node in mock_stubs._walk(body):
        if node.type == "assignment":
            left = node.child_by_field_name("left")
            if left is not None and left.type == "attribute" and _text(left.child_by_field_name("object")) == binding:
                attribute = _text(left.child_by_field_name("attribute"))
                if attribute in ("return_value", "side_effect"):
                    right = node.child_by_field_name("right")
                    if attribute == "return_value":
                        values.append(_LITERALS.get(right.type) if right is not None else None)
                    else:
                        values.append(_answer(right, flag_key))
                    found.answer = right
                    configured.add(left.child_by_field_name("object").id)
    for node in mock_stubs._walk(body):
        if node.type == "identifier" and _text(node) == binding and node.id not in configured and not _binds(node):
            found.inspected = True
            parent = node.parent
            member = (
                _text(parent.child_by_field_name("attribute"))
                if parent is not None and parent.type == "attribute" and parent.child_by_field_name("object") == node
                else None
            )
            if member is None or not (member.startswith("assert_") or member in _VERIFYING):
                found.reconfigured = True
    found.count = len(values)
    found.value = values[0] if len(values) == 1 else None
    return found


def _switches(body: Node, binding: str) -> set[int]:
    """The uses of a patcher that only start and stop it: ``patcher.start()`` on a line of its
    own, ``patcher.stop()``, ``addCleanup(patcher.stop)``. None when nothing stops it."""
    found: dict[str, set[int]] = {"start": set(), "stop": set()}
    for node in mock_stubs._walk(body):
        if node.type != "attribute" or _text(node.child_by_field_name("object")) != binding:
            continue
        member, around = _text(node.child_by_field_name("attribute")), node.parent
        if member not in found or around is None:
            continue
        alone = around.type == "call" and around.parent is not None and around.parent.type == "expression_statement"
        handed = around.type == "argument_list" and _text(around.parent.child_by_field_name("function")).endswith("addCleanup")
        if alone or member == "stop" and handed:
            found[member].add(node.child_by_field_name("object").id)
    return found["start"] | found["stop"] if found["stop"] else set()


def _binds(node: Node) -> bool:
    """Whether identifier ``node`` is where a patch's mock is bound
    (``with patch(...) as m``, ``m = mocker.patch(...)``), not a use."""
    parent = node.parent
    if parent is not None and parent.type == "as_pattern_target":
        return True
    if parent is not None and parent.type == "assignment" and parent.child_by_field_name("left") == node:
        right = parent.child_by_field_name("right")
        return right is not None and right.type == "call"
    return False


def _stated(call: Node, callee: str, name: str, flag_key: str) -> tuple[bool | None, bool]:
    """``(answer for flag_key, states one)``: what the call itself says the
    patch of ``name`` answers, and whether it says anything at all (``return_value``,
    ``side_effect``, ``new``, a replacement)."""
    positional, keywords = python_patches._arguments(call)
    if callee in _SETATTR:
        return (_answer(positional[-1], flag_key) if positional else None), True
    if callee in _MULTIPLE:
        return _answer(keywords.get(name), flag_key), True
    wanted = 2 if callee in _OBJECT_PATCHES else 1
    says = bool(set(keywords) - {"autospec"}) or len(positional) != wanted
    if (new := _replacement(call, callee)) is not None:
        return (None if set(keywords) - {"new"} else _answer(new, flag_key)), True
    if len(positional) != wanted:
        return None, says
    if set(keywords) - {"autospec"} == {"side_effect"}:
        return _answer(keywords["side_effect"], flag_key), True
    answer = keywords.get("return_value")
    if answer is None or set(keywords) - _QUIET_KEYWORDS:
        return None, says
    return _LITERALS.get(answer.type), True


def _replacement(call: Node, callee: str) -> Node | None:
    """What ``patch`` or ``patch.object`` puts in the accessor's place itself: ``new=``, or
    the argument after the target."""
    positional, keywords = python_patches._arguments(call)
    wanted = 2 if callee in _OBJECT_PATCHES else 1
    if len(positional) == wanted + 1 and "new" not in keywords:
        return positional[wanted]
    return keywords.get("new") if len(positional) == wanted else None


def _answer_node(call: Node, callee: str, name: str) -> Node | None:
    """The callable the call itself answers a read through ``name`` with, if any."""
    positional, keywords = python_patches._arguments(call)
    if callee in _SETATTR:
        return positional[-1] if positional else None
    if callee in _MULTIPLE:
        return keywords.get(name)
    return _replacement(call, callee) or keywords.get("side_effect")


def _is_plain(call: Node, callee: str, name: str) -> bool:
    """Whether the call puts a plain function in the accessor's place, so that there is no
    mock to inspect, wherever the patch is started."""
    given = python_patches._arguments(call)[1].get(name) if callee in _MULTIPLE else _replacement(call, callee)
    return given is not None and (given.type == "lambda" or given.type == "identifier" and _function(given) is not None)


def _splats(call: Node) -> bool:
    """Whether a call is handed keywords it does not spell (``**fakes``)."""
    arguments = call.child_by_field_name("arguments")
    return arguments is not None and any(c.type == "dictionary_splat" for c in arguments.named_children)


def _injects(call: Node, callee: str) -> bool:
    """Whether a decorating patch hands the test a mock: no replacement, or
    ``new=mock.DEFAULT``, which is the same."""
    positional, keywords = python_patches._arguments(call)
    new = keywords.get("new")
    default = new is None or _text(new).rsplit(".", 1)[-1] == "DEFAULT"
    if callee in _OBJECT_PATCHES:
        return len(positional) == 2 and default
    if callee in _STRING_PATCHES:
        return len(positional) == 1 and default
    return False


def _mock_parameter(test: python_patches._Test, decorator: Node, bindings: Mapping[str, str]) -> Node | None:
    """The parameter ``decorator``'s patch hands its mock to. Patches append
    their mocks after the arguments the test is called with, bottom-up, so
    it is counted past the injecting patches below it; any other decorator
    passes its arguments through (``@responses.activate``,
    ``@override_switch``), except one that injects its own
    (``@parameterized.expand``), which leaves it unknown, as does a
    ``patch.multiple`` or a parameter list that is not a plain run of names."""
    decorators = python_patches._decorators(test)
    position = 0
    below = True
    for other in reversed(decorators):
        if other.id == decorator.id:
            below = False
            continue
        call = python_patches._decorator_call(other)
        callee = _canonical(call, bindings) if call is not None else _text(other).lstrip("@").strip()
        if callee in _MULTIPLE:
            return None
        if callee in _STRING_PATCHES | _OBJECT_PATCHES:
            position += below and _injects(call, callee)
        elif callee not in python_patches._DICT_PATCHES and _INJECTING.search(callee.split("(", 1)[0].strip()):
            return None
    parameters = test.node.child_by_field_name("parameters")
    names = [] if parameters is None else [c for c in parameters.named_children if c.type != "comment"]
    owner = test.outer.parent.parent if test.outer.parent is not None else None
    if owner is not None and owner.type == "class_definition":
        names = names[1:]
    if position >= len(names) or any(c.type != "identifier" for c in names[: position + 1]):
        return None
    return names[position]


def _unused_by_class(decorator: Node, tests: list[python_patches._Test], bindings: Mapping[str, str]) -> bool:
    """Whether no test of the class ``decorator`` patches looks at the mock it is handed: the
    only patch on the class, so each gets it as its last parameter. A test the class inherits
    gets it too, so its bases are ``TestCase``s or none."""
    around = decorator.parent
    cls = around.child_by_field_name("definition") if around is not None else None
    if cls is None or cls.type != "class_definition" or sum(c.type == "decorator" for c in around.named_children) != 1:
        return False
    bases = cls.child_by_field_name("superclasses")
    if bases is not None and any(
        not re.match(r"(?:unittest|django|rest_framework)\.", bindings.get(_text(b).split(".", 1)[0], "") + ".") for b in bases.named_children
    ):
        return False
    own = [t for t in tests if cls.start_byte <= t.node.start_byte < cls.end_byte]
    for test in own:
        parameters = test.node.child_by_field_name("parameters")
        names = [c for c in parameters.named_children if c.type != "comment"] if parameters is not None else []
        if len(names) < 2 or any(c.type != "identifier" for c in names):
            return False
        body = test.node.child_by_field_name("body")
        if any(n.type == "identifier" and n.text == names[-1].text for n in mock_stubs._walk(body)):
            return False
    return bool(own)


_DEFAULT_FILES = ("test_*.py", "*_test.py", "test*.py")
_DEFAULT_FUNCTIONS = ("test",)
_collect_config: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {}


def _collection(path: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """``(file patterns, function patterns)`` a runner collects in the
    checkout holding ``path``: pytest's ``python_files``/``python_functions``
    from ``pytest.ini``, ``pyproject.toml``, ``tox.ini`` or ``setup.cfg``,
    beside the defaults (pytest's, and unittest's ``test*.py``)."""
    import configparser
    import tomllib

    root = source_index.checkout_root(os.path.dirname(os.path.abspath(path)))
    if root in _collect_config:
        return _collect_config[root]
    files, functions = list(_DEFAULT_FILES), list(_DEFAULT_FUNCTIONS)
    options: dict[str, str] = {}
    try:
        data = tomllib.loads((Path(root) / "pyproject.toml").read_text(encoding="utf-8"))
        section = data.get("tool", {}).get("pytest", {}).get("ini_options", {})
        options |= {k: " ".join(v) if isinstance(v, list) else str(v) for k, v in section.items()}
    except (OSError, ValueError):
        pass
    for name, section in (("pytest.ini", "pytest"), ("tox.ini", "pytest"), ("setup.cfg", "tool:pytest")):
        parser = configparser.ConfigParser(interpolation=None)
        try:
            parser.read(Path(root) / name, encoding="utf-8")
        except (configparser.Error, UnicodeDecodeError):
            continue
        if parser.has_section(section):
            options |= dict(parser.items(section))
    files += options.get("python_files", "").split()
    functions += options.get("python_functions", "").split()
    _collect_config[root] = (tuple(files), tuple(functions))
    return _collect_config[root]


def _matches(name: str, patterns: Iterable[str]) -> bool:
    """pytest's rule: a pattern with a glob character is a glob, else a prefix."""
    return any(fnmatch.fnmatch(name, p) if any(c in p for c in "*?[") else name.startswith(p) for p in patterns)


def _collected_class(owner: Node) -> bool:
    """Whether a runner collects ``test*`` methods of class ``owner``: not
    one marked ``__test__ = False``, nor (outside unittest) one with an
    ``__init__``."""
    body = owner.child_by_field_name("body")
    bases = _text(owner.child_by_field_name("superclasses"))
    for child in body.named_children if body is not None else ():
        inner = child.child_by_field_name("definition") if child.type == "decorated_definition" else child
        if inner is not None and inner.type == "function_definition" and _text(inner.child_by_field_name("name")) == "__init__":
            if "TestCase" not in bases:
                return False
        if child.type == "expression_statement" and child.named_children:
            assignment = child.named_children[0]
            if (
                assignment.type == "assignment"
                and _text(assignment.child_by_field_name("left")) == "__test__"
                and _text(assignment.child_by_field_name("right")) in ("False", "0")
            ):
                return False
    return True


def _tests(root: Node, path: str | None, bindings: Mapping[str, str] | None = None) -> list[python_patches._Test]:
    """The tests a runner collects from the file at ``path``: in a module
    matching the collected file patterns (:func:`_collection`), a function
    matching the function patterns at module level, or a method of a class
    taking ``self`` (:func:`_collected_class`), that no fixture or
    context-manager decorator (through any alias) turns into something else."""
    if not path:
        return []
    files, functions = _collection(path)
    if not _matches(Path(path).name, [f for f in files if any(c in f for c in "*?[")]):
        return []
    aliases = bindings or {}
    found = []
    for node in mock_stubs._walk(root):
        if node.type != "function_definition" or not _matches(_text(node.child_by_field_name("name")), functions):
            continue
        test = python_patches._test_of(node, _text(node.child_by_field_name("name")))
        decorators = [c for c in test.outer.children if c.type == "decorator"] if test.outer.type == "decorated_definition" else []
        names = [_text(d).lstrip("@").split("(", 1)[0].strip() for d in decorators]
        if any(_NOT_A_TEST.search(aliases.get(n.split(".", 1)[0], n.split(".", 1)[0]) + ("." + n.split(".", 1)[1] if "." in n else "")) or _NOT_A_TEST.search(n) for n in names):
            continue
        parent = test.outer.parent
        if parent is not None and parent.type == "module":
            found.append(test)
            continue
        owner = parent.parent if parent is not None and parent.type == "block" else None
        if owner is None or owner.type != "class_definition" or not _collected_class(owner):
            continue
        parameters = node.child_by_field_name("parameters")
        first = next((c for c in parameters.named_children if c.type != "comment"), None) if parameters is not None else None
        if first is not None and _text(first) == "self":
            found.append(test)
    return found


def _tests_in(path: str) -> bool:
    """Whether a runner collects tests from a file of this name."""
    return _matches(Path(path).name, [f for f in _collection(path)[0] if any(c in f for c in "*?[")])


def _owning_test(node: Node, tests: list[python_patches._Test]) -> python_patches._Test | None:
    """The innermost test whose statement holds ``node``."""
    inside = [t for t in tests if t.outer.start_byte <= node.start_byte < t.outer.end_byte]
    return min(inside, key=lambda t: t.outer.end_byte - t.outer.start_byte) if inside else None


#: Functions that only look at what they are handed.
_LOOKING = re.compile(r"^(?:assert\w*|callable|isinstance|print|repr|id|type|bool)$")


def _resets(root: Node, names: frozenset[str]) -> list[tuple[str, Node, Node | str]]:
    """``(accessor, node, holder)`` for each place that changes what a patched accessor answers
    without going through the name its patch binds: ``views.has.return_value = True``,
    ``views.has = f``, ``views.has.configure_mock(...)``, ``setattr(views, "has", f)``, or a
    hand-off of ``views.has`` itself. ``holder`` is what has the accessor: ``views``."""
    found: list[tuple[str, Node, Node | str]] = []

    def add(held: Node | None, node: Node) -> None:
        if held is None or held.type not in ("identifier", "attribute"):
            return
        name = _text(held if held.type == "identifier" else held.child_by_field_name("attribute"))
        if name in names:
            found.append((name, node, held if held.type == "identifier" else held.child_by_field_name("object")))

    for node in mock_stubs._walk(root):
        if node.type in ("assignment", "augmented_assignment", "delete_statement"):
            for stored in mock_stubs._walk(node.child_by_field_name("left") or node):
                if stored.type == "attribute":
                    answers = _text(stored.child_by_field_name("attribute")) in ("return_value", "side_effect")
                    add(stored.child_by_field_name("object") if answers else stored, node)
                elif stored.type == "subscript":  # `vars(views)["has"] = f`, `views.__dict__["has"] = f`
                    name = python_patches._string(stored.child_by_field_name("subscript"))
                    owner = _namespace_of(stored.child_by_field_name("value"))
                    if name in names and owner is not None:
                        found.append((name, node, owner))
            value = node.child_by_field_name("right")
            if value is not None and value.type == "attribute" and not _only_called(node):
                add(value, node)  # `held = views.has`
        elif node.type == "call":
            function = node.child_by_field_name("function")
            positional, keywords = python_patches._arguments(node)
            member = _text(function.child_by_field_name("attribute")) if function.type == "attribute" else _text(function)
            if function.type == "attribute" and (
                member == "configure_mock" or member == "reset_mock" and (positional or keywords)  # alone, it keeps the answer
            ):
                add(function.child_by_field_name("object"), node)
            elif function.type == "identifier" and member in ("setattr", "delattr") and len(positional) > 1:
                if (name := python_patches._string(positional[1])) in names:
                    found.append((name, node, positional[0]))
            for argument in positional:  # `patch("app.views.has.return_value", True)`
                namespace, _, rest = (python_patches._string(argument) or "").rpartition(".")
                namespace, _, name = namespace.rpartition(".")
                if namespace and name in names and rest in ("return_value", "side_effect"):
                    found.append((name, node, namespace))
            # `patch.dict(views.__dict__, {"has": f})`, `vars(views).update(has=f)`
            for given in [*positional, *([function.child_by_field_name("object")] if function.type == "attribute" else [])]:
                if (owner := _namespace_of(given)) is not None:
                    found += [(name, node, owner) for name in sorted(names & _names_given(node))]
            if not _LOOKING.match(member):
                for argument in [*positional, *keywords.values()]:
                    if argument.type == "attribute":
                        add(argument, node)
    return found


def _only_called(assignment: Node) -> bool:
    """Whether the function ``assignment`` is in does nothing with the local it gives a value but
    call it: ``real = views.has`` with ``real(name)``."""
    scope = assignment
    while scope is not None and scope.type != "function_definition":
        scope = scope.parent
    held = assignment.child_by_field_name("left")
    return scope is not None and held.type == "identifier" and all(
        n == held or n.parent.type == "call" and n.parent.child_by_field_name("function") == n
        for n in mock_stubs._walk(scope) if n.type == "identifier" and n.text == held.text
    )


_SET = re.compile(r"\s*(?:\.\s*(?:return_value|side_effect|configure_mock|reset_mock)\b|=(?!=))")
_ENTRY = re.compile(r"\s*:")
_SET_ITEM = re.compile(r"\[\s*$|(?<![\w.])setattr\([^)]*$")


def _may_set(text: str, name: str) -> bool:
    """Whether ``text`` spells a place that may set what the accessor ``name`` answers:
    ``has.return_value``, ``has =``, ``["has"]``, ``"has":`` or ``setattr(…, "has"``. The name is
    looked for first: a pattern that starts with anything else takes seconds on a large checkout."""
    for found in re.finditer(rf"{re.escape(name)}(?!\w)", text):
        start, end = found.span()
        before, after = text[start - 1 : start], text[end : end + 1]
        if before in ("'", '"') and before and after in ("'", '"') and after:
            if _ENTRY.match(text, end + 1) or _SET_ITEM.search(text[max(0, start - 2000) : start - 1]):
                return True
        elif not (before == "_" or before.isalnum()) and _SET.match(text, end):
            return True
    return False


def _namespace_of(node: Node) -> Node | None:
    """The module or object whose names ``node`` holds: ``views`` of ``vars(views)`` or ``views.__dict__``."""
    if node.type == "call" and _callee(node) == "vars":
        return next(iter(python_patches._arguments(node)[0]), None)
    return node.child_by_field_name("object") if node.type == "attribute" and _text(node).endswith(".__dict__") else None


def _names_given(call: Node) -> set[str]:
    """Every name ``call`` is handed as a string or a keyword, in a dictionary too."""
    arguments = call.child_by_field_name("arguments")
    found = {_text(n.child_by_field_name("name")) for n in mock_stubs._walk(arguments) if n.type == "keyword_argument"}
    return found | {t for n in mock_stubs._walk(arguments) if n.type == "string" and (t := python_patches._string(n)) is not None}


def _may_be_patched(holder: Node | str, patch: Patch, root: Node, bindings: Mapping[str, str], depth: int = 4) -> bool:
    """Whether ``holder`` may be the module ``patch`` replaces the accessor in: an import of
    it, one looked up (``sys.modules[...]``), or a name nothing in the file settles. Not what
    the file makes itself (``thing = Thing()``), nor another module."""
    if patch.namespace is None:
        return True
    last = patch.namespace.rsplit(".", 1)[-1]
    if isinstance(holder, str):
        return holder.rsplit(".", 1)[-1] == last
    if holder.type == "identifier" and _text(holder) == patch.name:
        return bindings.get(patch.name) == f"{patch.namespace}.{patch.name}"  # the accessor itself, imported
    if holder.type == "call":
        return not _callee(holder).rsplit(".", 1)[-1][:1].isupper()
    if holder.type not in ("identifier", "attribute"):
        return holder.type == "subscript"
    dotted = _object_namespace(holder, bindings)
    if dotted is not None:
        return dotted.rsplit(".", 1)[-1] == last
    given = [
        n.child_by_field_name("right") for n in mock_stubs._walk(root)
        if n.type == "assignment" and _text(n.child_by_field_name("left")) == _text(holder)
    ]
    if _text(holder) in ("self", "cls"):
        return False  # `self.has = patcher.start()`
    return not given or depth == 0 or any(v is None or _may_be_patched(v, patch, root, bindings, depth - 1) for v in given)


def patches(
    source: str,
    names: frozenset[str],
    flag_key: str,
    path: str | None = None,
    string: Callable[[Node], str | None] | None = None,
) -> list[Patch]:
    """Every patch of one of ``names`` in ``source`` (the file at ``path``),
    valued for ``flag_key``; ``string`` reads a constant of another file. One whose accessor is
    made to answer again (:func:`_resets`) in a test it covers has no value."""
    if not _mentions(source, names):
        return []
    root = syntax._parse(source, "python")
    bindings = _bindings(root)
    tests = _tests(root, path, bindings)
    found: list[Patch] = []
    for call in mock_stubs._walk(root):
        if call.type != "call":
            continue
        callee = _canonical(call, bindings)
        targets = _targets(call, callee, names, bindings, root, string)
        if not targets:
            continue
        test = _owning_test(call, tests)
        parent = call.parent
        node, binding, injects = call, None, False
        if parent is not None and parent.type == "decorator":
            node = parent
            injects = callee not in _SETATTR and _injects(call, callee)
            if test is not None and parent.parent is not None and parent.parent.id != test.outer.id:
                test = None  # on a class: every method gets it
            elif test is not None and injects:
                parameter = _mock_parameter(test, parent, bindings)
                binding = _text(parameter) if parameter is not None else None
        elif parent is not None and parent.type == "as_pattern" and parent.parent is not None and parent.parent.type == "with_item":
            node = parent.parent
            alias = parent.child_by_field_name("alias")
            binding = _text(alias).strip() if alias is not None else None
            injects = True
        elif parent is not None and parent.type == "with_item":
            node = parent
        elif parent is not None and parent.type == "expression_statement":
            node = parent
        elif (
            parent is not None and parent.type == "assignment" and parent.parent is not None
            and parent.parent.type == "expression_statement"
            and (left := parent.child_by_field_name("left")) is not None and left.type == "identifier"
        ):
            node = parent.parent
            binding = _text(left)
            injects = True
        else:
            # `patcher = patch(...)` on an attribute, `patch(...).start()`, an
            # argument: the mock goes where this does not follow.
            injects = True
        configured = _configured(test, binding, flag_key)
        # A mock handed to code this cannot follow (a class's methods, a
        # fixture's caller) may be inspected anywhere.
        unknown = injects and (binding is None or test is None) and not (
            test is None and node.type == "decorator" and _unused_by_class(node, tests, bindings)
        )
        unnamed = callee in _MULTIPLE and _splats(call)
        for name, namespace, decidable in targets:
            value, says = _stated(call, callee, name, flag_key)
            answer = _answer_node(call, callee, name)
            if configured.count:
                # The body answers too: one answer, and only when the call states
                # none, is read; anything else may answer both values.
                value = configured.value if configured.count == 1 and not says else None
                answer = configured.answer if configured.count == 1 and not says else None
            decides = value is not None and answer is not None and answer.type not in _LITERALS
            hidden = unknown and not (value is not None and _is_plain(call, callee, name))
            found.append(
                Patch(
                    node, call, name, namespace, value, None if hidden else configured.inspected, test, binding,
                    decidable, answer if decides else None, None if decides else value,
                    hidden or configured.reconfigured, unnamed,
                    callee not in _SETATTR | _MULTIPLE and _replacement(call, callee) is not None
                    or answer is not None and answer.type in ("call", "identifier"),
                    _is_built(call, callee),
                )
            )
    if not found:
        return found
    resets = _resets(root, frozenset(p.name for p in found))
    for patch in found if resets else ():
        ids = {t.outer.id for t in ([patch.test] if patch.test is not None else _covered(patch.call, tests))}
        for name, node, holder in resets:
            if name != patch.name or not _may_be_patched(holder, patch, root, bindings):
                continue
            # In a file no runner collects from, no test says which of them meet.
            if not tests or ids & {t.outer.id for t in _covered(node, tests)}:
                patch.value = patch.answer = patch.constant = None
                patch.again = True
    return found


# --- what a patch reaches --------------------------------------------------------


def _key_argument(call: Node, flag_key: str, key_texts: frozenset[str]) -> bool:
    arguments = call.child_by_field_name("arguments")
    for argument in [] if arguments is None else arguments.named_children:
        if argument.type == "keyword_argument":
            argument = argument.child_by_field_name("value")
        if argument is None:
            continue
        if python_patches._string(argument) == flag_key and _text(argument)[:1] in ("'", '"'):
            return True
        if argument.type in ("identifier", "attribute") and _text(argument) in key_texts:
            return True
    return False


@dataclass
class _Binding:
    #: Calls of the name that read this flag.
    keyed: int = 0
    #: Any other use of the name (another key, a callback, a non-literal key).
    other: int = 0
    #: Those of the other uses whose key is a name the module gives the key to somewhere.
    possible: int = 0
    imported: bool = False
    defined: bool = False


def _possible_keys(source: str, flag_key: str) -> frozenset[str]:
    """The names and attributes of ``source`` whose last name it gives the key somewhere."""
    given = re.compile(rf"""(?<![\w.])(\w+)\s*(?::[^=\n]+)?=\s*["']{re.escape(flag_key)}["']""")
    last = frozenset(given.findall(source))
    return frozenset(t for t in re.findall(r"[\w.]+", source) if t.rsplit(".", 1)[-1] in last) if last else frozenset()


def _module_binding(source: str, name: str, flag_key: str, key_texts: frozenset[str]) -> _Binding:
    """How the module ``source`` binds and uses ``name`` at module level."""
    result = _Binding()
    root = syntax._parse(source, "python")
    holders = _possible_keys(source, flag_key)
    for node in mock_stubs._walk(root):
        if node.type == "import_from_statement":
            for child in node.children_by_field_name("name"):
                bound = child.child_by_field_name("alias") if child.type == "aliased_import" else child
                if _text(bound) == name:
                    result.imported = True
            continue
        if node.type == "identifier" and _text(node) == name:
            parent = node.parent
            if parent is None:
                continue
            if parent.type in ("dotted_name", "aliased_import", "attribute") and not (
                parent.type == "attribute" and parent.child_by_field_name("object") == node
            ):
                continue  # an import's spelling, or `x.has`: another object's attribute
            if parent.type in ("function_definition", "class_definition") and parent.child_by_field_name("name") == node:
                result.defined = True
                continue
            if parent.type == "assignment" and parent.child_by_field_name("left") == node:
                result.defined = True
                continue
            if parent.type == "call" and parent.child_by_field_name("function") == node:
                if _key_argument(parent, flag_key, key_texts):
                    result.keyed += 1
                else:
                    result.other += 1
                    result.possible += _key_argument(parent, flag_key, holders)
                continue
            result.other += 1
    return result


def _looked_up_elsewhere(namespace: str, name: str, module: str, sources: Callable[[], Iterable[tuple[str, str]]]) -> bool:
    """Whether another file can reach ``namespace.name`` (``views.has(...)``,
    ``v.has(...)`` after ``from app import views as v``, ``from app.views
    import has``): then a patch of it reaches that file too."""
    last = namespace.rsplit(".", 1)[-1]
    attribute = re.compile(rf"(?<![\w]){re.escape(last)}\s*\.\s*{re.escape(name)}(?![\w])")
    imported = re.compile(rf"from\s+[\w.]*{re.escape(last)}\s+import\b[^\n]*(?<![\w]){re.escape(name)}(?![\w])")
    for path, text in sources():
        if path == module or name not in text or last not in text:
            continue
        code = _STRING.sub('""', text)  # a patch's own target is a string
        if attribute.search(code) or imported.search(code):
            return True
        aliases = [local for local, dotted in _bindings(syntax._parse(text, "python")).items() if dotted == namespace]
        if any(re.search(rf"(?<![\w.]){re.escape(a)}\s*\.\s*{re.escape(name)}(?![\w])", code) for a in aliases):
            return True
    return False


def scope(
    patch: Patch,
    modules: Modules,
    before: Callable[[str], str | None],
    sources: Callable[[], Iterable[tuple[str, str]]],
    flag_key: str,
    key_texts: Callable[[str], frozenset[str]],
) -> tuple[Scope, _Binding | None]:
    """Where ``patch`` reaches, and, for a module's own binding, that
    module's uses of the name (in its text before the run)."""
    if patch.namespace is None:
        return Scope(GLOBAL), None
    found = modules.find(patch.namespace)
    if len(found) != 1:
        return Scope(GLOBAL), None
    module = next(iter(found))
    text = before(module)
    if text is None or module.endswith("__init__.py"):
        return Scope(GLOBAL), None
    binding = _module_binding(text, patch.name, flag_key, key_texts(module))
    if not binding.imported or binding.defined or _looked_up_elsewhere(patch.namespace, patch.name, module, sources):
        return Scope(GLOBAL), None
    return Scope(MODULE, module), binding


def _spells_key(source: str, flag_key: str) -> bool:
    return f'"{flag_key}"' in source or f"'{flag_key}'" in source


def _unit(patch: Patch, root: Node) -> Node:
    """What a patch is judged by: its test, else the function or class it is
    in or on, else the module."""
    if patch.test is not None:
        return patch.test.outer
    current = patch.call.parent
    while current is not None:
        if current.type in ("function_definition", "class_definition"):
            outer = current.parent
            return outer if outer is not None and outer.type == "decorated_definition" else current
        if current.type == "decorated_definition":
            return current
        current = current.parent
    return root


def _relative_files(module: Node, here: Path) -> list[str]:
    """The files the ``.a.b`` of a file in the directory ``here`` can be."""
    text = _text(module)
    dots = len(text) - len(text.lstrip("."))
    directory = here
    for _ in range(dots - 1):
        directory = directory.parent
    rest = [p for p in text[dots:].split(".") if p]
    target = directory.joinpath(*rest)
    return [str(target.with_suffix(".py")) if rest else str(target / "__init__.py"), str(target / "__init__.py")]


def _module_files(statement: Node, path: str, modules: Modules) -> set[str]:
    """The files that ``from module import *`` of the file at ``path`` can take its names from."""
    module = statement.child_by_field_name("module_name")
    if module.type == "relative_import":
        return {f for f in _relative_files(module, Path(path).resolve().parent) if Path(f).is_file()}
    return modules.find(_text(module))


def _imported_names(
    root: Node, path: str, modules: Modules, imports: Iterable[Node] | None = None
) -> dict[str, list[tuple[str, str | None]]]:
    """``local name -> [(module file, member or None)]`` for every import of
    the file: what the name can be (a module, or a member of one). ``from a
    import b`` is both ``a.b`` the module and ``b`` of ``a``."""
    found: dict[str, list[tuple[str, str | None]]] = {}
    here = Path(path).resolve().parent

    def add(local: str, dotted: str | None, member: str | None, files: Iterable[str] = ()) -> None:
        targets = found.setdefault(local, [])
        for f in [*(modules.find(dotted) if dotted else ()), *files]:
            targets.append((f, member))

    for node in mock_stubs._walk(root) if imports is None else imports:
        if node.type == "import_statement":
            for child in node.named_children:
                if child.type == "aliased_import":
                    name = _text(child.child_by_field_name("name"))
                    add(_text(child.child_by_field_name("alias")), name, None)
                elif child.type == "dotted_name":
                    # `import a.b.c` binds `a`; `a.b.c.f(...)` reaches `c`.
                    dotted = _text(child)
                    add(dotted.split(".", 1)[0], dotted, None)
        elif node.type == "import_from_statement":
            module = node.child_by_field_name("module_name")
            if module is None:
                continue
            base = _text(module) if module.type == "dotted_name" else None
            files = _relative_files(module, here) if module.type == "relative_import" else []
            for child in node.children_by_field_name("name"):
                name = child.child_by_field_name("name") if child.type == "aliased_import" else child
                local = child.child_by_field_name("alias") if child.type == "aliased_import" else child
                member = _text(name)
                add(_text(local), base, member, files)
                if base is not None:
                    add(_text(local), f"{base}.{member}", None)
                else:
                    sub = Path(files[-1]).parent / member
                    add(_text(local), None, None, [str(sub.with_suffix(".py")), str(sub / "__init__.py")])
    return found


def _top_level(root: Node) -> dict[str, Node]:
    """Every module-level ``def``, ``class`` and plain ``NAME = ...`` of a
    module, by name (the whole statement, decorators included)."""
    found: dict[str, Node] = {}
    for child in root.named_children:
        inner = child.child_by_field_name("definition") if child.type == "decorated_definition" else child
        if inner is not None and inner.type in ("function_definition", "class_definition"):
            found[_text(inner.child_by_field_name("name"))] = child
        elif child.type == "expression_statement" and child.named_children:
            assignment = child.named_children[0]
            left = assignment.child_by_field_name("left") if assignment.type == "assignment" else None
            if left is not None and left.type == "identifier":
                found[_text(left)] = child
    return found


_BINDING_PARENTS = frozenset({"parameters", "lambda_parameters", "default_parameter", "typed_parameter", "typed_default_parameter", "list_splat_pattern", "dictionary_splat_pattern"})


def _scope_names(function: Node) -> set[str]:
    """The names a function binds itself: its parameters, and what its body
    assigns (``x = ...``, ``for x in``, ``with ... as x``)."""
    names: set[str] = set()
    parameters = function.child_by_field_name("parameters")
    for node in mock_stubs._walk(parameters) if parameters is not None else ():
        if node.type == "identifier" and node.parent is not None and node.parent.type in _BINDING_PARENTS:
            if node.parent.type == "default_parameter" and node.parent.child_by_field_name("value") == node:
                continue
            names.add(_text(node))
    body = function.child_by_field_name("body")
    for node in mock_stubs._walk(body) if body is not None else ():
        target = None
        if node.type in ("assignment", "augmented_assignment"):
            target = node.child_by_field_name("left")
        elif node.type == "for_statement":
            target = node.child_by_field_name("left")
        elif node.type == "as_pattern_target":
            target = node
        if target is not None:
            pending = [target]
            while pending:
                node = pending.pop()
                if node.type == "identifier":
                    names.add(_text(node))
                elif node.type not in ("attribute", "subscript"):  # `views.has = f` binds no `views`
                    pending.extend(node.children)
    return names


def _references(
    node: Node, skip: list[tuple[int, int]] = (), only: Callable[[str], bool] = lambda name: True
) -> Iterable[Node]:
    """The identifiers in ``node`` that refer to something outside it: not
    an attribute's member, a keyword's name, a binding site, nor a name a
    function around it binds itself (a parameter ``checkout`` is not the
    module's ``checkout``). Of the names ``only`` takes, when it is given."""
    scopes: dict[int, set[str]] = {}
    for n in mock_stubs._walk(node):
        if n.type != "identifier" or not _is_head(n) or any(a <= n.start_byte < b for a, b in skip):
            continue
        if not only(_text(n)):
            continue
        parent = n.parent
        if parent is not None and parent.type in _BINDING_PARENTS:
            continue
        if parent is not None and parent.type in ("function_definition", "class_definition") and parent.child_by_field_name("name") == n:
            continue
        local = False
        current = parent
        while current is not None:
            if current.type in ("function_definition", "lambda"):
                if current.id not in scopes:
                    scopes[current.id] = _scope_names(current) if current.type == "function_definition" else {
                        _text(c) for c in mock_stubs._walk(current.child_by_field_name("parameters")) if c.type == "identifier"
                    } if current.child_by_field_name("parameters") is not None else set()
                if _text(n) in scopes[current.id]:
                    local = True
                    break
            if current.id == node.id:
                break
            current = current.parent
        if not local:
            yield n


def _definitions(source: str, name: str) -> list[Node] | None:
    """The module-level definition of ``name`` in ``source``, with every
    other definition of the module it refers to (:func:`_references`),
    transitively (a private helper reading another flag is what the caller
    reads too). ``None`` when the module does not define ``name``."""
    defined = _top_level(syntax._parse(source, "python"))
    if name not in defined:
        return None
    reached: list[Node] = []
    pending = [name]
    seen = {name}
    while pending:
        node = defined[pending.pop()]
        reached.append(node)
        for n in _references(node):
            if _text(n) in defined and _text(n) not in seen:
                seen.add(_text(n))
                pending.append(_text(n))
    return reached


@dataclass
class Context:
    """What the judgement of one run needs, shared by its files."""

    repo_dir: str
    flag_key: str
    treatment: bool
    names: frozenset[str]
    #: absolute path -> the key's spellings there through another file's constant.
    key_texts: Mapping[str, frozenset[str]] = field(default_factory=dict)
    #: absolute path -> its text before this run (files the run changed).
    originals: Mapping[str, str] = field(default_factory=dict)
    #: The accessors whose key is not their first argument.
    keyed_later: frozenset[str] = frozenset()
    #: What :mod:`flag_cleanup.python_flag_overrides` found of an accessor, by question.
    told: dict[tuple, bool] = field(default_factory=dict)
    #: The files of the checkout, asked for the words they spell.
    words: _Texts | None = None
    _modules: Modules | None = None
    _sources: list[tuple[str, str]] | None = None
    _parsed: dict[str, tuple[Node, dict[str, Node], dict[str, list[tuple[str, str | None]]]] | None] = field(
        default_factory=dict
    )
    _receivers: dict[str, list[tuple[str, str]]] | None = None
    _without: dict[tuple[str, str], bool] = field(default_factory=dict)
    _own_texts: dict[str, frozenset[str]] = field(default_factory=dict)
    _again: set[str] | None = None
    _keyed: list[str] | None = None
    _concerned: dict[tuple[str | None, str], bool] = field(default_factory=dict)
    _looked: dict[tuple[str, str | None, str], bool] = field(default_factory=dict)
    _on_objects: dict[tuple[str, str], bool] = field(default_factory=dict)
    _scopes: dict[tuple[str | None, str], tuple[Scope, _Binding | None]] = field(default_factory=dict)
    #: path -> its text before the run, parsed (:mod:`flag_cleanup.python_asserted_reads`).
    trees: dict[str, ast.Module | None] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self._pin_keys = python_pin_keys.PinKeys(self.flag_key, self.repo_dir)
        self._reach: Reach | None = None

    @property
    def reach(self) -> Reach:
        if self._reach is None:
            from flag_cleanup.python_test_reach import Reach  # that module imports this one

            self._reach = Reach(self)
        return self._reach

    @property
    def modules(self) -> Modules:
        if self._modules is None:
            self._modules = Modules(self.repo_dir)
        return self._modules

    def before(self, path: str) -> str | None:
        if path in self.originals:
            return self.originals[path]
        try:
            return Path(path).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return None

    def sources(self) -> list[tuple[str, str]]:
        if self._sources is None:
            self._sources = []
            for path in _python_files(self.repo_dir):
                text = self.before(path)
                if text is not None:
                    self._sources.append((path, text))
        return self._sources

    def string(self, node: Node, text: str, path: str) -> str | None:
        """The string the name or attribute ``node`` of ``text`` always is, when that is proven."""
        return self._pin_keys.value(node, text, path) if node.type in ("identifier", "attribute") else None

    def constant(self, node: Node, text: str, path: str) -> str | None:
        """:meth:`string` of a name that is compared, not handed to a call."""
        return self._pin_keys.constant(node, text, path)

    def patches(self, source: str, path: str) -> list[Patch]:
        """:func:`patches` of the file at ``path``; one in a test that runs a helper of another
        file setting the accessor's answer again has no value."""
        found = patches(source, self.names, self.flag_key, path, lambda node: self.string(node, source, path))
        ran: dict[int, list[tuple[Node, str, Node, Node | str]]] = {}
        for patch in found:
            if patch.test is None or patch.again or not self._set_again() - {path} or not self.concerns(patch):
                continue
            outer = patch.test.outer.id
            if outer not in ran:
                ran[outer] = self.reach.set_again(path, patch.test, self._set_again())
            for root, name, _, holder in ran[outer]:
                if name == patch.name and _may_be_patched(holder, patch, root, _bindings(root)):
                    patch.value = patch.answer = patch.constant = None
                    patch.again = True
        return found

    def assigned(self, source: str, path: str) -> list[Patch]:
        """What the test code ``source`` puts in an accessor's place itself."""
        from flag_cleanup import python_assigned_pins  # that module imports this one

        return python_assigned_pins.pins(source, self.names, self.flag_key, path)

    def keyed(self) -> list[str]:
        """The files that spell the key, by itself or through a constant."""
        if self._keyed is None:
            self._keyed = [p for p, text in self.sources() if p in self.key_texts or _spells_key(text, self.flag_key)]
        return self._keyed

    def _set_again(self) -> set[str]:
        """The files with test support that may set what a patched accessor answers, for a test of another."""
        if self._again is None:
            spelled = [path for path, text in self.sources() if any(_may_set(text, name) for name in self.names)]
            self._again = {path for path in spelled if self._resetting(path) and self.reach.lends(path)}
        return self._again

    def _resetting(self, path: str) -> bool:
        file = self.reach.file(path)
        return file is not None and file.followed and bool(_resets(file.root, self.names))

    def concerns(self, patch: Patch) -> bool:
        """Whether a read of this flag goes through the name ``patch`` replaces, in any file."""
        key = (patch.namespace, patch.name)
        if key not in self._concerned:
            self._concerned[key] = any(self.looks_up(p, patch) for p in self.keyed())
        return self._concerned[key]

    def looks_up(self, module: str, patch: Patch) -> bool:
        """:func:`_looks_up`, once per module and patched name."""
        key = (module, patch.namespace, patch.name)
        if key not in self._looked:
            self._looked[key] = _looks_up(module, patch, self)
        return self._looked[key]

    def through_object(self, module: str, patch: Patch) -> bool:
        """Whether ``module`` may read this flag through an object or a class that ``patch``
        replaces the accessor on (``client.has``, ``Features.has``): one it calls the accessor on
        that is no module, whichever the two are. A patching call is taken so too (:data:`GLOBAL`)."""
        if patch.namespace is None or self.holders(patch.namespace):
            return False
        key = (module, patch.name)
        if key not in self._on_objects:
            self._on_objects[key] = _looks_up(module, patch, self, on_objects=True)
        return self._on_objects[key]

    def holders(self, namespace: str) -> set[str]:
        """The files the dotted ``namespace`` can be: a module, or one another module
        imports (``app.views.features`` after ``from app import features``)."""
        found = self.modules.find(namespace)
        above, _, member = namespace.rpartition(".")
        if found or not above:
            return found
        reached: set[str] = set()
        for path in self.holders(above):
            parsed = self.parsed(path)
            reached |= {f for f, inside in parsed[2].get(member, ()) if inside is None and Path(f).is_file()} if parsed is not None else set()
        return reached

    def texts(self, path: str) -> frozenset[str]:
        """What means the key where ``path`` reads the flag: the constants of other files the
        run resolved, and those of its own (``KEY = "k"``, ``has(KEY)``) that hold it wherever
        an accessor of the file is given them."""
        if path not in self._own_texts:
            known = self.key_texts.get(path, frozenset())
            text = self.before(path)
            held: dict[str, bool] = {}
            for argument in self._named_keys(text) if text is not None and _spells_key(text, self.flag_key) else ():
                spelled = _text(argument)
                held[spelled] = held.get(spelled, True) and self._pin_keys.value(argument, text, path) == self.flag_key
            self._own_texts[path] = known | {t for t, holds in held.items() if holds}
        return self._own_texts[path]

    def _named_keys(self, text: str) -> Iterator[Node]:
        """The names and attributes handed to an accessor in ``text``."""
        for call in mock_stubs._walk(syntax._parse(text, "python")):
            if call.type != "call":
                continue
            function = call.child_by_field_name("function")
            if function is not None and function.type == "attribute":
                function = function.child_by_field_name("attribute")
            if _text(function) not in self.names:
                continue
            positional, keywords = python_patches._arguments(call)
            yield from (a for a in [*positional, *keywords.values()] if a is not None and a.type in ("identifier", "attribute"))

    def scope(self, patch: Patch) -> tuple[Scope, _Binding | None]:
        key = (patch.namespace, patch.name)
        if key not in self._scopes:
            self._scopes[key] = scope(patch, self.modules, self.before, self.sources, self.flag_key, self.texts)
        return self._scopes[key]

    def reads_without(self, module: str, name: str) -> bool:
        """Whether every read of the flag in ``module`` answers the same with ``name``
        patched: each place its text spells the key (a literal, or a constant's name of
        :attr:`key_texts`) is an argument of a known SDK read that does not run ``name``
        (:func:`python_sdk_modules.runs_without`). A read through anything else, a wrapper
        of the repository's included, may reach the patch."""
        key = (module, name)
        if key not in self._without:
            self._without[key] = self._reads_without(module, name)
        return self._without[key]

    def _reads_without(self, module: str, name: str) -> bool:
        text = self.before(module)
        if text is None:
            return False
        root = syntax._parse(text, "python")
        if root.has_error:
            return False
        texts = self.texts(module)
        seen = False
        for node in mock_stubs._walk(root):
            if node.type in ("identifier", "attribute"):
                if _text(node) not in texts:
                    continue
                parent = node.parent
                while parent is not None and parent.type not in ("import_from_statement", "import_statement"):
                    parent = parent.parent
                if parent is not None:
                    continue  # the import that brings the constant in
            elif node.type != "string" or self.flag_key not in _text(node) or python_patches._string(node) not in (self.flag_key, None):
                continue
            holder = node.parent
            if holder is not None and holder.type == "keyword_argument":
                holder = holder.parent
            call = holder.parent if holder is not None and holder.type == "argument_list" else None
            if call is None or call.type != "call" or not python_sdk_modules.runs_without(
                call, name, module, self.repo_dir
            ):
                return False
            seen = True
        return seen

    def parsed(self, module: str) -> tuple[Node, dict[str, Node], dict[str, list[tuple[str, str | None]]]] | None:
        """``(root, top-level definitions, imported names)`` of a module's
        text before the run, cached."""
        if module not in self._parsed:
            text = self.before(module)
            if text is None:
                self._parsed[module] = None
            else:
                root = syntax._parse(text, "python")
                self._parsed[module] = (root, _top_level(root), _imported_names(root, module, self.modules))
        return self._parsed[module]

    def receivers(self) -> dict[str, list[tuple[str, str]]]:
        """``sender class name -> [(module, function)]``: signal receivers
        the repository connects for a sender (``@receiver(post_save,
        sender=Question)``, ``post_save.connect(handler, sender=Question)``),
        by the sender's NAME (a same-named class elsewhere is included too)."""
        if self._receivers is None:
            self._receivers = {}
            decorated = re.compile(r"@\w[\w.]*\([^)]*?\bsender\s*=\s*(\w+)[^)]*\)\s*\n(?:\s*@[^\n]*\n)*\s*(?:async\s+)?def\s+(\w+)")
            connected = re.compile(r"\.connect\(\s*(\w+)\s*,[^)]*?\bsender\s*=\s*(\w+)")
            for path, text in self.sources():
                if "sender" not in text:
                    continue
                for sender, function in decorated.findall(text):
                    self._receivers.setdefault(sender, []).append((path, function))
                for function, sender in connected.findall(text):
                    self._receivers.setdefault(sender, []).append((path, function))
        return self._receivers

    def definitions(self, module: str, member: str, hops: int = 1) -> list[tuple[str, Node]] | None:
        """``[(module, definition)]`` of ``member`` in ``module`` (see
        :func:`_definitions`), following a re-export (``from .impl import
        member``) ``hops`` times; ``None`` when it cannot be found."""
        text = self.before(module)
        if text is None:
            return None
        found = _definitions(text, member)
        if found is not None:
            return [(module, d) for d in found]
        if hops <= 0:
            return None
        imported = _imported_names(syntax._parse(text, "python"), module, self.modules)
        for source, inner in imported.get(member, ()):
            if inner is not None:
                followed = self.definitions(source, inner, hops - 1)
                if followed is not None:
                    return followed
        return None


def candidate_files(repo_dir: str, names: frozenset[str]) -> list[str]:
    """The Python files under ``repo_dir`` that may hold a patch of ``names``."""
    base = str(Path(repo_dir).resolve()).rstrip(os.sep) + os.sep
    found = []
    for path in _python_files(repo_dir):
        if not path.startswith(base):
            continue
        try:
            text = Path(path).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if _mentions(text, names):
            found.append(path)
    return found


# --- the pre-pass: patches of a module's binding that reads only this flag ------


def _used(test: python_patches._Test, patch: Patch) -> bool:
    """Whether ``test`` names ``patch``'s mock anywhere but where it binds it."""
    bound = patch.node.named_children[0].child_by_field_name("left") if patch.node.named_children else None
    return any(
        n.type == "identifier" and _text(n) == patch.binding and (bound is None or n.id != bound.id)
        for n in mock_stubs._walk(test.node)
    )


#: How many definitions the reach of one test may take in before it is
#: given up (and the test is not decided).
_CLOSURE_LIMIT = 4000


@dataclass
class _Closure:
    #: Reads of this flag through the patched names, and the modules they are in.
    keyed: int = 0
    modules: set[str] = field(default_factory=set)
    #: Reads of this flag through an accessor name the test does not patch.
    unpatched: int = 0
    #: The walk stopped at the limit.
    exhausted: bool = False
    #: Other flags' literal keys read through the patched names.
    other_keys: set[str] = field(default_factory=set)


#: Calls on a task function that run it (Celery's ``delay``, ``apply_async``,
#: a signature's ``s``/``si``).
_TASK_CALLS = frozenset({"delay", "apply_async", "s", "si"})


def _definition_of(statement: Node) -> Node:
    inner = statement.child_by_field_name("definition") if statement.type == "decorated_definition" else statement
    return inner if inner is not None else statement


def _resolve(context: Context, module: str, name: str, hops: int = 1) -> tuple[str, Node] | None:
    """``(module, statement)`` of the module-level definition ``name`` means in
    ``module``: its own, or one it imports (a re-export followed ``hops`` times)."""
    parsed = context.parsed(module)
    if parsed is None:
        return None
    _, top, imported = parsed
    if name in top:
        return module, top[name]
    if hops < 0:
        return None
    for source, member in imported.get(name, ()):
        if member is not None:
            found = _resolve(context, source, member, hops - 1)
            if found is not None:
                return found
    return None


def _method(statement: Node, name: str) -> Node | None:
    """Method ``name`` defined in class ``statement`` itself."""
    body = _definition_of(statement).child_by_field_name("body")
    for child in body.named_children if body is not None else ():
        inner = _definition_of(child)
        if inner.type == "function_definition" and _text(inner.child_by_field_name("name")) == name:
            return child
    return None


def _factory_model(context: Context, module: str, statement: Node) -> tuple[str, Node] | None:
    """A factory_boy factory's model: ``class Meta: model = Question``."""
    meta = None
    body = _definition_of(statement).child_by_field_name("body")
    for child in body.named_children if body is not None else ():
        inner = _definition_of(child)
        if inner.type == "class_definition" and _text(inner.child_by_field_name("name")) == "Meta":
            meta = inner
    if meta is None or "Factory" not in _text(_definition_of(statement).child_by_field_name("superclasses")):
        return None
    meta_body = meta.child_by_field_name("body")
    for child in meta_body.named_children if meta_body is not None else ():
        assignment = child.named_children[0] if child.type == "expression_statement" and child.named_children else None
        if assignment is not None and assignment.type == "assignment" and _text(assignment.child_by_field_name("left")) == "model":
            right = assignment.child_by_field_name("right")
            if right is not None and right.type == "identifier":
                return _resolve(context, module, _text(right))
    return None


def _local(call: Node, name: str) -> bool:
    """Whether ``name`` at ``call`` is bound by a function around it."""
    current = call.parent
    while current is not None:
        if current.type == "function_definition" and name in _scope_names(current):
            return True
        current = current.parent
    return False


def _call_targets(context: Context, module: str, call: Node, owner: Node | None) -> list[tuple[str, Node, Node | None]]:
    """What a call runs, when it can be told without running anything:
    ``(module, function statement, its class statement or None)``. A plain
    or imported function; ``module.f()``; ``self.m()`` in a class; ``task.delay()``
    (and ``apply_async``, ``s``, ``si``) of a repository function;
    ``Class.m()``; ``Class(...)``, which runs its ``__init__``, and for a
    factory_boy factory its model's ``save``. Anything else is not followed."""
    function = call.child_by_field_name("function")
    if function is None:
        return []
    targets: list[tuple[str, Node, Node | None]] = []

    def run_class(where: str, statement: Node) -> None:
        init = _method(statement, "__init__")
        if init is not None:
            targets.append((where, init, statement))
        model = _factory_model(context, where, statement)
        if model is not None and _definition_of(model[1]).type == "class_definition":
            save = _method(model[1], "save")
            if save is not None:
                targets.append((model[0], save, model[1]))

    if function.type == "identifier":
        name = _text(function)
        if _local(call, name):
            return []
        found = _resolve(context, module, name)
        if found is None:
            return []
        where, statement = found
        kind = _definition_of(statement).type
        if kind == "function_definition":
            targets.append((where, statement, None))
        elif kind == "class_definition":
            run_class(where, statement)
        return targets
    if function.type != "attribute":
        return []
    head = function.child_by_field_name("object")
    member = _text(function.child_by_field_name("attribute"))
    if head is None or head.type != "identifier" or _local(call, _text(head)) and _text(head) != "self":
        return []
    if _text(head) == "self":
        if owner is not None:
            method = _method(owner, member)
            if method is not None:
                targets.append((module, method, owner))
        return targets
    parsed = context.parsed(module)
    if parsed is None:
        return []
    for source, imported_member in parsed[2].get(_text(head), ()):
        if imported_member is None:
            found = _resolve(context, source, member)
            if found is not None and _definition_of(found[1]).type == "function_definition":
                targets.append((found[0], found[1], None))
            elif found is not None and _definition_of(found[1]).type == "class_definition":
                run_class(*found)
            return targets
    found = _resolve(context, module, _text(head))
    if found is None:
        return []
    where, statement = found
    kind = _definition_of(statement).type
    if kind == "function_definition" and member in _TASK_CALLS:
        targets.append((where, statement, None))
    elif kind == "class_definition":
        method = _method(statement, member)
        if method is not None:
            targets.append((where, method, statement))
    return targets


def _closure(units: Iterable[tuple[str, Node, Node | None]], context: Context, patched: set[str]) -> _Closure:
    """What a test reaches through calls that can be told without running
    anything (:func:`_call_targets`), and the signal receivers connected for
    a model whose ``save`` it reaches: ``units`` are ``(module, node, class)``
    to start from (the test, its class's ``setUp``). Both arms of an ``if``
    count; a call this cannot resolve (a method of an object, ``getattr``, a
    library) is not followed, so a read is never counted on a guess. Counts
    this flag's reads in what it reaches."""
    found = _Closure()
    seen: set[tuple[str, int]] = set()
    pending = list(units)
    while pending:
        module, node, owner = pending.pop()
        if (module, node.start_byte) in seen:
            continue
        seen.add((module, node.start_byte))
        if len(seen) > _CLOSURE_LIMIT:
            found.exhausted = True
            return found
        for call in mock_stubs._walk(node):
            if call.type != "call":
                continue
            function = call.child_by_field_name("function")
            spelled = (
                _text(function.child_by_field_name("attribute"))
                if function is not None and function.type == "attribute"
                else _text(function)
            )
            if spelled in context.names and _key_argument(call, context.flag_key, context.texts(module)):
                if spelled in patched:
                    found.keyed += 1
                    found.modules.add(module)
                else:
                    found.unpatched += 1
                continue
            if spelled in patched:
                key = _literal_key(call)
                if key is not None:
                    found.other_keys.add(key)
                continue
            for target in _call_targets(context, module, call, owner):
                pending.append(target)
                where, statement, cls = target
                if cls is not None and _text(_definition_of(statement).child_by_field_name("name")) == "save":
                    for receiver_module, receiver in context.receivers().get(
                        _text(_definition_of(cls).child_by_field_name("name")), []
                    ):
                        resolved = _resolve(context, receiver_module, receiver)
                        if resolved is not None:
                            pending.append((resolved[0], resolved[1], None))
    return found


def _condition_read(condition: Node | None, patched: set[str]) -> tuple[Node, bool] | None:
    """``(read call, negated)`` when ``condition`` is a read through a patched
    name, alone or under ``not`` and parentheses."""
    negated = False
    node = condition
    while node is not None and node.type in ("parenthesized_expression", "not_operator"):
        negated ^= node.type == "not_operator"
        node = node.child_by_field_name("argument") if node.type == "not_operator" else (
            node.named_children[0] if node.named_children else None
        )
    if node is None or node.type != "call":
        return None
    function = node.child_by_field_name("function")
    spelled = (
        _text(function.child_by_field_name("attribute"))
        if function is not None and function.type == "attribute"
        else _text(function)
    )
    return (node, negated) if spelled in patched else None


def _value_under(
    condition: Node | None, patched: set[str], answer: Callable[[str], bool | None], context: Context, module: str
) -> bool | None:
    """What ``condition`` is under the patch's answers: only a read through a
    patched name (or its ``not``) has one; this flag's own read is not asked
    here. ``None`` for anything else."""
    found = _condition_read(condition, patched)
    if found is None:
        return None
    call, negated = found
    if _key_argument(call, context.flag_key, context.texts(module)):
        return None
    key = _literal_key(call)
    value = None if key is None else answer(key)
    return None if value is None else value != negated


def _clauses(statement: Node) -> list[Node]:
    """An ``if`` statement's clauses in order: itself (for its condition and
    consequence), then each ``elif``/``else``."""
    return [statement, *(c for c in statement.children if c.type in ("elif_clause", "else_clause"))]


def _arm_running(
    statement: Node, after: int, patched: set[str], answer: Callable[[str], bool | None], context: Context, module: str
) -> tuple[Node | None, bool]:
    """The body that runs among the clauses of ``statement`` from index
    ``after`` on, under the patch's answers: ``(body or None, decided)``."""
    for clause in _clauses(statement)[after:]:
        if clause.type == "else_clause":
            return clause.child_by_field_name("body"), True
        value = _value_under(clause.child_by_field_name("condition"), patched, answer, context, module)
        if value is None:
            return None, False
        if value:
            return clause.child_by_field_name("consequence"), True
    return None, True


def _guards_hold(
    node: Node, stop: Node | None, patched: set[str], answer: Callable[[str], bool | None], context: Context, module: str
) -> bool:
    """Whether every ``if``/``elif``/``else`` around ``node`` (up to ``stop``)
    runs its arm under the patch's answers: each earlier condition of its
    statement a read the patch answers false, its own a read it answers
    true. Any other condition decides nothing, and so does a loop's."""
    current = node.parent
    while current is not None and (stop is None or current.id != stop.id):
        if current.type in ("while_statement",):
            return False
        if current.type in ("if_statement", "elif_clause", "else_clause") and node.type == "block":
            statement = current if current.type == "if_statement" else current.parent
            clauses = _clauses(statement)
            index = next(n for n, c in enumerate(clauses) if c.id == current.id)
            for earlier in clauses[:index]:
                if _value_under(earlier.child_by_field_name("condition"), patched, answer, context, module) is not False:
                    return False
            if current.type != "else_clause" and _value_under(
                current.child_by_field_name("condition"), patched, answer, context, module
            ) is not True:
                return False
        node = current
        current = current.parent
    return True


def _removed_arm_names(
    modules: Iterable[str],
    context: Context,
    patched: set[str],
    removed: bool,
    answer: Callable[[str], bool | None],
) -> set[str] | None:
    """The witnesses of the arm the removed value runs, under the patch's
    answers: for each read of this flag in ``modules``, the names bound at
    the top of its module that the arm running when the read is ``removed``
    uses and nothing else in the function holding the read does. The read
    must be the whole condition of an ``if``/``elif`` (or its ``not``); the
    conditions before it, and every ``if`` around it, must be reads the
    patch answers so that the path to it runs (:func:`_guards_hold`).
    ``None`` when that cannot be told."""
    names: set[str] = set()
    for module in modules:
        parsed = context.parsed(module)
        if parsed is None:
            return None
        root, top, imported = parsed
        bound = set(top) | set(imported)
        for call in mock_stubs._walk(root):
            if call.type != "call":
                continue
            found = None
            parent = call
            while parent.parent is not None and parent.parent.type in ("parenthesized_expression", "not_operator"):
                parent = parent.parent
            clause = parent.parent
            function = call.child_by_field_name("function")
            spelled = (
                _text(function.child_by_field_name("attribute"))
                if function is not None and function.type == "attribute"
                else _text(function)
            )
            if spelled not in patched or not _key_argument(call, context.flag_key, context.texts(module)):
                continue
            if clause is None or clause.type not in ("if_statement", "elif_clause") or clause.child_by_field_name("condition") != parent:
                return None
            found = _condition_read(parent, patched)
            if found is None:
                return None
            negated = found[1]
            statement = clause if clause.type == "if_statement" else clause.parent
            clauses = _clauses(statement)
            index = next(n for n, c in enumerate(clauses) if c.id == clause.id)
            for earlier in clauses[:index]:
                if _value_under(earlier.child_by_field_name("condition"), patched, answer, context, module) is not False:
                    return None  # an earlier arm may win (or cannot be told)
            holder = statement.parent
            while holder is not None and holder.type != "function_definition":
                holder = holder.parent
            if not _guards_hold(statement, holder, patched, answer, context, module):
                return None
            if removed != negated:
                arm = clause.child_by_field_name("consequence")
            else:
                arm, decided = _arm_running(statement, index + 1, patched, answer, context, module)
                if not decided:
                    return None
            if arm is None:
                continue
            inside = {_text(n) for n in _references(arm) if _text(n) in bound}
            scope = holder if holder is not None else root
            outside = {
                _text(n) for n in _references(scope)
                if not (arm.start_byte <= n.start_byte < arm.end_byte)
            }
            names |= inside - outside
    return names


def _positive_names(test: python_patches._Test) -> frozenset[str]:
    """The names a test's POSITIVE assertions read: ones that only pass when
    something happened (``assert x``, ``x == <not empty, not zero>``, ``in``,
    ``>``/``>=`` a positive bound, ``assertEqual``/``assertTrue``/
    ``assertIn``/``assertIsNotNone``/``assertGreater``), not a negation, an
    empty or zero check, nor an upper bound."""
    names: set[str] = set()

    def falsy(node: Node | None) -> bool:
        if node is None:
            return True
        if node.type in ("false", "none"):
            return True
        if node.type == "integer" and _text(node) in ("0",):
            return True
        if node.type in ("list", "tuple", "dictionary", "set") and not node.named_children:
            return True
        if node.type == "string" and python_patches._string(node) == "":
            return True
        return node.type == "call" and _text(node) in ("set()", "list()", "dict()", "tuple()")

    def positive_number(node: Node | None, strict: bool) -> bool:
        if node is None or node.type != "integer":
            return False
        try:
            value = int(_text(node), 0)
        except ValueError:
            return False
        return value >= 0 if strict else value >= 1

    def heads(node: Node) -> set[str]:
        return {_text(n) for n in mock_stubs._walk(node) if n.type == "identifier" and _is_head(n)}

    for node in mock_stubs._walk(test.node):
        if node.type == "assert_statement":
            expression = node.named_children[0] if node.named_children else None
            if expression is None or expression.type == "not_operator":
                continue
            if expression.type == "comparison_operator":
                operands = [c for c in expression.named_children if c.type != "comment"]
                operator = " ".join(_text(c) for c in expression.children if not c.is_named)
                if len(operands) != 2:
                    continue
                left, right = operands
                if operator in ("==", "is") and not (falsy(left) or falsy(right)):
                    names |= heads(expression)
                elif operator == "in":
                    names |= heads(expression)
                elif operator == ">=" and positive_number(right, strict=False):
                    names |= heads(left)
                elif operator == ">" and positive_number(right, strict=True):
                    names |= heads(left)
                continue
            names |= heads(expression)
        elif node.type == "call":
            function = node.child_by_field_name("function")
            method = _text(function.child_by_field_name("attribute")) if function is not None and function.type == "attribute" else _text(function)
            arguments = [c for c in (node.child_by_field_name("arguments").named_children if node.child_by_field_name("arguments") else []) if c.type != "keyword_argument"]
            if method in ("assertEqual", "assertEquals", "assertIs") and len(arguments) >= 2:
                if not (falsy(arguments[0]) or falsy(arguments[1])):
                    names |= heads(arguments[0]) | heads(arguments[1])
            elif method in ("assertTrue", "assertIsNotNone") and arguments:
                names |= heads(arguments[0])
            elif method == "assertIn" and len(arguments) >= 2:
                names |= heads(arguments[0]) | heads(arguments[1])
            elif method in ("assertGreater", "assertGreaterEqual") and len(arguments) >= 2:
                if positive_number(arguments[1], strict=method == "assertGreater"):
                    names |= heads(arguments[0])
    return frozenset(names)


def _literal_key(call: Node) -> str | None:
    """The first plain string argument of an accessor call: the key it reads."""
    arguments = call.child_by_field_name("arguments")
    for argument in [] if arguments is None else arguments.named_children:
        text = python_patches._string(argument)
        if text is not None:
            return text
    return None


def _assertion_names(test: python_patches._Test) -> frozenset[str]:
    """The names the test's assertions read: ``assert`` statements and
    ``self.assert…(...)`` / ``assert…(...)`` calls."""
    names: set[str] = set()
    for node in mock_stubs._walk(test.node):
        asserting = node.type == "assert_statement"
        if node.type == "call":
            function = node.child_by_field_name("function")
            spelled = _text(function.child_by_field_name("attribute")) if function is not None and function.type == "attribute" else _text(function)
            asserting = spelled.startswith("assert")
        if asserting:
            names.update(_text(n) for n in mock_stubs._walk(node) if n.type == "identifier" and _is_head(n))
    return frozenset(names)


def _is_head(node: Node) -> bool:
    """An identifier that names something itself: not ``x.attr``'s
    ``attr``, not a keyword argument's name."""
    parent = node.parent
    if parent is not None and parent.type == "attribute" and parent.child_by_field_name("attribute") == node:
        return False
    return not (parent is not None and parent.type == "keyword_argument" and parent.child_by_field_name("name") == node)


def _set_up(test: python_patches._Test) -> list[Node]:
    """The fixtures of a test's class that run with it: ``setUp``,
    ``setUpTestData``, ``setUpClass`` defined in the class itself."""
    block = test.outer.parent
    owner = block.parent if block is not None and block.type == "block" else None
    if owner is None or owner.type != "class_definition":
        return []
    found = []
    for child in block.named_children:
        inner = child.child_by_field_name("definition") if child.type == "decorated_definition" else child
        if inner is not None and inner.type == "function_definition" and _text(inner.child_by_field_name("name")) in (
            "setUp", "setUpTestData", "setUpClass"
        ):
            found.append(child)
    return found


def _kept_edits(
    test: python_patches._Test, held: list[Patch], data: bytes, bindings: Mapping[str, str]
) -> tuple[list[tuple[int, int, bytes]], list[Removal]] | None:
    """The edits that take ``held`` (kept-value patches) out of ``test``:
    :func:`python_patches._kept_edits`, with the mock's parameter found by
    :func:`_mock_parameter`. ``None`` when one cannot go cleanly."""
    edits: list[tuple[int, int, bytes]] = []
    removals: list[Removal] = []
    for patch in held:
        node = patch.node
        text = " ".join(_text(node).split())
        if node.type == "decorator":
            call = python_patches._decorator_call(node)
            if call is None:
                return None
            if _injects(call, _canonical(call, bindings)):
                parameter = _mock_parameter(test, node, bindings)
                if parameter is None:
                    return None
                assertions = [python_patches._verification(r) for r in python_patches._reads(test, _text(parameter))]
                if any(a is None for a in assertions):
                    return None
                for assertion in assertions:
                    edits.append(python_patches._statement_span(assertion, data))
                    removals.append(Removal(VERIFICATION, " ".join(_text(assertion).split())))
                edits.append((*python_patches._parameter_span(parameter), b""))
            edits.append((python_patches._line_start(data, node.start_byte), python_patches._line_after(data, node.end_byte), b""))
        elif node.type == "with_item":
            alias = node.child_by_field_name("value")
            if alias is not None and alias.type == "as_pattern":
                return None
            edit = python_patches._with_edit(node, data)
            if edit is None:
                return None
            edits.append(edit)
        elif node.type == "expression_statement":
            if patch.binding is not None and _used(test, patch):
                return None  # `m = mocker.patch(...)`, `m` read after: deleting the line strands it
            edits.append(python_patches._statement_span(node, data))
        else:
            return None
        removals.append(Removal(STUB, text))
    return edits, removals


def resolve(
    source: str, path: str, context: Context, evidence: list[tuple[str, frozenset[str], frozenset[str]]] | None = None
) -> tuple[str, list[Removal], set[str]]:
    """``source`` with every decidable patch resolved; what went; the modules
    each decision relied on folding (checked after the engine).

    Per test, of the patches reaching this flag (not those of a module whose
    binding reads other flags only):

    * all pin the removed value: the test goes, when no patch in it pins
      another flag's module, every MODULE patch's module reads only this flag
      and the test names something of it, and every
      GLOBAL patch's test reads, through what it calls, this flag (at least
      once) and nothing else;
    * all pin the kept value, all MODULE scope on modules reading only this
      flag: the patches go.

    A GLOBAL removed-value test that reaches this flag's read only through
    other modules (a model's ``save`` handing work to a task) goes when the
    test's may-reach (:func:`_closure`) holds a read of this flag through the
    patched name and none through another, the patch answers every other
    flag read there with a literal (:meth:`Patch.answer_for`; the fold does
    not change those), and, checked after the run (``evidence``: the test,
    the names its assertions read, the modules of those reads), its
    assertions name something on the lines the fold removed. Decided by the
    answers the reachable reads get, never by how the key is spelled.

    No test is deleted whose patch's mock it reads or answers again.
    """
    found = context.patches(source, path)
    tested = [p for p in found if p.test is not None]
    if not tested:
        return source, [], set()
    data = source.encode("utf-8")
    root = syntax._parse(source, "python")
    bindings = _bindings(root)
    removed = not context.treatment
    spans = [(p.call.start_byte, p.call.end_byte) for p in found]
    by_test: dict[int, list[tuple[Patch, Scope, _Binding | None]]] = {}
    tests: dict[int, python_patches._Test] = {}
    for patch in tested:
        scoped, binding = context.scope(patch)
        by_test.setdefault(patch.test.outer.id, []).append((patch, scoped, binding))
        tests[patch.test.outer.id] = patch.test
    deleted: list[python_patches._Test] = []
    edits: list[tuple[int, int, bytes]] = []
    removals: list[Removal] = []
    relied: set[str] = set()
    imported: dict[str, list[tuple[str, str | None]]] | None = None
    for outer, held in by_test.items():
        test = tests[outer]
        # A module binding read for other flags only never reaches this one.
        elsewhere = [(p, s, b) for p, s, b in held if s.kind == MODULE and b is not None and b.keyed == 0 and not b.possible]
        this = [h for h in held if h not in elsewhere]
        if not this or any(not p.decidable or p.value is None for p, _, _ in this):
            continue
        values = {p.value for p, _, _ in this}
        if values == {removed}:
            # It runs nothing that reads the flag: the patch goes, the test stays.
            free = _kept_edits(test, [p for p, _, _ in this], data, bindings) if not elsewhere and all(
                s.kind == MODULE and b is not None and not b.other for _, s, b in this
            ) and context.reach.runs_no_read(path, test, [p for p, _, _ in this]) else None
            if free is not None and not python_patches._overlap([*edits, *free[0]]):
                edits += free[0]
                removals += free[1]
                continue
            if elsewhere or any(s.kind == MODULE and (b is None or b.other) for _, s, b in this):
                continue  # it pins other flags too: deleting it drops what it tests about them
            if any(p.reconfigured or p.replaced for p, _, _ in this):
                continue  # the mock may answer again (`configure_mock`, `setattr`) or cannot be followed
            if imported is None:
                imported = _imported_names(root, path, context.modules)
            reads = _direct_reads(test.outer, imported, context, {p.name for p, _, _ in this}, spans)
            modules = {s.module for _, s, _ in this if s.kind == MODULE}
            if any(m not in reads.named for m in modules):
                continue  # the test never names the module: left, and refused after the run
            if any(s.kind == GLOBAL for _, s, _ in this) and (reads.other or not reads.keyed):
                if modules or evidence is None:
                    continue
                owner = test.outer.parent.parent if test.outer.parent is not None and test.outer.parent.type == "block" else None
                owner = owner if owner is not None and owner.type == "class_definition" else None
                units = [(path, test.outer, owner), *((path, f, owner) for f in _set_up(test))]
                reach = _closure(units, context, {p.name for p, _, _ in this})
                if reach.exhausted or reach.unpatched or not reach.keyed:
                    continue
                # Every other flag the test may reach gets a literal from the
                # patch, which the fold does not change.
                if any(p.answer_for(key) is None for p, _, _ in this for key in reach.other_keys):
                    continue
                # And it asserts on what the arm only the removed value runs
                # does; otherwise it is left as it is.
                def answer(key: str, held=this) -> bool | None:
                    values = {p.answer_for(key) for p, _, _ in held}
                    return values.pop() if len(values) == 1 else None

                predicted = _removed_arm_names(
                    reach.modules, context, {p.name for p, _, _ in this}, removed, answer
                )
                # A POSITIVE witness: an assertion that passes only when the
                # removed arm ran, so a test green before the run ran it.
                if not predicted or not predicted & _positive_names(test):
                    continue
                evidence.append((test.name, _assertion_names(test), frozenset(reach.modules)))
                deleted.append(test)
                removals.append(Removal(TEST, python_patches._label(test.node, test.name)))
                relied.update(reach.modules)
                continue
            deleted.append(test)
            removals.append(Removal(TEST, python_patches._label(test.node, test.name)))
            relied.update(reads.modules if any(s.kind == GLOBAL for _, s, _ in this) else ())
            relied.update(modules)
            continue
        if values != {context.treatment} or any(s.kind != MODULE or b is None or b.other for _, s, b in this):
            continue
        kept = _kept_edits(test, [p for p, _, _ in this], data, bindings)
        if kept is None or python_patches._overlap([*edits, *kept[0]]):
            continue
        edits += kept[0]
        removals += kept[1]
        relied.update(s.module for _, s, _ in this)
    if not removals:
        return source, [], set()
    result = _without(source, root, edits, deleted)
    return (source, [], set()) if result is None else (result, python_patches._with_definitions(removals, root, deleted), relied)


def _without(
    source: str, root: Node, edits: list[tuple[int, int, bytes]], deleted: list[python_patches._Test]
) -> str | None:
    """``source`` with ``edits`` made and the tests ``deleted`` gone, unless it no longer parses."""
    data = source.encode("utf-8")
    gone = [(t.outer.start_byte, t.outer.end_byte) for t in deleted]
    edits = [e for e in edits if not any(a <= e[0] < b for a, b in gone)]
    # A block every statement of which goes keeps a `pass` in place of its first test.
    emptied: set[int] = set()
    by_block: dict[int, list[python_patches._Test]] = {}
    for test in deleted:
        if test.outer.parent is not None:
            by_block.setdefault(test.outer.parent.id, []).append(test)
    for held_tests in by_block.values():
        block = held_tests[0].outer.parent
        statements = [c for c in block.named_children if c.type != "comment"]
        if block.type == "block" and len(statements) == len(held_tests):
            emptied.add(min(held_tests, key=lambda t: t.outer.start_byte).outer.id)
    spans: list[tuple[int, int, bytes | python_patches._Test]] = [
        *edits,
        *(
            python_overrides._filler(t.outer, data) if t.outer.id in emptied
            else (mock_stubs._with_leading_comments(t.outer, data), t.outer.end_byte, t)
            for t in deleted
        ),
    ]
    result = source
    for start, end, payload in sorted(spans, key=lambda span: span[0], reverse=True):
        if isinstance(payload, python_patches._Test):
            result = python_overrides._delete_lines(result, start, end)
        else:
            encoded = result.encode("utf-8")
            result = (encoded[:start] + payload + encoded[end:]).decode("utf-8")
    if mock_stubs._parse_errors(syntax._parse(result, "python")) > mock_stubs._parse_errors(root):
        return None
    return result


@dataclass
class Prepass(mock_stubs.Prepass):
    """Applies :func:`resolve` to the checkout's files and owns the undo."""

    #: absolute path -> the modules whose fold its decisions relied on.
    relied: dict[str, set[str]] = field(default_factory=dict)
    #: absolute path -> ``(test, names its assertions read, modules of the
    #: reads it reached)`` for each test deleted on a may-reach (see
    #: :func:`resolve`), checked against the fold by :func:`unobserved`.
    evidence: dict[str, list[tuple[str, frozenset[str], frozenset[str]]]] = field(default_factory=dict)

    def apply(self, paths: list[str]) -> None:
        if self.repo_dir is None:
            return
        names = accessor_names(self.accessors)
        context = Context(
            self.repo_dir, self.flag_key, self.treatment, names,
            {str(Path(p).resolve()): v for p, v in self.key_texts.items()},
        )
        from flag_cleanup import python_assigned_pins  # that module imports this one

        assigned = python_assigned_pins.decided(context)
        for path in sorted({*candidate_files(self.repo_dir, names), *assigned}):
            key = os.path.abspath(path)
            if key in self.originals:
                continue
            try:
                source = mock_stubs._read_exact(path)
            except (OSError, UnicodeDecodeError):
                continue
            found: list[tuple[str, frozenset[str], frozenset[str]]] = []
            text, gone, modules = python_assigned_pins.without(source, path, assigned.get(str(Path(path).resolve())))
            resolved, removed, relied = resolve(text, str(Path(path).resolve()), context, found)
            removed, relied = [*gone, *removed], modules | relied
            if not removed:
                continue
            if found:
                self.evidence[key] = found
            self.spelled[key] = path
            self.originals[key] = source
            self.removals[key] = removed
            self.edited[key] = resolved
            self.relied[key] = relied
            mock_stubs._write_exact(path, resolved)


# --- after the engine ----------------------------------------------------------------


def _where(patch: Patch) -> str:
    text = " ".join(_text(patch.node if patch.node.type != "expression_statement" else patch.call).split())
    owner = f" in test {patch.test.name}" if patch.test is not None else python_overrides._owner(patch.call)
    return f"`{text}`{owner}"


def refusal_reason(
    source: str, path: str, context: Context, folded: frozenset[str], overriding: set[str] | None = None
) -> str | None:
    """Why a patch of the accessor left in ``source`` stops the removal, or
    ``None``. Asked after the engine, of a run that folded a read in the
    module files ``folded`` (resolved paths). ``overriding`` takes ``path`` when it holds a patch
    that answers only for the flags its caller names (:mod:`flag_cleanup.python_flag_overrides`)."""
    from flag_cleanup import python_flag_overrides  # that module imports this one

    resolved = str(Path(path).resolve())
    found = context.patches(source, resolved)
    if not found:
        return None
    root = syntax._parse(source, "python")
    spans = [(p.call.start_byte, p.call.end_byte) for p in found]
    imported: dict[str, list[tuple[str, str | None]]] | None = None
    for patch in found:
        requested = ""
        # A patched `flag_is_active` changes no answer of `waffle.switch_is_active`. Asked of
        # every folded module: one may call another's read, whatever the test names.
        if folded and not patch.unnamed and all(context.reads_without(m, patch.name) for m in folded):
            continue
        scoped, binding = context.scope(patch)
        if scoped.kind == MODULE:
            if scoped.module not in folded or binding is None or (
                binding.keyed == 0 and not binding.possible and not patch.unnamed
            ):
                continue
        # A function that answers this flag as the real accessor does.
        override = python_flag_overrides.override(patch, resolved, context, values=False) if patch.value is None else None
        if override is not None and not override.asks:
            if python_flag_overrides.is_unseen(patch, resolved, context):
                continue
            override = None
        # A target put together is taken for a pin of the module only when its test gets to the
        # read: a test of another flag of that module says nothing of this one.
        if patch.built if scoped.kind == MODULE else resolved not in folded:
            if imported is None:
                imported = _imported_names(root, resolved, context.modules)
            if not _reaches(_unit(patch, root), imported, folded, context, spans):
                if override is not None:
                    if overriding is not None and any(context.looks_up(m, patch) for m in folded):
                        overriding.add(resolved)
                    continue
                left = _request_answered(patch, context, folded, resolved)
                if left is None:
                    continue
                requested = _requested(left, resolved, context)
        reason = _refused(patch, scoped, context)
        if reason is not None:
            return reason + requested
    return None


def _refused(patch: Patch, scoped: Scope, context: Context) -> str | None:
    """What is wrong with ``patch``, which reaches a folded read."""
    if patch.value is None:
        return (
            f"{_where(patch)} patches `{patch.name}` with an answer this run cannot read, "
            "and a read of the flag through it was folded, so the test may now run the other branch"
        )
    if patch.test is None and patch.value is not context.treatment:  # identity: bools
        return (
            f"{_where(patch)} pins `{patch.name}` to the value the flag no longer has outside a single "
            "test this run can delete (a fixture, a helper, setUp, a class decorator), so the tests it "
            "covers would run the removed branch"
        )
    if patch.value is not context.treatment:  # identity: bools
        return (
            f"{_where(patch)} pins `{patch.name}` to the value the flag no longer has"
            + ("" if scoped.kind == MODULE else ", for every flag it reads")
            + ", so the test may run the removed branch, which is gone"
        )
    if patch.inspected is None and patch.test is None:
        return (
            f"{_where(patch)} patches `{patch.name}` outside a single test (a fixture, a helper, setUp, "
            "a class decorator), where its mock may be inspected, and the folded read no longer calls it"
        )
    if patch.inspected is None:
        return (
            f"{_where(patch)} patches `{patch.name}` and hands its mock to a parameter this run cannot "
            "place (a decorator in the stack injects arguments of its own), where it may be inspected, "
            "and the folded read no longer calls it"
        )
    if patch.inspected:
        return (
            f"{_where(patch)} patches `{patch.name}` and the test inspects the mock, "
            "which the folded read no longer calls"
        )
    return None


_SET_UPS = frozenset({"setUp", "asyncSetUp", "setUpClass", "setUpTestData", "setup_method", "setup_class"})


def _covered(node: Node, tests: list[python_patches._Test]) -> list[python_patches._Test]:
    """The ``tests`` of ``node``'s tree that may run with what ``node`` does: the one it is in;
    for a decorator of a class, that class's; for one in ``setUp``, that class's and those of
    the classes the file relates to it. Anything else (a fixture, a helper, a hook, a variable)
    covers the whole file: who uses it, a library's base class or a plugin may decide."""
    inside = _owning_test(node, tests)
    if inside is not None:
        return [inside]
    decorated, method = False, ""
    while node.parent is not None and node.type != "class_definition":
        decorated = decorated or node.type == "decorator"
        if node.type == "function_definition":
            method = _text(node.child_by_field_name("name"))
        node = _definition_of(node.parent) if decorated and node.parent.type == "decorated_definition" else node.parent
    if node.type != "class_definition" or not (decorated and not method or method in _SET_UPS):
        return tests
    root = node
    while root.parent is not None:
        root = root.parent
    related = {_text(node.child_by_field_name("name"))}
    if method:
        headers = [
            (_text(c.child_by_field_name("name")), {_text(n) for n in mock_stubs._walk(bases) if n.type == "identifier"})
            for c in mock_stubs._walk(root)
            if c.type == "class_definition" and (bases := c.child_by_field_name("superclasses")) is not None
        ]
        for _ in headers:
            related |= {n for n, bases in headers if bases & related}
        for _ in headers:  # and the bases whose tests they run
            related |= {b for n, bases in headers if n in related for b in bases}
    covered = []
    for test in tests:
        around = test.outer.parent
        while around is not None and not (
            around.type == "class_definition" and _text(around.child_by_field_name("name")) in related
        ):
            around = around.parent
        if around is not None:
            covered.append(test)
    return covered


def _looks_up(module: str, patch: Patch, context: Context, on_objects: bool = False) -> bool:
    """Whether ``module`` reads this flag through the name ``patch`` replaces: looked up, when
    the read runs, in the module the patch names. A bare ``has(...)`` is looked up in the
    module it is written in, one a function imports itself where it imports it from, and
    ``features.has(...)`` in ``features``. ``on_objects``: through anything that is no module."""
    parsed = context.parsed(module)
    if parsed is None:
        return False
    root, _, imported = parsed
    named = context.holders(patch.namespace) if patch.namespace is not None else None
    bindings = _bindings(root)
    text = context.before(module) or ""
    possible = _possible_keys(text, context.flag_key)
    for call in mock_stubs._walk(root):
        function = call.child_by_field_name("function") if call.type == "call" else None
        if function is None or function.type not in ("identifier", "attribute"):
            continue
        spelled = function if function.type == "identifier" else function.child_by_field_name("attribute")
        if _text(spelled) != patch.name or not (
            _key_argument(call, context.flag_key, context.texts(module)) or _key_argument(call, context.flag_key, possible)
        ):
            continue
        if named is None:
            return True  # a patch of something this cannot name may be of anything
        if function.type == "attribute":
            holder = function.child_by_field_name("object")
            dotted = _object_namespace(holder, bindings)
            files = set(context.modules.find(dotted)) if dotted is not None else set()
            files |= {f for f, member in imported.get(_text(holder), ()) if member is None and Path(f).is_file()}
            if on_objects and not files:
                return True
        else:
            files = _imported_inside(call, patch.name, module, context) or {module}
        if files & named:
            return True
    return False


def _imported_inside(call: Node, name: str, module: str, context: Context) -> set[str]:
    """The files a function around ``call`` imports ``name`` from."""
    current = call.parent
    while current is not None:
        if current.type == "function_definition":
            files = {f for f, member in _imported_names(current, module, context.modules).get(name, ()) if member == name}
            if files:
                return files
        current = current.parent
    return set()


@dataclass(frozen=True)
class _Left:
    """A test that runs with a patch and may run the read it answers."""

    path: str
    test: python_patches._Test
    why: str


def _request_answered(
    patch: Patch, context: Context, folded: frozenset[str], path: str
) -> _Left | None:
    """The test that runs with ``patch`` in place and leaves for code it does not name
    (:mod:`flag_cleanup.python_test_reach`), or, for a patch outside a test, that
    names what reads the flag, when a folded read goes through the name ``patch`` replaces
    (:func:`_looks_up`). The patch may answer other files too, but those calls it always
    answers. A patch of the kept value outside a test changes nothing."""
    if patch.test is None and patch.value is context.treatment:  # identity: bools
        return None
    if not any(context.looks_up(module, patch) for module in folded):
        return None
    if patch.test is not None:
        why = context.reach.left(path, patch.test, patch, folded)
        return None if why is None else _Left(path, patch.test, why)
    found = context.reach.left_by_any(path, patch, folded)
    return None if found is None else _Left(*found)


def _requested(left: _Left, path: str, context: Context) -> str:
    """Names the test and its line in the file as it was before the run."""
    test = left.test
    before = context.before(left.path)
    label = python_patches._label(test.node, test.name)
    same = [
        t for t in _tests(syntax._parse(before, "python"), left.path)
        if t.name == test.name and python_patches._label(t.node, t.name) == label
    ] if before is not None else []
    line = f"line {same[0].node.start_point[0] + 1}" if len(same) == 1 else ""
    where = "" if left.path == path else os.path.relpath(left.path, Path(context.repo_dir).resolve())
    at = ", ".join(part for part in (where, line) if part)
    return f". Test {test.name}{f' ({at})' if at else ''} {left.why}"


def _cut(node: Node, skip: Iterable[tuple[int, int]]) -> str:
    """``node``'s text with the spans ``skip`` (the patches) blanked."""
    data = bytearray(node.text)
    for a, b in skip:
        lo, hi = max(a, node.start_byte), min(b, node.end_byte)
        if lo < hi:
            data[lo - node.start_byte : hi - node.start_byte] = b" " * (hi - lo)
    return data.decode("utf-8", "replace")


def _referenced(
    unit: Node, imported: Mapping[str, list[tuple[str, str | None]]], skip: list[tuple[int, int]]
) -> Iterable[tuple[str, str | None]]:
    """``(module file, member)`` for every repository name ``unit`` uses
    through an import, outside ``skip``: a member it names, or of a module it
    uses, the attribute it reads (``views.checkout`` is ``checkout`` of
    ``views``); ``member`` is ``None`` for a module used whole."""
    for node in _references(unit, skip):
        targets = imported.get(_text(node), ())
        modules = [m for m, member in targets if member is None]
        if modules:
            parent = node.parent
            attribute = (
                _text(parent.child_by_field_name("attribute"))
                if parent is not None and parent.type == "attribute" and parent.child_by_field_name("object") == node
                else None
            )
            for module in modules:
                yield module, attribute
        else:
            yield from targets


def _reaches(
    unit: Node,
    imported: Mapping[str, list[tuple[str, str | None]]],
    folded: frozenset[str],
    context: Context,
    skip: list[tuple[int, int]],
) -> bool:
    """Whether ``unit`` (a test, or the function holding a patch) reaches a
    folded read: outside the patches themselves it spells the key, or names
    something a folded module defines that reads the key (the definition and
    the module's helpers it calls spell it; a name this cannot find, or a
    module used whole, counts)."""
    if _spells_key(_cut(unit, skip), context.flag_key):
        return True
    for module, member in _referenced(unit, imported, skip):
        if module not in folded:
            continue
        if member is None:
            return True
        found = context.definitions(module, member)
        if found is None or any(
            _spells_key(_text(d), context.flag_key)
            or any(re.search(rf"(?<![\w.]){re.escape(t)}(?![\w])", _text(d)) for t in context.texts(m))
            for m, d in found
        ):
            return True
    return False


_LITERAL_VALUES = frozenset({"string", "concatenated_string", "integer", "float", "true", "false", "none"})


def _opaque_assignment(definition: Node) -> bool:
    """A module-level ``NAME = <not a literal>``: an alias of something else."""
    if definition.type != "expression_statement" or not definition.named_children:
        return False
    assignment = definition.named_children[0]
    right = assignment.child_by_field_name("right") if assignment.type == "assignment" else None
    return right is not None and right.type not in _LITERAL_VALUES


@dataclass
class _Reads:
    #: Calls of the accessor reading this flag, in what the test calls.
    keyed: int = 0
    #: Any other use, or a name this cannot follow.
    other: int = 0
    #: The modules those keyed reads are in.
    modules: set[str] = field(default_factory=set)
    #: The modules the test names anything of.
    named: set[str] = field(default_factory=set)


def _direct_reads(
    unit: Node,
    imported: Mapping[str, list[tuple[str, str | None]]],
    context: Context,
    names: set[str],
    skip: list[tuple[int, int]] = (),
) -> _Reads:
    """The accessor calls (``names``) in every repository function or class
    ``unit`` names through an import (and the helpers of its module those
    call): how many read this flag, and how many anything else. A module used
    whole, or a name whose definition cannot be found (one re-export is
    followed), is one this cannot follow (``other``). What those call in
    other modules is not followed. ``skip``: the patches' own spans."""
    reads = _Reads()
    seen: set[tuple[str, str | None]] = set()
    for module, member in _referenced(unit, imported, skip):
        if (module, member) in seen:
            continue
        seen.add((module, member))
        reads.named.add(module)
        if member is None:
            reads.other += 1
            continue
        found = context.definitions(module, member)
        if found is None:
            reads.other += 1
            continue
        if _opaque_assignment(found[0][1]):
            reads.other += 1  # `banner = impl.banner`: what the name runs is not read here
            continue
        for where, definition in found:
            if _opaque_assignment(definition):
                continue  # a helper value of the module (`log = getLogger(...)`), not code the test runs
            for call in mock_stubs._walk(definition):
                if call.type != "call":
                    continue
                function = call.child_by_field_name("function")
                spelled = (
                    _text(function.child_by_field_name("attribute"))
                    if function is not None and function.type == "attribute"
                    else _text(function)
                )
                if spelled not in names:
                    continue
                if _key_argument(call, context.flag_key, context.texts(where)):
                    reads.keyed += 1
                    reads.modules.add(where)
                else:
                    reads.other += 1
    return reads


#: Names a removed line holds that say nothing about what it did.
_PLAIN = frozenset({"self", "cls", "True", "False", "None", "return", "if", "elif", "else", "not", "and", "or"})


def unobserved(prepass: Prepass, changed: Mapping[str, tuple[str, str]]) -> tuple[str, str] | None:
    """``(path, reason)`` when a test :func:`resolve` deleted on a may-reach
    asserts nothing the fold removed: its assertions name no identifier of
    the lines the run took out of the modules whose read it reached
    (``changed``: module -> (before, after)). A test that reads what the
    removed branch did, and passed, ran it; one that does not may never
    have reached the read, and would be lost while still green."""
    for path, tests in sorted(prepass.evidence.items()):
        for name, asserted, modules in tests:
            removed: set[str] = set()
            for module in modules:
                before, after = changed.get(module, ("", ""))
                kept = Counter(after.splitlines())
                # Only what the module binds at its top (an import, a
                # definition): a parameter's name says nothing to a test.
                root = syntax._parse(before, "python")
                bound = set(_top_level(root)) | set(_bindings(root))
                for line in before.splitlines():
                    if kept[line]:
                        kept[line] -= 1
                        continue
                    removed.update(
                        n for n in re.findall(r"(?<![\w.])([A-Za-z_]\w*)(?!\s*=[^=])", _STRING.sub(" ", line))
                        if n in bound
                    )
            removed -= _PLAIN | set(prepass.accessors) | {n.rsplit(".", 1)[-1] for n in prepass.accessors}
            if not removed & asserted:
                return path, (
                    f"test {name} pins the flag to the value the flag no longer has, but asserts nothing "
                    "the removed branch did, so whether it reaches that branch cannot be told"
                )
    return None


def unfolded_reliance(prepass: Prepass, folded: frozenset[str], still_reads: Callable[[str], bool]) -> tuple[str, str] | None:
    """``(path, reason)`` when a decision of the pass relied on a module whose
    read did not fold: the test it deleted or the patch it dropped still
    mattered."""
    for path, modules in sorted(prepass.relied.items()):
        for module in sorted(modules):
            if module not in folded or still_reads(module):
                return path, (
                    f"a patch of the accessor in {os.path.basename(module)} was resolved here, "
                    "but that module's read of the flag was not folded"
                )
    return None
