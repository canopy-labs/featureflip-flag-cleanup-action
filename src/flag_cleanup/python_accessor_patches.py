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
patch folded a read, imports a module that did, or spells the key. A test
reaching a folded read only through a chain of imports is not seen; that is
the edge of this check.
"""

from __future__ import annotations

import fnmatch
import os
import re
from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from tree_sitter import Node

from flag_cleanup import mock_stubs, python_overrides, python_patches, python_sdk_modules, rule_synthesis, source_index, syntax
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


def _mentions(source: str, names: frozenset[str]) -> bool:
    """Whether ``source`` can hold a patch of one of ``names``: a string
    ending in it, or a ``patch.multiple`` keyword."""
    if not names:
        return False
    alternation = "|".join(re.escape(n) for n in sorted(names))
    if re.search(rf"""["'.](?:{alternation})["']""", source) is not None:
        return True
    return "multiple" in source and re.search(rf"\b(?:{alternation})\s*=", source) is not None


# --- imports --------------------------------------------------------------


def _bindings(root: Node) -> dict[str, str]:
    """``name -> dotted module or object`` for every import binding of the file."""
    found: dict[str, str] = {}
    for node in mock_stubs._walk(root):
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


class Modules:
    """The checkout's Python modules by dotted name. A repository's import
    root (``src/``, ``backend/``) is not known, so a module is named from
    every directory that could be one: any that is not itself a package (no
    ``__init__.py``). ``app.views`` is ``…/app/views.py`` or
    ``…/app/views/__init__.py`` under such a directory; a bare ``types`` is
    never ``app/inbox/types.py``."""

    def __init__(self, repo_dir: str) -> None:
        self.by_name: dict[str, set[str]] = {}
        root = Path(source_index.checkout_root(repo_dir)).resolve()
        listed: list[tuple[str, ...]] = []
        packages: set[tuple[str, ...]] = set()
        for f in source_index.files(repo_dir, (".py",)):
            try:
                parts = Path(f.path).resolve().relative_to(root).parts
            except ValueError:
                continue
            listed.append(parts)
            if parts[-1] == "__init__.py":
                packages.add(parts[:-1])
        for parts in listed:
            name = [*parts[:-1], parts[-1][: -len(".py")]]
            if name[-1] == "__init__":
                name = name[:-1]
            resolved = str(root.joinpath(*parts))
            for i in range(len(name)):
                if tuple(parts[:i]) in packages:
                    continue  # inside a package: not an import root
                self.by_name.setdefault(".".join(name[i:]), set()).add(resolved)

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
    call: Node, callee: str, names: frozenset[str], bindings: Mapping[str, str], root: Node
) -> list[tuple[str, str | None, bool]]:
    """``(accessor, namespace, decidable)`` for each of ``names`` that ``call``
    patches: one, but for ``patch.multiple``. Not decidable: a shape this
    reads only to refuse (``patch.multiple``, an f-string target)."""
    positional, keywords = python_patches._arguments(call)
    if callee in _MULTIPLE:
        target = python_patches._string(positional[0]) if positional else None
        return [(name, target, False) for name in keywords if name in names]
    if callee in _STRING_PATCHES or (callee in _SETATTR and len(positional) == 2):
        argument = positional[0] if positional else keywords.get("target")
        if argument is None:
            return []
        target = python_patches._string(argument)
        if target is None and argument.type == "identifier":
            target = _constant_string(argument, root)
        if target is None:
            # `f"{MODULE}.has"`: the accessor, on something this cannot name.
            text = _text(argument).rstrip("\"'")
            name = text.rsplit(".", 1)[-1]
            return [(name, None, False)] if argument.type == "string" and "." in text and name in names else []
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


def _answer(node: Node | None, flag_key: str) -> bool | None:
    """What a callable standing in for the accessor answers for ``flag_key``:
    ``lambda *a: False``, or one deciding by its first parameter alone
    (``lambda name: name == "k"``, ``!=``, ``in (...)``, ``not in``).
    ``None`` for anything else."""
    if node is None or node.type != "lambda":
        return None
    body = node.child_by_field_name("body")
    if body is None:
        return None
    if body.type in _LITERALS:
        return _LITERALS[body.type]
    parameters = node.child_by_field_name("parameters")
    names = [] if parameters is None else [c for c in parameters.named_children if c.type != "comment"]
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
    configured: set[int] = set()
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
    if len(positional) != wanted:
        return None, says
    if set(keywords) - {"autospec"} == {"side_effect"}:
        return _answer(keywords["side_effect"], flag_key), True
    answer = keywords.get("return_value")
    if answer is None or set(keywords) - _QUIET_KEYWORDS:
        return None, says
    return _LITERALS.get(answer.type), True


def _answer_node(call: Node, callee: str, name: str) -> Node | None:
    """The callable the call itself answers a read through ``name`` with, if any."""
    positional, keywords = python_patches._arguments(call)
    if callee in _SETATTR:
        return positional[-1] if positional else None
    if callee in _MULTIPLE:
        return keywords.get(name)
    return keywords.get("side_effect")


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


def _owning_test(node: Node, tests: list[python_patches._Test]) -> python_patches._Test | None:
    """The innermost test whose statement holds ``node``."""
    inside = [t for t in tests if t.outer.start_byte <= node.start_byte < t.outer.end_byte]
    return min(inside, key=lambda t: t.outer.end_byte - t.outer.start_byte) if inside else None


def patches(source: str, names: frozenset[str], flag_key: str, path: str | None = None) -> list[Patch]:
    """Every patch of one of ``names`` in ``source`` (the file at ``path``),
    valued for ``flag_key``."""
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
        targets = _targets(call, callee, names, bindings, root)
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
        unknown = injects and (binding is None or test is None)
        unnamed = callee in _MULTIPLE and _splats(call)
        for name, namespace, decidable in targets:
            value, says = _stated(call, callee, name, flag_key)
            answer = _answer_node(call, callee, name)
            if configured.count:
                # The body answers too: one answer, and only when the call states
                # none, is read; anything else may answer both values.
                value = configured.value if configured.count == 1 and not says else None
                answer = configured.answer if configured.count == 1 and not says else None
            found.append(
                Patch(
                    node, call, name, namespace, value, None if unknown else configured.inspected, test, binding,
                    decidable, answer if value is not None and answer is not None and answer.type == "lambda" else None,
                    value if value is not None and (answer is None or answer.type != "lambda") else None,
                    unknown or configured.reconfigured, unnamed,
                )
            )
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
    imported: bool = False
    defined: bool = False


def _module_binding(source: str, name: str, flag_key: str, key_texts: frozenset[str]) -> _Binding:
    """How the module ``source`` binds and uses ``name`` at module level."""
    result = _Binding()
    root = syntax._parse(source, "python")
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


def _imported_names(root: Node, path: str, modules: Modules) -> dict[str, list[tuple[str, str | None]]]:
    """``local name -> [(module file, member or None)]`` for every import of
    the file: what the name can be (a module, or a member of one). ``from a
    import b`` is both ``a.b`` the module and ``b`` of ``a``."""
    found: dict[str, list[tuple[str, str | None]]] = {}
    here = Path(path).resolve().parent

    def add(local: str, dotted: str | None, member: str | None, files: Iterable[str] = ()) -> None:
        targets = found.setdefault(local, [])
        for f in [*(modules.find(dotted) if dotted else ()), *files]:
            targets.append((f, member))

    for node in mock_stubs._walk(root):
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
            files: list[str] = []
            base: str | None = None
            if module.type == "dotted_name":
                base = _text(module)
            elif module.type == "relative_import":
                text = _text(module)
                dots = len(text) - len(text.lstrip("."))
                directory = here
                for _ in range(dots - 1):
                    directory = directory.parent
                rest = [p for p in text[dots:].split(".") if p]
                target = directory.joinpath(*rest)
                files = [str(target.with_suffix(".py")) if rest else str(target / "__init__.py"), str(target / "__init__.py")]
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
            names.update(_text(n) for n in mock_stubs._walk(target) if n.type == "identifier" and _is_head(n))
    return names


def _references(node: Node, skip: list[tuple[int, int]] = ()) -> Iterable[Node]:
    """The identifiers in ``node`` that refer to something outside it: not
    an attribute's member, a keyword's name, a binding site, nor a name a
    function around it binds itself (a parameter ``checkout`` is not the
    module's ``checkout``)."""
    scopes: dict[int, set[str]] = {}
    for n in mock_stubs._walk(node):
        if n.type != "identifier" or not _is_head(n) or any(a <= n.start_byte < b for a, b in skip):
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
    _modules: Modules | None = None
    _sources: list[tuple[str, str]] | None = None
    _parsed: dict[str, tuple[Node, dict[str, Node], dict[str, list[tuple[str, str | None]]]] | None] = field(
        default_factory=dict
    )
    _receivers: dict[str, list[tuple[str, str]]] | None = None
    _without: dict[tuple[str, str], bool] = field(default_factory=dict)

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
            for f in source_index.files(self.repo_dir, (".py",)):
                path = str(Path(f.path).resolve())
                text = self.before(path)
                if text is not None:
                    self._sources.append((path, text))
        return self._sources

    def texts(self, path: str) -> frozenset[str]:
        return self.key_texts.get(path, frozenset())

    def scope(self, patch: Patch) -> tuple[Scope, _Binding | None]:
        return scope(patch, self.modules, self.before, self.sources, self.flag_key, self.texts)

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
    base = Path(repo_dir).resolve()
    found = []
    for f in source_index.files(repo_dir, (".py",)):
        path = Path(f.path).resolve()
        if base != path and base not in path.parents:
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if _mentions(text, names):
            found.append(str(path))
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
    found = patches(source, context.names, context.flag_key, path)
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
        elsewhere = [(p, s, b) for p, s, b in held if s.kind == MODULE and b is not None and b.keyed == 0]
        this = [h for h in held if h not in elsewhere]
        if not this or any(not p.decidable or p.value is None for p, _, _ in this):
            continue
        values = {p.value for p, _, _ in this}
        if values == {removed}:
            if elsewhere or any(s.kind == MODULE and (b is None or b.other) for _, s, b in this):
                continue  # it pins other flags too: deleting it drops what it tests about them
            if any(p.reconfigured for p, _, _ in this):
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
        return source, [], set()
    return result, python_patches._with_definitions(removals, root, deleted), relied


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
        for path in candidate_files(self.repo_dir, names):
            key = os.path.abspath(path)
            if key in self.originals:
                continue
            try:
                source = mock_stubs._read_exact(path)
            except (OSError, UnicodeDecodeError):
                continue
            found: list[tuple[str, frozenset[str], frozenset[str]]] = []
            resolved, removed, relied = resolve(source, str(Path(path).resolve()), context, found)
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


def refusal_reason(source: str, path: str, context: Context, folded: frozenset[str]) -> str | None:
    """Why a patch of the accessor left in ``source`` stops the removal, or
    ``None``. Asked after the engine, of a run that folded a read in the
    module files ``folded`` (resolved paths)."""
    resolved = str(Path(path).resolve())
    found = patches(source, context.names, context.flag_key, resolved)
    if not found:
        return None
    root = syntax._parse(source, "python")
    spans = [(p.call.start_byte, p.call.end_byte) for p in found]
    imported: dict[str, list[tuple[str, str | None]]] | None = None
    for patch in found:
        # A patched `flag_is_active` changes no answer of `waffle.switch_is_active`. Asked of
        # every folded module: one may call another's read, whatever the test names.
        if folded and not patch.unnamed and all(context.reads_without(m, patch.name) for m in folded):
            continue
        scoped, binding = context.scope(patch)
        if scoped.kind == MODULE:
            if scoped.module not in folded or binding is None or (binding.keyed == 0 and not patch.unnamed):
                continue
        elif resolved not in folded:
            if imported is None:
                imported = _imported_names(root, resolved, context.modules)
            if not _reaches(_unit(patch, root), imported, folded, context, spans):
                continue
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
                + ", so the test runs the removed branch, which is gone"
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
