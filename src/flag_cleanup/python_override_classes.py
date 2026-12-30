"""Whether a test that pins the KEPT value can stay in a class pinned to the removed one.

.. code-block:: python

    @override_switch("new-checkout", active=True)      # removed value
    class CheckoutTests(TestCase):
        def test_new_page(self): ...                    # runs the removed value

        @override_switch("new-checkout", active=False)  # kept value
        def test_old_page(self): ...

The class goes, but ``test_old_page`` is about the branch that stays. It may
stay only when dropping the class pin changes nothing it runs, and what a
waffle class pin covers is fixed by Django: ``TestContextDecorator`` on a
``unittest.TestCase`` subclass wraps ``setUp``, enabling the pin before the
class's own ``setUp`` and disabling it as the first-registered cleanup. So the
removed value is live from ``setUp`` to the last cleanup: ``setUp``, the test
method's decorators outside its own pin, ``tearDown`` and every cleanup the
test registers. ``setUpClass``, ``setUpTestData``, ``_pre_setup`` and their
teardown twins run outside it, before and after, so the fold changes them no
more than it changes any test with no pin at all.

Everything in that window must be shown not to run the flag's read, by a
WHITELIST (sound by construction, not a list of hazards):

- every class of the test class's chain of bases is parsed: one of this
  checkout, found through the file's imports, or a test case of unittest,
  Django or Django REST framework; anything else (a third-party base, a
  ``metaclass=``, a relative import) stays unknown and the test is refused;
- those classes define nothing the test runner can call in the window but
  ``setUp``/``tearDown`` (and the async pair), whose bodies may only call
  ``super()``'s, assign ``self.x`` a value built without a call (or a Django
  request factory or test client), or test a value read without a call;
  any other method named like one of the runner's, or a dunder, refuses;
- class decorators on those classes, and the kept test's own decorators, are
  ones that run no project code: ``override_settings`` (unless the checkout
  listens to ``setting_changed``), ``modify_settings``, waffle pins of other
  flags, ``tag``, ``skip*``;
- the kept test, and every helper method of the chain it calls through
  ``self``, never register a cleanup (``addCleanup``, ``enterContext``, …) and
  never hand ``self`` itself to anything.

A test that passes keeps its own body, which ran on the kept value already.
"""

from __future__ import annotations

import itertools
import unittest
from collections.abc import Callable, Iterator
from dataclasses import dataclass
import re
from functools import lru_cache
from pathlib import Path

from tree_sitter import Node

from flag_cleanup import mock_stubs, source_index, syntax

#: Test cases of the frameworks whose machinery is known.
_FRAMEWORK_BASES = frozenset(
    {
        "object",
        "unittest.TestCase",
        "unittest.case.TestCase",
        "unittest.IsolatedAsyncioTestCase",
        "django.test.SimpleTestCase",
        "django.test.TestCase",
        "django.test.TransactionTestCase",
        "django.test.LiveServerTestCase",
        "django.test.testcases.SimpleTestCase",
        "django.test.testcases.TestCase",
        "django.test.testcases.TransactionTestCase",
        "django.test.testcases.LiveServerTestCase",
        "django.contrib.staticfiles.testing.StaticLiveServerTestCase",
        "rest_framework.test.APISimpleTestCase",
        "rest_framework.test.APITestCase",
        "rest_framework.test.APITransactionTestCase",
        "rest_framework.test.APILiveServerTestCase",
    }
)
#: Calls a ``setUp`` may make to build a value without running project code.
_INERT_CONSTRUCTORS = frozenset(
    {
        "django.test.RequestFactory",
        "django.test.AsyncRequestFactory",
        "django.test.Client",
        "django.test.AsyncClient",
        "django.test.client.RequestFactory",
        "django.test.client.AsyncRequestFactory",
        "django.test.client.Client",
        "django.test.client.AsyncClient",
        "rest_framework.test.APIRequestFactory",
        "rest_framework.test.APIClient",
    }
)
_WINDOW_HOOKS = frozenset({"setUp", "tearDown", "asyncSetUp", "asyncTearDown"})
#: Hooks the runner calls outside a class pin's window.
_OUTSIDE_HOOKS = frozenset(
    {"setUpClass", "tearDownClass", "setUpTestData", "_pre_setup", "_post_teardown", "_fixture_setup", "_fixture_teardown"}
)
#: Django's test-case attributes (5.x); unittest's are read from the running interpreter.
_DJANGO_NAMES = frozenset(
    {
        "async_client_class", "client_class", "databases", "setUpClass", "tearDownClass", "_validate_databases",
        "_add_databases_failures", "_remove_databases_failures", "__call__", "debug", "_setup_and_call",
        "_pre_setup", "_post_teardown", "settings", "modify_settings", "_databases_names", "_reset_sequences",
        "_fixture_setup", "_should_reload_connections", "_fixture_teardown", "serialized_rollback",
        "reset_sequences", "available_apps", "fixtures", "_should_check_constraints", "setUpTestData",
        "_enter_atomics", "_rollback_atomics", "captureOnCommitCallbacks", "_databases_support_transactions",
        "_databases_support_savepoints", "cls_atomics", "live_server_url", "allowed_host", "_start_server_thread",
        "_create_server", "_make_connections_override", "_tearDownClassInternal", "server_thread_class", "host",
        "port", "static_handler", "_overridden_settings", "_modified_settings", "_check_test_client_response",
        "_get_template_used", "_assert_template_used", "_assert_contains", "_assert_raises_or_warns_cm",
        "_assertFooMessage", "_assert_form_error", "_disallowed_database_msg", "_disallowed_connection_methods",
        # Django's public assertions: a chain class redefining one is project code.
        "assertRedirects", "assertURLEqual", "assertContains", "assertNotContains", "assertFormError",
        "assertFormSetError", "assertTemplateUsed", "assertTemplateNotUsed", "assertRaisesMessage",
        "assertWarnsMessage", "assertFieldOutput", "assertHTMLEqual", "assertHTMLNotEqual", "assertInHTML",
        "assertNotInHTML", "assertJSONEqual", "assertJSONNotEqual", "assertXMLEqual", "assertXMLNotEqual",
        "assertQuerySetEqual", "assertNumQueries",
    }
)
_CLEANUPS = frozenset(
    {
        "addCleanup", "enterContext", "addClassCleanup", "enterClassContext", "addAsyncCleanup",
        "enterAsyncContext", "doCleanups", "addModuleCleanup", "enterModuleContext", "_cleanups",
        "_class_cleanups",
    }
)
_PINS = frozenset({"override_flag", "override_switch", "override_sample"})


@lru_cache(maxsize=1)
def _runner_names() -> frozenset[str]:
    return frozenset(dir(unittest.TestCase)) | frozenset(dir(unittest.IsolatedAsyncioTestCase)) | _DJANGO_NAMES


def _text(node: Node | None) -> str:
    return "" if node is None else node.text.decode("utf-8", "replace")


def _flat(node: Node | None) -> str:
    return "".join(_text(node).split())


@dataclass
class _Class:
    node: Node
    #: The ``decorated_definition`` around it, or the class itself.
    outer: Node
    file: str
    bindings: dict[str, str]
    #: Module-level classes of its file by name.
    classes: dict[str, Node]


@dataclass
class _File:
    root: Node
    bindings: dict[str, str]
    classes: dict[str, Node]


def _written(node: Node) -> Iterator[Node]:
    """What a target or a ``case`` pattern writes: names, attributes and subscripts. A
    pattern's class, its keywords and a dotted constant are only read."""
    if node.type in ("identifier", "attribute", "subscript"):
        yield node
        return
    children = [c for c in node.named_children if c.type != "comment"]
    if node.type == "dotted_name" and len(children) > 1:
        return  # `case b.Base:` compares
    if node.type in ("dotted_name", "splat_pattern") and children and _text(children[0]) == "_":
        return  # `case _:` binds nothing
    if node.type in ("class_pattern", "keyword_pattern"):
        children = children[1:]
    for child in children:
        yield from _written(child)


def _targets(node: Node) -> set[str]:
    """The names a target binds. An attribute it writes is given as spelled (``b.Base``)
    and binds no name; a subscript binds none."""
    return {_flat(n) for n in _written(node) if n.type != "subscript"}


def _bound_in(node: Node, definitions: bool = False) -> set[str]:
    """The names ``node`` binds in its own scope, at any depth: by an assignment, a loop,
    ``with``, ``except``, ``match`` or a walrus (:func:`_targets`), and with ``definitions``
    by ``def``, ``class`` and imports too. The body of a function or a class is another
    scope, its defaults and bases are not."""
    found: set[str] = set()
    todo = [node]
    while todo:
        # A comprehension's loop is no `for_statement`: its names are its own, and a
        # walrus in one binds outside it.
        node = todo.pop()
        children = node.children
        if node.type in ("function_definition", "class_definition", "lambda"):
            if definitions and node.type != "lambda":
                found.add(_text(node.child_by_field_name("name")))
            fields = (node.child_by_field_name(f) for f in ("parameters", "return_type", "superclasses"))
            children = [c for c in fields if c is not None]
        elif node.type == "named_expression":
            found.add(_text(node.child_by_field_name("name")))
        elif node.type in ("assignment", "augmented_assignment", "for_statement"):
            left = node.child_by_field_name("left")
            # `x: T` alone binds nothing.
            if left is not None and (node.type != "assignment" or node.child_by_field_name("right") is not None):
                found |= _targets(left)
        elif node.type == "as_pattern_target":
            found |= _targets(node)
        elif node.type == "case_clause":
            found.update(*(_targets(c) for c in children if c.type == "case_pattern"))
            children = [c for c in children if c.type != "case_pattern"]
        elif definitions and node.type in ("import_statement", "import_from_statement"):
            found |= _imported(node)
        todo += children
    return found


def _imported(statement: Node) -> set[str]:
    names = statement.children_by_field_name("name")
    return {
        _text(n.child_by_field_name("alias")) if n.type == "aliased_import"
        else _text(n) if statement.type == "import_from_statement" else _text(n).split(".", 1)[0]
        for n in names
    }


def _bound_as_global(root: Node) -> set[str]:
    """The names a function or a class body declares ``global`` and binds."""
    found: set[str] = set()
    if b"global" not in root.text:  # root-text-ok: only whether it occurs
        return found
    for node in mock_stubs._walk(root):
        if node.type != "global_statement":
            continue
        body = node.parent
        while body is not None and (body.parent is None or body.parent.type not in ("function_definition", "class_definition")):
            body = body.parent
        if body is not None:
            found |= {_text(n) for n in node.named_children if n.type == "identifier"} & _bound_in(body, definitions=True)
    return found


def _literal(node: Node | None) -> str | None:
    """The text of a plain string literal."""
    if node is None or node.type != "string" or _text(node)[:1] not in "'\"":
        return None
    parts = [c for c in node.named_children if c.type not in ("string_start", "string_end")]
    if any(p.type != "string_content" or p.named_children for p in parts):
        return None
    return "".join(map(_text, parts))


def _is_module(node: Node | None) -> bool:
    """``sys.modules[…]``: this module, for all that is known of the key."""
    return node is not None and node.type == "subscript" and _flat(node.child_by_field_name("value")) in ("sys.modules", "modules")


def _is_namespace(node: Node | None) -> bool:
    """``globals()`` or ``sys.modules[…].__dict__``."""
    if node is None:
        return False
    if node.type == "attribute":
        return _text(node.child_by_field_name("attribute")) == "__dict__" and _is_module(node.child_by_field_name("object"))
    return node.type == "call" and _flat(node) == "globals()"


def _written_through_the_namespace(root: Node) -> set[str] | None:
    """The module names written as entries of ``globals()`` or attributes of
    ``sys.modules[…]``, anywhere in the file; ``None`` when one is computed."""
    found: set[str | None] = set()
    if b"globals" not in root.text and b"modules" not in root.text:  # root-text-ok: only whether they occur
        return set()

    def merged(value: Node | None) -> None:  # `update(…)`'s argument
        if value is None or value.type != "dictionary":
            found.add(None)
            return
        for pair in value.named_children:
            if pair.type != "comment":
                found.add(_literal(pair.child_by_field_name("key")) if pair.type == "pair" else None)

    for node in mock_stubs._walk(root):
        written: list[Node] = []
        if node.type in ("assignment", "augmented_assignment", "for_statement"):
            left = node.child_by_field_name("left")
            written = [] if left is None else list(_written(left))
            if node.type == "augmented_assignment" and _is_namespace(left):  # `globals() |= …`
                merged(node.child_by_field_name("right"))
        elif node.type in ("as_pattern_target", "delete_statement"):
            written = list(_written(node))
        elif node.type == "call":
            callee, arguments = node.child_by_field_name("function"), node.child_by_field_name("arguments")
            given = [] if arguments is None else [c for c in arguments.named_children if c.type != "comment"]
            if _text(callee) in ("setattr", "delattr") and given and _is_module(given[0]):
                found.add(_literal(given[1]) if len(given) > 1 else None)
            elif callee is not None and callee.type == "attribute" and _is_namespace(callee.child_by_field_name("object")):
                method = _text(callee.child_by_field_name("attribute"))
                if method in ("setdefault", "pop", "__setitem__", "__delitem__"):
                    found.add(_literal(given[0]) if given else None)
                elif method in ("clear", "popitem"):
                    found.add(None)
                elif method in ("update", "__ior__"):
                    for argument in given:
                        if argument.type == "keyword_argument":
                            found.add(_text(argument.child_by_field_name("name")))
                        else:
                            merged(argument)
        for target in written:
            if target.type == "subscript" and _is_namespace(target.child_by_field_name("value")):
                found.add(_literal(target.child_by_field_name("subscript")))
            elif target.type == "attribute" and _is_module(target.child_by_field_name("object")):
                found.add(_text(target.child_by_field_name("attribute")))
    return None if None in found else {name for name in found if name is not None}


def _bound_at_a_distance(root: Node) -> set[str] | None:
    """The module names bound by other than a module-level statement; ``None`` when
    that cannot be told."""
    written = _written_through_the_namespace(root)
    return None if written is None else written | _bound_as_global(root)


def _module_bindings(root: Node) -> dict[str, str] | None:
    """``name -> dotted`` for the module-level imports; ``None`` when a name is
    bound twice (which one wins depends on order) or the module writes a
    computed entry of its ``globals()``. An attribute the module writes (``b.Base = …``) is kept
    under its spelling, so that a lookup through it finds nothing."""
    assigned = _bound_at_a_distance(root)
    if assigned is None:
        return None
    found: dict[str, str] = {}

    def bind(name: str, dotted: str) -> bool:
        if name in found and found[name] != dotted:
            return False
        found[name] = dotted
        return True

    for node in root.named_children:
        assigned |= _bound_in(node)
        if node.type in ("try_statement", "if_statement", "with_statement", "for_statement", "while_statement", "match_statement"):
            # An import or a definition that only some runs bind.
            if any(n.type in ("import_statement", "import_from_statement", "class_definition", "function_definition") for n in mock_stubs._walk(node)):
                return None
        if node.type in ("function_definition", "decorated_definition"):
            inner = node.child_by_field_name("definition") if node.type == "decorated_definition" else node
            if inner is not None and inner.type == "function_definition":
                assigned.add(_text(inner.child_by_field_name("name")))
        if node.type == "import_from_statement" and any(c.type == "wildcard_import" for c in node.children):
            return None  # `from x import *` may rebind any name
        if node.type == "import_statement":
            for child in node.named_children:
                if child.type == "dotted_name":
                    head = _text(child).split(".", 1)[0]
                    if not bind(head, head):
                        return None
                elif child.type == "aliased_import":
                    if not bind(_text(child.child_by_field_name("alias")), _text(child.child_by_field_name("name"))):
                        return None
        elif node.type == "import_from_statement":
            module = node.child_by_field_name("module_name")
            if module is None or module.type != "dotted_name":
                if any(True for _ in node.children_by_field_name("name")):
                    # A relative import: the names it binds cannot be followed.
                    for child in node.children_by_field_name("name"):
                        target = child.child_by_field_name("alias") if child.type == "aliased_import" else child
                        found[_text(target)] = "\0relative"
                continue
            base = _text(module)
            for child in node.children_by_field_name("name"):
                if child.type == "dotted_name":
                    ok = bind(_text(child), f"{base}.{_text(child)}")
                elif child.type == "aliased_import":
                    ok = bind(_text(child.child_by_field_name("alias")), f"{base}.{_text(child.child_by_field_name('name'))}")
                else:
                    ok = False
                if not ok:
                    return None
    # A name both imported and assigned at module level: which one a class
    # sees depends on order.
    return None if assigned & set(found) else {**found, **{a: "\0rebound" for a in assigned if "." in a}}


def _module_classes(root: Node) -> dict[str, Node]:
    found: dict[str, Node] = {}
    for node in root.named_children:
        inner = node.child_by_field_name("definition") if node.type == "decorated_definition" else node
        if inner is not None and inner.type == "class_definition":
            found[_text(inner.child_by_field_name("name"))] = inner
    return found


class _Checkout:
    def __init__(self, repo_dir: str) -> None:
        self.repo_dir = repo_dir
        self._files: dict[str, _File | None] = {}
        self._modules = None
        self._listens: bool | None = None
        self._texts: list[str] | bool | None = None
        self._sources: list[tuple[str, str]] | bool | None = None
        self._names: dict[str, set[str]] | None = None

    def file(self, path: str) -> _File | None:
        if path not in self._files:
            try:
                text = Path(path).read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                self._files[path] = None
                return None
            root = syntax._parse(text, "python")
            bindings = None if root.has_error else _module_bindings(root)
            self._files[path] = None if bindings is None else _File(root, bindings, _module_classes(root))
        return self._files[path]

    def module(self, dotted: str) -> str | None:
        if self._modules is None:
            from flag_cleanup.python_accessor_patches import Modules

            self._modules = Modules(self.repo_dir)
        found = self._modules.find(dotted)
        return next(iter(found)) if len(found) == 1 else None

    def sources(self) -> list[tuple[str, str]] | None:
        """``(resolved path, text)`` of every ``.py`` file of the checkout,
        read once; ``None`` when one cannot be read."""
        if self._sources is None:
            sources: list[tuple[str, str]] = []
            for f in source_index.files(self.repo_dir, (".py",), with_ignored=True):
                try:
                    sources.append((str(Path(f.path).resolve()), Path(f.path).read_text(encoding="utf-8", errors="replace")))
                except FileNotFoundError:
                    continue
                except OSError:
                    self._sources = False
                    return None
            self._sources = sources
        return None if self._sources is False else self._sources

    def texts(self) -> list[str] | None:
        """Every ``.py`` text of the checkout, read once; ``None`` when one
        cannot be read."""
        if self._texts is None:
            sources = self.sources()
            self._texts = False if sources is None else [text for _path, text in sources]
        return None if self._texts is False else self._texts

    def _module_names(self) -> dict[str, set[str]]:
        """Every dotted name a ``.py`` file may be imported as (each suffix of
        its path, as the import root is not known), to the files."""
        if self._names is None:
            names: dict[str, set[str]] = {}
            root = Path(source_index.checkout_root(self.repo_dir)).resolve()
            for path, _text in self.sources() or []:
                try:
                    parts = list(Path(path).relative_to(root).with_suffix("").parts)
                except ValueError:
                    continue
                if parts and parts[-1] == "__init__":
                    parts = parts[:-1]
                for i in range(len(parts)):
                    names.setdefault(".".join(parts[i:]), set()).add(path)
            self._names = names
        return self._names

    def modules_named(self, dotted: str) -> set[str]:
        """The checkout's files importing ``dotted`` may run (the module and
        each package above it, every file each may be)."""
        names = self._module_names()
        parts = dotted.split(".")
        found: set[str] = set()
        for i in range(1, len(parts) + 1):
            found |= names.get(".".join(parts[:i]), set())
        return found

    def modules_exactly(self, dotted: str) -> set[str]:
        """The checkout's files that may be the module ``dotted`` itself."""
        return set(self._module_names().get(dotted, set()))

    def importers(self, member: str) -> set[str]:
        """Every ``.py`` file of the checkout that may import ``member``: its
        module name (the file's, or its package's for an ``__init__.py``) is an
        identifier of one of its imports, or a component of a string in it."""
        path = Path(member)
        name = path.parent.name if path.name == "__init__.py" else path.stem
        word = re.compile(rf"(?<![\w]){re.escape(name)}(?![\w])")
        found: set[str] = set()
        for other, text in self.sources() or []:
            if other == member or not word.search(text):
                continue
            root = syntax._parse(text, "python")
            for node in mock_stubs._walk(root):
                if node.type == "identifier" and _text(node) == name:
                    statement = node.parent
                    while statement is not None and statement.type not in (
                        "import_statement", "import_from_statement", "module", "block"
                    ):
                        statement = statement.parent
                    if statement is not None and statement.type in ("import_statement", "import_from_statement"):
                        found.add(other)
                        break
                elif node.type == "string" and re.search(rf"(?:^|[./\\]){re.escape(name)}(?:$|[./])", _text(node).strip("'\"")):
                    found.add(other)
                    break
                elif node.type == "ERROR":
                    found.add(other)
                    break
        return found

    def rebinds(self, names: set[str]) -> bool:
        """Whether any module of the checkout assigns an attribute of a class
        named in ``names`` (``Base.setUp = f``) or hands one to ``setattr`` /
        ``delattr``: a method bound after the class's definition is one this
        module never read."""
        texts = self.texts()
        if texts is None:
            return True
        alternatives = "|".join(re.escape(n) for n in sorted(names))
        pattern = re.compile(
            rf"\b(?:{alternatives})\s*\.\s*\w+\s*(?:[-+*/%&|^@]|<<|>>|\*\*|//)?=(?!=)"
            rf"|\b(?:set|del)attr\(\s*(?:{alternatives})\b"
        )
        return any(pattern.search(t) for t in texts)

    def listens_to_setting_changed(self) -> bool:
        """Whether project code may run when a setting is overridden."""
        if self._listens is None:
            self._listens = False
            for f in source_index.files(self.repo_dir, (".py",)):
                try:
                    if "setting_changed" in Path(f.path).read_text(encoding="utf-8", errors="replace"):
                        self._listens = True
                        break
                except OSError:
                    self._listens = True
                    break
        return self._listens


def _dotted(expression: Node, bindings: dict[str, str]) -> str | None:
    if expression.type == "identifier":
        return bindings.get(_text(expression))
    if expression.type == "attribute":
        if _flat(expression) in bindings:
            return bindings[_flat(expression)]
        head = expression.child_by_field_name("object")
        inner = None if head is None else _dotted(head, bindings)
        return None if inner is None else f"{inner}.{_text(expression.child_by_field_name('attribute'))}"
    return None


def _resolve_base(
    expression: Node, owner: _Class, checkout: _Checkout, depth: int = 0
) -> _Class | str | None:
    """The base class ``expression`` (in ``owner``'s file) names: a parsed
    class of the checkout, the dotted name of a known framework base, or
    ``None`` when it cannot be told."""
    if expression.type == "identifier" and _text(expression) == "object":
        return "object"
    if expression.type == "identifier" and _text(expression) in owner.classes:
        if _text(expression) in owner.bindings:
            return None
        node = owner.classes[_text(expression)]
        return _class_of(node, owner.file, owner.bindings, owner.classes)
    dotted = _dotted(expression, owner.bindings)
    if dotted is None or "\0" in dotted:
        return None
    return _resolve_dotted(dotted, checkout, depth)


def _resolve_dotted(dotted: str, checkout: _Checkout, depth: int) -> _Class | str | None:
    if dotted in _FRAMEWORK_BASES:
        return dotted
    if depth > 3 or "." not in dotted:
        return None
    module, name = dotted.rsplit(".", 1)
    path = checkout.module(module)
    if path is None:
        return None
    parsed = checkout.file(path)
    if parsed is None:
        return None
    if name in parsed.classes:
        if name in parsed.bindings:
            return None
        return _class_of(parsed.classes[name], path, parsed.bindings, parsed.classes)
    # One re-export hop: the module imports the name from elsewhere.
    again = parsed.bindings.get(name)
    return None if again is None or "\0" in again else _resolve_dotted(again, checkout, depth + 1)


def _class_of(node: Node, file: str, bindings: dict[str, str], classes: dict[str, Node]) -> _Class:
    outer = node.parent if node.parent is not None and node.parent.type == "decorated_definition" else node
    return _Class(node, outer, file, bindings, classes)


def _decorator_calls(outer: Node) -> list[Node]:
    out = []
    for decorator in (c for c in outer.children if c.type == "decorator"):
        inner = [c for c in decorator.named_children if c.type != "comment"]
        out.append(inner[0] if len(inner) == 1 else decorator)
    return out


_SETTINGS_DECORATORS = frozenset(
    f"django.test{m}.{n}" for m in ("", ".utils") for n in ("override_settings", "modify_settings")
)
_TAGS = frozenset({"django.test.tag", "django.test.utils.tag"})
_SKIPS = frozenset(
    f"unittest{m}.{n}" for m in ("", ".case") for n in ("skip", "skipIf", "skipUnless", "expectedFailure")
)
_WAFFLE_PINS = frozenset(f"waffle.testutils.{n}" for n in _PINS)


def _inert_decorator(expression: Node, flag_names: frozenset[str], checkout: _Checkout, bindings: dict[str, str]) -> bool:
    """A decorator that runs no project code around what it decorates, named
    through the file's imports (a project's own ``tag`` or ``skip`` is not)."""
    callee = expression.child_by_field_name("function") if expression.type == "call" else expression
    dotted = None if callee is None else _dotted(callee, bindings)
    if dotted is None or "\0" in dotted:
        return False
    if dotted in _WAFFLE_PINS:
        # Another flag's pin; this flag's pins are judged by the caller.
        return expression.type == "call" and not _pins_flag(expression, flag_names)
    if dotted in _SETTINGS_DECORATORS:
        return not checkout.listens_to_setting_changed()
    return dotted.startswith("pytest.mark.") or dotted in _TAGS or dotted in _SKIPS


def _pins_flag(call: Node, flag_names: frozenset[str]) -> bool:
    arguments = call.child_by_field_name("arguments")
    children = [] if arguments is None else [c for c in arguments.named_children if c.type != "comment"]
    if not children:
        return True
    first = children[0]
    if first.type == "keyword_argument":
        first = first.child_by_field_name("value")
    if first is None:
        return True
    if first.type == "string":
        parts = [c for c in first.named_children if c.type == "string_content"]
        return len(parts) != 1 or _text(parts[0]) in flag_names
    return True  # a name: it may hold this flag's key


#: Class attributes the runner reads outside a pin's window.
_OUTSIDE_ATTRIBUTES = frozenset({"databases", "fixtures", "available_apps", "serialized_rollback", "reset_sequences"})
_DATA = frozenset(
    {
        "string", "string_start", "string_content", "string_end", "escape_sequence", "concatenated_string",
        "integer", "float", "true", "false", "none", "list", "tuple", "set", "dictionary", "pair",
        "unary_operator", "parenthesized_expression", "comment",
    }
)


def _data(node: Node | None) -> bool:
    """A value made of literals only."""
    return node is not None and all(n.type in _DATA or not n.is_named for n in mock_stubs._walk(node))


def _call_free(node: Node | None) -> bool:
    return node is not None and not any(
        n.type in ("call", "await", "yield", "named_expression", "lambda") for n in mock_stubs._walk(node)
    )


def _plain(node: Node | None, members: frozenset[str]) -> bool:
    """A value read without running project code: literals, ``self.<attr>``
    that is not a method or property of the chain, and ``and``/``or``/``not``
    of those. A comparison or another name could call project code."""
    if node is None:
        return False
    for n in mock_stubs._walk(node):
        if not n.is_named or n.type in _DATA or n.type in ("boolean_operator", "not_operator"):
            continue
        if n.type == "attribute":
            head = n.child_by_field_name("object")
            if head is None or head.type != "identifier" or _text(head) != "self":
                return False
            if _text(n.child_by_field_name("attribute")) in members:
                return False
            continue
        if n.type == "identifier" and n.parent is not None and n.parent.type == "attribute":
            continue  # `self` or the member's name, judged above
        return False
    return True


def _reads_no_member(node: Node, members: frozenset[str]) -> bool:
    """``node`` reads no ``self.<member>`` that is code (a property, a method)."""
    for n in mock_stubs._walk(node):
        if n.type == "attribute":
            head = n.child_by_field_name("object")
            if head is not None and _text(head) in ("self", "cls") and _text(n.child_by_field_name("attribute")) in members:
                return False
    return True


def _inert_statement(statement: Node, hook: str, cls: _Class, members: frozenset[str]) -> bool:
    if statement.type in ("pass_statement", "comment"):
        return True
    if statement.type == "expression_statement":
        children = [c for c in statement.named_children if c.type != "comment"]
        if len(children) != 1:
            return False
        only = children[0]
        if only.type == "string":
            return True
        if only.type == "call":
            # super().<hook>() / super(C, self).<hook>() / Base.<hook>(self)
            function = only.child_by_field_name("function")
            arguments = only.child_by_field_name("arguments")
            args = [] if arguments is None else [c for c in arguments.named_children if c.type != "comment"]
            if function is None or function.type != "attribute" or _text(function.child_by_field_name("attribute")) != hook:
                return False
            head = function.child_by_field_name("object")
            if head is not None and head.type == "call" and _flat(head.child_by_field_name("function")) == "super":
                inner = head.child_by_field_name("arguments")
                return not args and all(c.type in ("identifier",) for c in (inner.named_children if inner else []))
            return False  # `Base.setUp(self)` may name a class outside the chain
        if only.type == "assignment":
            left, right = only.child_by_field_name("left"), only.child_by_field_name("right")
            if left is None or left.type != "attribute" or _text(left.child_by_field_name("object")) != "self":
                return False
            if right is None:
                return False
            if _plain(right, members):
                return True
            if right.type == "call":
                arguments = right.child_by_field_name("arguments")
                dotted = _dotted(right.child_by_field_name("function"), cls.bindings)
                return dotted in _INERT_CONSTRUCTORS and (
                    arguments is None or all(_data(a) for a in arguments.named_children if a.type != "comment")
                )
            return False
        return False
    if statement.type == "if_statement":
        condition = statement.child_by_field_name("condition")
        if not _plain(condition, members):
            return False
        blocks = [statement.child_by_field_name("consequence")]
        for clause in statement.children_by_field_name("alternative"):
            if clause.type == "elif_clause":
                if not _plain(clause.child_by_field_name("condition"), members):
                    return False
                blocks.append(clause.child_by_field_name("consequence"))
            else:
                blocks.append(clause.child_by_field_name("body"))
        return all(b is not None and all(_inert_statement(s, hook, cls, members) for s in b.named_children) for b in blocks)
    if statement.type == "raise_statement":
        raised = [c for c in statement.named_children if c.type != "comment"]
        return len(raised) == 1 and (
            raised[0].type == "identifier" and _dotted(raised[0], cls.bindings) in ("unittest.SkipTest", "unittest.case.SkipTest")
            or raised[0].type == "identifier" and _text(raised[0]) in ("AssertionError", "NotImplementedError")
        )
    if statement.type == "return_statement":
        value = [c for c in statement.named_children if c.type != "comment"]
        return not value or _plain(value[0], members)
    return False


#: Framework class names a project could patch (``TestCase.setUp = f``).
_FRAMEWORK_NAMES = frozenset({"TestCase", "SimpleTestCase", "TransactionTestCase"})


def _defined_more_than_once(root: Node, name: str) -> bool:
    """Whether module ``root`` binds ``name`` more than once: a class, a
    function, an import, or anything :func:`_bound_in` reads."""
    distant = _bound_at_a_distance(root)
    if distant is None:
        return True
    count = int(name in distant)
    for node in root.named_children:
        count += name in _bound_in(node)
        inner = node.child_by_field_name("definition") if node.type == "decorated_definition" else node
        if inner is not None and inner.type in ("class_definition", "function_definition"):
            count += _text(inner.child_by_field_name("name")) == name
        elif node.type in ("import_statement", "import_from_statement"):
            count += name in _imported(node)
    return count > 1


def defines_its_own(
    data: bytes, offsets: list[int], path: str, deleted: tuple[str, str], checkout: _Checkout
) -> bool:
    """Whether every mention of a test's name at ``offsets`` (characters of
    ``data``, the text of ``path``) is the name of a ``def`` that has nothing to
    do with the test of that name in the class ``deleted`` (its resolved file
    and name): a function outside any class, or a method of a class that does
    not inherit from it. A mention in a string, a comment, a call or an
    attribute is not one, nor is any in a file that does not parse."""
    text = data.decode("utf-8", "replace")
    if not all(re.search(r"\bdef[ \t]+$", text[max(0, o - 40) : o]) for o in offsets):
        return False  # a use: no need to parse
    root = syntax._parse(text, "python")
    if root.has_error:
        return False
    for offset in offsets:
        at = len(text[:offset].encode("utf-8"))
        node = root.descendant_for_byte_range(at, at)
        function = None if node is None else node.parent
        if function is None or function.type != "function_definition" or function.child_by_field_name("name") != node:
            return False
        scope = function.parent
        while scope is not None and scope.type not in ("class_definition", "function_definition", "lambda", "module"):
            scope = scope.parent
        if scope is not None and scope.type == "class_definition" and _may_inherit(scope, path, deleted, checkout):
            return False
    return True


def _bases(cls: _Class, checkout: _Checkout) -> list[tuple[Node, _Class | str | None]]:
    """Each base ``cls`` spells and what it names (:func:`_resolve_base`); ``None`` too when
    its module binds the name more than once: which one the base is depends on order."""
    superclasses = cls.node.child_by_field_name("superclasses")
    found: list[tuple[Node, _Class | str | None]] = []
    for base in [] if superclasses is None else [c for c in superclasses.named_children if c.type != "comment"]:
        resolved = _resolve_base(base, cls, checkout)
        if isinstance(resolved, _Class):
            module, name = checkout.file(resolved.file), _text(resolved.node.child_by_field_name("name"))
            if module is None or _defined_more_than_once(module.root, name):
                resolved = None
        found.append((base, resolved))
    return found


def _may_inherit(definition: Node, path: str, deleted: tuple[str, str], checkout: _Checkout) -> bool:
    """Whether class ``definition`` of ``path`` may have ``deleted`` (a resolved
    file and a class name) among its bases. One base that cannot be told is
    enough."""
    superclasses = definition.child_by_field_name("superclasses")
    if superclasses is None or not [c for c in superclasses.named_children if c.type != "comment"]:
        return False
    outer = definition.parent if definition.parent is not None and definition.parent.type == "decorated_definition" else definition
    parsed = checkout.file(path)
    if parsed is None or outer.parent is None or outer.parent.type != "module":
        return True  # its bases may be names of the block around it
    todo = [_Class(definition, outer, path, parsed.bindings, parsed.classes)]
    seen: set[tuple[str, int]] = set()
    while todo:
        cls = todo.pop()
        file, name = str(Path(cls.file).resolve()), _text(cls.node.child_by_field_name("name"))
        if (file, name) == deleted:
            return True
        if (file, cls.node.start_byte) in seen:
            continue
        seen.add((file, cls.node.start_byte))
        for _, resolved in _bases(cls, checkout):
            if resolved is None:
                return True
            if isinstance(resolved, _Class):
                todo.append(resolved)
    return False


def class_tests(definition: Node) -> tuple[list[str], set[str]]:
    """The tests a class body binds, a nested class's as ``Inner.test_x``, each once, and
    every name it binds for certain. A test is a ``def``, or a name given a lambda or a
    function this file defines (``test_b = _check``), under an ``if`` or a ``try`` too. For the
    report only: what a call returns, an import or an unpacking binds, or a decorator or a
    loader makes, is not read."""
    top = definition
    while top.parent is not None:
        top = top.parent
    functions: tuple[set[str], set[str]] | None = None
    tests: dict[str, None] = {}
    names: set[str] = set()

    def is_function(value: Node | None, scope: dict[str, bool]) -> bool:
        nonlocal functions
        if value is None or value.type not in ("lambda", "identifier", "attribute"):
            return False
        if value.type == "lambda":
            return True
        if value.type == "identifier" and _text(value) in scope:
            return scope[_text(value)]
        if functions is None:
            every = [n for n in mock_stubs._walk(top) if n.type == "function_definition"]
            data = {name for statement in top.named_children for name in _bound_in(statement)}
            functions = (
                {_text(n.child_by_field_name("name")) for n in every if _in_module_scope(n)} - data,
                {_text(n.child_by_field_name("name")) for n in every},
            )
        module, anywhere = functions
        return _text(value) in module if value.type == "identifier" else _text(value.child_by_field_name("attribute")) in anywhere

    def read(node: Node, prefix: str, scope: dict[str, bool], certain: bool) -> None:
        for statement in node.named_children:
            inner = statement.child_by_field_name("definition") if statement.type == "decorated_definition" else statement
            if inner is None:
                continue
            if inner.type in ("function_definition", "class_definition"):
                name = _text(inner.child_by_field_name("name"))
                scope[name] = inner.type == "function_definition"
                if certain and not prefix:
                    names.add(name)
                if inner.type == "class_definition":
                    body = inner.child_by_field_name("body")
                    if body is not None:
                        read(body, f"{prefix}{name}.", {}, certain)
                elif name.startswith("test"):
                    tests[prefix + name] = None
            elif inner.type not in ("comment", "lambda"):
                assignment = inner.named_children[0] if inner.type == "expression_statement" and inner.named_children else None
                bound, value = set(), assignment
                while value is not None and value.type == "assignment":  # `a = b = f`
                    left, value = value.child_by_field_name("left"), value.child_by_field_name("right")
                    if left is not None and left.type == "identifier" and value is not None:
                        bound.add(_text(left))
                function = bool(bound) and is_function(value, scope)
                scope.update(dict.fromkeys(_bound_in(inner, definitions=True), False))
                scope.update(dict.fromkeys(bound, function))
                if certain and not prefix:
                    names.update(bound)
                for name in sorted(n for n in bound if n.startswith("test")):
                    if function:
                        tests[prefix + name] = None
                    elif certain and _data(value):  # `test_x = None` takes it away
                        tests.pop(prefix + name, None)
                if inner.type != "expression_statement":
                    read(inner, prefix, scope, False)

    body = definition.child_by_field_name("body")
    if body is not None:
        read(body, "", {}, True)
    return list(tests), names


def _in_module_scope(node: Node) -> bool:
    current = node.parent
    while current is not None:
        if current.type in ("function_definition", "class_definition", "lambda"):
            return False
        current = current.parent
    return True


def still_bound(outer: Node, name: str, root: Node, gone: list[tuple[int, int]]) -> bool:
    """Whether the definition ``outer`` of ``name`` is what its module ends up with, once
    the spans ``gone`` are deleted: it and each class around it are plain statements of
    their body, and nothing after them binds the name again or deletes it."""
    distant = _bound_at_a_distance(root)
    tail = name
    while True:
        body = outer.parent
        if body is None or body.type not in ("module", "block") or (
            body.type == "block" and (body.parent is None or body.parent.type != "class_definition")
        ):
            return False
        head = tail.split(".", 1)[0]
        for statement in body.named_children:
            if statement.start_byte <= outer.start_byte or any(a <= statement.start_byte < b for a, b in gone):
                continue
            deleted = {t for n in mock_stubs._walk(statement) if n.type == "delete_statement" for t in _targets(n)}
            inner = statement.child_by_field_name("definition") if statement.type == "decorated_definition" else statement
            if {head, tail} & (_bound_in(inner, definitions=True) | deleted):
                return False
        if body.type == "module":
            return distant is not None and head not in distant
        definition = body.parent
        outer = definition.parent if definition.parent is not None and definition.parent.type == "decorated_definition" else definition
        tail = f"{_text(definition.child_by_field_name('name'))}.{tail}"


def inherited_tests(definition: Node, path: str, root: Node, repo_dir: str) -> tuple[list[str], list[str]]:
    """The tests class ``definition`` of ``path`` inherits, as ``Mixin.test_x``, and the
    spelling of each base whose tests cannot be looked up. For the report only."""
    bindings, checkout = _module_bindings(root), _Checkout(repo_dir)
    inherited: list[str] = []
    unread: list[str] = []
    if bindings is None:
        superclasses = definition.child_by_field_name("superclasses")
        spelled = [] if superclasses is None else [c for c in superclasses.named_children if c.type not in ("comment", "keyword_argument")]
        return [], [_flat(b) for b in spelled if _flat(b) != "object"]
    start = _class_of(definition, path, bindings, _module_classes(root))
    todo, seen, named = [start], set(), set()
    while todo:
        cls = todo.pop(0)
        if (cls.file, cls.node.start_byte) in seen:
            continue
        seen.add((cls.file, cls.node.start_byte))
        tests, names = class_tests(cls.node)
        own = [t for t in tests if "." not in t]
        if cls is not start:  # identity: one _Class per parse
            inherited += [f"{_text(cls.node.child_by_field_name('name'))}.{t}" for t in own if t not in named]
        named |= names | set(own)
        for base, resolved in _bases(cls, checkout):
            if isinstance(resolved, _Class):
                todo.append(resolved)
            elif resolved is None and base.type != "keyword_argument":
                unread.append(_flat(base))
    return inherited, list(dict.fromkeys(unread))


def _function_name(node: Node) -> tuple[str, Node, Node] | None:
    """``(name, function, outer)`` of a method statement in a class body."""
    inner = node.child_by_field_name("definition") if node.type == "decorated_definition" else node
    if inner is None or inner.type != "function_definition":
        return None
    return _text(inner.child_by_field_name("name")), inner, node


def survivors(
    class_outer: Node,
    class_pin: Node,
    kept: list[Node],
    path: str,
    root: Node,
    repo_dir: str,
    flag_names: frozenset[str],
) -> list[Node] | None:
    """The tests of ``kept`` (``function_definition`` nodes of the class
    ``class_outer`` holds, each pinned to the kept value by its own
    decorators) that run nothing in the class pin's window that can reach the
    flag (see the module docstring). ``class_pin`` is the removed-value
    decorator of the class. ``None`` when the window the whole class shares
    (its chain, its decorators, ``setUp``/``tearDown``) cannot be shown
    inert: then every test of the class may reach the read."""
    bindings = _module_bindings(root)
    if bindings is None:
        return None
    checkout = _Checkout(repo_dir)
    definition = class_outer.child_by_field_name("definition")
    if definition is None:
        return None
    start = _class_of(definition, path, bindings, _module_classes(root))
    chain: list[_Class] = []
    todo: list[_Class] = [start]
    seen: set[tuple[str, int]] = set()
    while todo:
        cls = todo.pop()
        if (cls.file, cls.node.start_byte) in seen:
            continue
        seen.add((cls.file, cls.node.start_byte))
        chain.append(cls)
        if len(chain) > 32:
            return None
        superclasses = cls.node.child_by_field_name("superclasses")
        for base in [] if superclasses is None else [c for c in superclasses.named_children if c.type != "comment"]:
            if base.type in ("keyword_argument", "list_splat", "dictionary_splat"):
                return None  # metaclass=, or bases this cannot list
            resolved = _resolve_base(base, cls, checkout)
            if resolved is None:
                return None
            if isinstance(resolved, _Class):
                todo.append(resolved)
    # A chain class defined twice in its module (a base binds whichever
    # definition comes first, the lookup here the last), or whose attributes
    # any module assigns after the fact, is not the class this read.
    for cls in chain:
        parsed = checkout.file(cls.file) if cls.file != path else _File(root, bindings, _module_classes(root))
        if parsed is None or _defined_more_than_once(parsed.root, _text(cls.node.child_by_field_name("name"))):
            return None
    names = {_text(c.node.child_by_field_name("name")) for c in chain} | _FRAMEWORK_NAMES
    if checkout.rebinds(names):
        return None
    # The same as a loop's or a `with`'s target, or in an unpacking.
    if any("." in b and b.split(".")[-2] in names for cls in chain for b in cls.bindings):
        return None
    hooks: dict[str, list[tuple[_Class, Node]]] = {}
    helpers: dict[str, list[tuple[_Class, Node]]] = {}
    members: set[str] = set()
    for cls in chain:
        for call in _decorator_calls(cls.outer) if cls.outer.id != cls.node.id else []:
            if cls is start and call.parent is not None and call.parent.id == class_pin.id:  # identity: one _Class per parse
                continue
            if not _inert_decorator(call, flag_names, checkout, cls.bindings):
                return None
        body = cls.node.child_by_field_name("body")
        for statement in [] if body is None else body.named_children:
            if statement.type in ("comment", "pass_statement", "class_definition"):
                continue
            if statement.type == "expression_statement":
                only = [c for c in statement.named_children if c.type != "comment"]
                if len(only) == 1 and only[0].type == "string":
                    continue
                if len(only) == 1 and only[0].type == "assignment":
                    left = only[0].child_by_field_name("left")
                    name = _text(left)
                    # A plain value only: a name or a call could bind a
                    # function, which the instance would call as a method.
                    plain = _data(only[0].child_by_field_name("right"))
                    if plain and left is not None and left.type == "identifier" and not name.startswith("__") and (
                        name not in _runner_names() and name not in _WINDOW_HOOKS or name in _OUTSIDE_ATTRIBUTES
                    ):
                        continue
                return None
            named = _function_name(statement)
            if named is None:
                return None
            name, function, outer = named
            decorated = outer.id != function.id
            if name.startswith("test"):
                if cls is not start:  # identity: one _Class per parse
                    return None  # an inherited test would lose the class pin
                continue
            if name in _WINDOW_HOOKS:
                if decorated:
                    return None
                hooks.setdefault(name, []).append((cls, function))
            elif name in _OUTSIDE_HOOKS:
                continue
            elif name.startswith("__") or name in _runner_names():
                return None
            else:
                helpers.setdefault(name, []).append((cls, function))
                if decorated:
                    members.add(name)
    frozen_members = frozenset(members | set(helpers))
    for name, defined in hooks.items():
        for cls, function in defined:
            block = function.child_by_field_name("body")
            if block is None or not all(_inert_statement(s, name, cls, frozen_members) for s in block.named_children):
                return None
    # The class pin also saves and deletes a waffle row, which fires model
    # signals: a project receiver listening to every model runs there. Every
    # kept-value pin this pass drops does the same (its own row), so that is
    # the pass's existing residue, not this rule's.
    return [t for t in kept if _kept_test_is_closed(t, helpers, flag_names, checkout, bindings)]


def survives(
    class_outer: Node,
    class_pin: Node,
    kept: list[Node],
    path: str,
    root: Node,
    repo_dir: str,
    flag_names: frozenset[str],
) -> bool:
    """Whether every test in ``kept`` survives (:func:`survivors`)."""
    closed = survivors(class_outer, class_pin, kept, path, root, repo_dir, flag_names)
    return closed is not None and len(closed) == len(kept)


def _kept_test_is_closed(
    test: Node,
    helpers: dict[str, list[tuple[_Class, Node]]],
    flag_names: frozenset[str],
    checkout: _Checkout,
    bindings: dict[str, str],
) -> bool:
    outer = test.parent if test.parent is not None and test.parent.type == "decorated_definition" else test
    for call in _decorator_calls(outer) if outer.id != test.id else []:
        callee = call.child_by_field_name("function") if call.type == "call" else call
        if _flat(callee).rsplit(".", 1)[-1] in _PINS and call.type == "call" and _pins_flag(call, flag_names):
            continue  # the test's own pin (the caller holds it to the kept value)
        if not _inert_decorator(call, flag_names, checkout, bindings):
            return False
    todo = [test]
    seen: set[int] = set()
    while todo:
        function = todo.pop()
        if function.id in seen:
            continue
        seen.add(function.id)
        body = function.child_by_field_name("body")
        for node in mock_stubs._walk(body) if body is not None else []:
            if node.type == "identifier" and _text(node) in _CLEANUPS:
                return False
            if node.type == "identifier" and _text(node) == "super":
                # super().<m>() runs a base's <m>: follow it as self.<m>.
                call = node.parent
                member = call.parent if call is not None and call.type == "call" else None
                if member is None or member.type != "attribute" or member.child_by_field_name("object").id != call.id:
                    return False
                for _, helper in helpers.get(_text(member.child_by_field_name("attribute")), []):
                    todo.append(helper)
                continue
            if node.type == "identifier" and _text(node) == "self":
                parent = node.parent
                if parent is None or parent.type != "attribute" or parent.child_by_field_name("object").id != node.id:
                    return False
                member = _text(parent.child_by_field_name("attribute"))
                if member.startswith("test"):
                    return False  # another test of the class, which goes
                for _, helper in helpers.get(member, []):
                    todo.append(helper)
    return True


# --- A kept-value pin held by a ``with`` in the test's body. ---
#
# .. code-block:: python
#
#     @override_switch("new-checkout", active=True)       # removed value
#     class CheckoutTests(TestCase):
#         def test_both(self):
#             with override_switch("new-checkout", active=False):
#                 old = page()
#             new = page()                                 # the removed value
#
#         def test_old_pages(self):
#             for name in ["home", "cart"]:
#                 with self.subTest(name=name), override_switch("new-checkout", active=False):
#                     self.assertEqual(page(name), "old")
#
# What a test runs outside its kept ``with`` runs on the class's removed value.
# A call there off a short whitelist may reach the read: the test exercised
# both values, and goes as any test pinning both values does (``BOTH``). When
# nothing outside is off the whitelist and every kept ``with`` sits in a loop
# over literal rows, the test is about the branch that stays (``KEPT``): the
# caller still holds it to the rest of :func:`survives`. Anything else is
# ``None``: the class is left, as before.

BOTH = "both"
KEPT = "kept"

_PRODUCT = frozenset({"itertools.product"})
#: What a loop over literal rows may bind: names, unpacked.
_TARGETS = frozenset({"identifier", "pattern_list", "tuple_pattern", "list_pattern", "tuple", "list"})
#: The runner's assertions that only compare the values handed to them: no
#: callable, no response, no template, no query count.
_PURE_ASSERTS = frozenset(
    {
        "assertEqual", "assertNotEqual", "assertTrue", "assertFalse", "assertIs", "assertIsNot",
        "assertIsNone", "assertIsNotNone", "assertIn", "assertNotIn", "assertGreater",
        "assertGreaterEqual", "assertLess", "assertLessEqual", "assertAlmostEqual",
    }
)


def _whitelisted(call: Node, bindings: dict[str, str]) -> bool:
    """A call that runs no project code: one of the runner's assertions or
    ``subTest`` on ``self``, ``itertools.product``."""
    function = call.child_by_field_name("function")
    if function is None:
        return False
    if function.type == "attribute":
        head = function.child_by_field_name("object")
        name = _text(function.child_by_field_name("attribute"))
        return (
            head is not None and head.type == "identifier" and _text(head) == "self"
            and (name == "subTest" or name.startswith("assert") and name in _runner_names())
        )
    return _dotted(function, bindings) in _PRODUCT


def _off_whitelist(node: Node, bindings: dict[str, str], skip: frozenset[int]) -> bool:
    """Whether ``node`` may run code off the whitelist: a call not on it, an
    ``await`` or a ``yield``. Subtrees in ``skip`` (kept ``with`` statements,
    judged on their own) are not looked at."""
    todo = [node]
    while todo:
        current = todo.pop()
        if current.id in skip:
            continue
        if current.type in ("await", "yield") and current.is_named:
            return True
        if current.type == "call" and not _whitelisted(current, bindings):
            return True
        todo.extend(current.children)
    return False


def _operands_inert(call: Node, loop_names: frozenset[str]) -> bool:
    """Every argument of ``call`` (a keyword's value included) a literal or a
    name the literal-rows loop header binds."""
    arguments = call.child_by_field_name("arguments")
    if arguments is None or arguments.type != "argument_list":
        return False
    for argument in arguments.named_children:
        if argument.type == "comment":
            continue
        value = argument.child_by_field_name("value") if argument.type == "keyword_argument" else argument
        if value is None:
            return False
        if not (_data(value) or value.type == "identifier" and _text(value) in loop_names):
            return False
    return True


def _self_call(value: Node | None, names: frozenset[str], loop_names: frozenset[str]) -> bool:
    """``self.<one of names>(...)`` handed literals and loop names only."""
    if value is None or value.type != "call":
        return False
    function = value.child_by_field_name("function")
    if function is None or function.type != "attribute":
        return False
    head = function.child_by_field_name("object")
    return (
        head is not None and head.type == "identifier" and _text(head) == "self"
        and _text(function.child_by_field_name("attribute")) in names
        and _operands_inert(value, loop_names)
    )


def _inert_statement_outside(statement: Node, loop_names: frozenset[str]) -> bool:
    """A statement outside the kept ``with`` that runs nothing the flag can
    reach: one of the runner's pure assertions or ``self.subTest`` handed
    literals and names the literal-rows loop header binds (a comment, ``pass``
    and a bare string run nothing either)."""
    if statement.type in ("comment", "pass_statement"):
        return True
    if statement.type != "expression_statement":
        return False
    children = [c for c in statement.named_children if c.type != "comment"]
    if len(children) != 1:
        return False
    only = children[0]
    return only.type == "string" or _self_call(only, _PURE_ASSERTS | {"subTest"}, loop_names)


def _bound_names(target: Node | None) -> bool:
    return target is not None and all(
        n.type in _TARGETS or not n.is_named for n in mock_stubs._walk(target)
    )


def _literal_rows(right: Node | None, cls: Node, bindings: dict[str, str], checkout: _Checkout) -> bool:
    """A loop's iterable that is literal rows: a literal list, tuple or set,
    ``itertools.product`` of those, or a constant of the test class
    (:func:`_class_constant`)."""
    if right is None:
        return False
    if right.type in ("list", "tuple", "set"):
        return _data(right)
    if right.type == "call":
        arguments = right.child_by_field_name("arguments")
        listed = [] if arguments is None else [a for a in arguments.named_children if a.type != "comment"]
        return (
            _dotted(right.child_by_field_name("function"), bindings) in _PRODUCT
            and bool(listed)
            and all(a.type in ("list", "tuple", "set") and _data(a) for a in listed)
        )
    if right.type == "attribute":
        head = right.child_by_field_name("object")
        if head is None or head.type != "identifier" or _text(head) != "self":
            return False
        return _class_constant(cls, _text(right.child_by_field_name("attribute")), checkout)
    return False


def class_data(cls: Node) -> dict[str, Node]:
    """``name -> value`` for each class-body assignment of a literal to a
    plain name, bound exactly once there and not a test's name."""
    body = cls.child_by_field_name("body")
    found: dict[str, list[Node]] = {}
    for statement in [] if body is None else body.named_children:
        if statement.type == "expression_statement":
            for node in statement.named_children:
                if node.type in ("assignment", "augmented_assignment"):
                    left = node.child_by_field_name("left")
                    if left is not None and left.type == "identifier":
                        found.setdefault(_text(left), []).append(node)
        named = _function_name(statement)
        if named is not None:
            found.setdefault(named[0], []).append(statement)
        elif statement.type in ("class_definition", "decorated_definition"):
            found.setdefault(_text(statement.child_by_field_name("name")), []).append(statement)
    return {
        name: nodes[0].child_by_field_name("right")
        for name, nodes in found.items()
        if len(nodes) == 1
        and nodes[0].type == "assignment"
        and not name.startswith("test")
        and _data(nodes[0].child_by_field_name("right"))
    }


#: What reads a class's attributes without spelling one: its dictionary,
#: ``vars``, an instance's class, ``inspect``'s static lookups.
_REACHED = re.compile(r"\bvars\s*\(|__dict__|__class__|\bgetattr_static\b|\bgetmembers(?:_static)?\b")


def _bare_string(string: Node) -> bool:
    """A string that is a statement of its own (a docstring): evaluated and dropped."""
    parent = string.parent
    return parent is not None and parent.type == "expression_statement" and len(parent.named_children) == 1


#: A module spelling any of these may reach an attribute through a string.
_DYNAMIC_ACCESS = re.compile(
    r"\b(?:getattr|setattr|delattr|hasattr|__getattribute__|__getattr__|getattr_static|vars|attrgetter|globals|locals)\b|__dict__"
)
#: Methods of a logger: a message handed to one is only written out.
_LOG_METHODS = frozenset({"debug", "info", "warning", "warn", "error", "exception", "critical", "log"})


def _climb(node: Node) -> tuple[Node, Node | None]:
    """``node`` and its parent, through parentheses."""
    parent = node.parent
    while parent is not None and parent.type == "parenthesized_expression":
        node, parent = parent, parent.parent
    return node, parent


def _asserting_call(call: Node | None) -> bool:
    """``self.assert…(...)``, ``assert…(...)``, ``print(...)`` or a logger's
    method: a call that only compares or writes out what it is handed."""
    if call is None or call.type != "call":
        return False
    function = call.child_by_field_name("function")
    if function is None:
        return False
    if function.type == "identifier":
        return _text(function) == "print" or _text(function).startswith("assert")
    if function.type == "attribute":
        attribute = _text(function.child_by_field_name("attribute"))
        head = function.child_by_field_name("object")
        if head is None:
            return False
        if attribute.startswith("assert") and _text(head) == "self":
            return True
        return attribute in _LOG_METHODS and head.type in ("identifier", "attribute") and re.search(
            r"(?i)log", _text(head)
        ) is not None
    return False


def _compared_or_written(value: Node) -> bool:
    """Whether ``value`` is an operand of a comparison, the subject of an
    ``assert``, or an argument of a call that only compares or writes it out
    (:func:`_asserting_call`)."""
    _node, parent = _climb(value)
    if parent is None:
        return False
    if parent.type in ("comparison_operator", "assert_statement"):
        return True
    if parent.type == "argument_list":
        return _asserting_call(parent.parent)
    return False


def _string_sink(unit: Node, texts: list[str], depth: int = 0) -> bool:
    """Whether a formatted string's value only reaches a comparison, an
    assertion, ``print`` or a logger, or is returned from a module-level
    function every caller of which in the checkout does the same."""
    if _compared_or_written(unit):
        return True
    _node, parent = _climb(unit)
    if depth > 3 or parent is None or parent.type != "return_statement":
        return False
    function = parent.parent
    while function is not None and function.type not in ("function_definition", "lambda", "class_definition"):
        function = function.parent
    if function is None or function.type != "function_definition":
        return False
    outer = function.parent
    if outer is not None and outer.type == "decorated_definition":
        return False
    if outer is None or outer.type != "module":
        return False
    name = _text(function.child_by_field_name("name"))
    word = re.compile(rf"(?<![\w]){re.escape(name)}(?![\w])")
    definitions = 0
    for text in texts:
        if not word.search(text):
            continue
        root = syntax._parse(text, "python")
        if root.has_error:
            return False
        for n in mock_stubs._walk(root):
            if n.type == "string" and word.search(_text(n)) and not _bare_string(n):
                return False
            if n.type != "identifier" or _text(n) != name:
                continue
            holder = n.parent
            if holder is not None and holder.type == "function_definition" and holder.child_by_field_name("name").id == n.id:
                definitions += 1
                continue
            if (
                holder is not None and holder.type == "call"
                and holder.child_by_field_name("function").id == n.id
                and _string_sink(holder, texts, depth + 1)
            ):
                continue
            return False
    return definitions == 1


def _inert_rows_string(
    string: Node, root: Node, texts: list[str], path: str | None = None, checkout: "_Checkout | None" = None
) -> bool:
    """Whether a string spelling the rows constant's name cannot reach it. In
    a module that spells no dynamic attribute access (:data:`_DYNAMIC_ACCESS`),
    a plain string that is an operand of a comparison or an assertion, or
    one bound (alone or as a branch of a conditional) to a name whose every
    binding in its scope is string literals (a module's name spelled in no
    other ``.py`` file) and whose every other use is the placeholder of an
    f-string that is provably finite
    (:func:`formatted_values`), in a module running no command
    (:func:`runs_commands`), whose value only reaches a comparison, an
    assertion, ``print``, a logger, or a return to callers that do the same
    (:func:`_string_sink`). A string handed to any other call, a subscript
    or a dictionary key refuses, unless the module's whole group can turn no
    string into a lookup (:func:`_group_inert`): then where it goes does not
    matter."""
    if _literal_strings(string) is None:
        return False
    if path is not None and checkout is not None and _group_inert(path, checkout)[0]:
        return True
    if _DYNAMIC_ACCESS.search(_text(root)):
        return False
    if _compared_or_written(string):
        return True
    node, parent = _climb(string)
    while parent is not None and parent.type == "conditional_expression":
        branches = [c for c in parent.named_children if c.type != "comment"]
        if len(branches) != 3 or node.id == branches[1].id:
            return False
        node, parent = _climb(parent)
    if parent is None or parent.type != "assignment":
        return False
    left, right = parent.child_by_field_name("left"), parent.child_by_field_name("right")
    if left is None or left.type != "identifier" or right is None or right.id != node.id:
        return False
    name = _text(left)
    scope = parent
    while scope.parent is not None and scope.type != "function_definition":
        scope = scope.parent
    bound = bindings(scope).get(name, [])
    if not bound or any(
        b.type != "assignment"
        or b.child_by_field_name("left") is None
        or b.child_by_field_name("left").type != "identifier"
        or _literal_strings(b.child_by_field_name("right")) is None
        for b in bound
    ):
        return False
    if runs_commands(root):
        return False
    if scope.type != "function_definition":
        # A module's name may be imported, and handed on, anywhere, and
        # written through a name computed elsewhere.
        word = re.compile(rf"(?<![\w]){re.escape(name)}(?![\w])")
        if sum(1 for text in texts if word.search(text)) != 1:
            return False
        if path is not None and checkout is not None and _module_written(name, str(Path(path).resolve()), checkout):
            return False
    used = False
    for n in mock_stubs._walk(scope):
        if n.type != "identifier" or _text(n) != name:
            continue
        holder = n.parent
        if holder is not None and holder.type == "assignment" and holder.child_by_field_name("left").id == n.id:
            continue
        if holder is None or holder.type != "interpolation" or holder.child_by_field_name("expression").id != n.id:
            return False
        formatted = holder.parent
        unit = formatted.parent if formatted.parent is not None and formatted.parent.type == "concatenated_string" else formatted
        foreign = None
        if path is not None and checkout is not None:
            foreign = lambda free: _attribute_loads_only(free, path, checkout)  # noqa: E731
        if formatted_values(unit, texts, foreign) is None or not _string_sink(unit, texts):
            return False
        used = True
    return used


#: Names that look an attribute, a module or an object up by a computed name,
#: in any position (a call, an import, an attribute): a module group spelling
#: one may turn a string into such a lookup (:func:`_group_inert`).
_GROUP_LOOKUPS = frozenset(
    {
        "getattr", "setattr", "delattr", "hasattr", "__getattribute__", "__getattr__", "getattr_static",
        "vars", "attrgetter", "methodcaller", "globals", "locals", "__dict__", "import_string", "operator",
        "importlib", "import_module", "__import__", "pickle", "shelve", "modules",
        # A replacement field reads an attribute (`"{0.PAGES}".format(c)`);
        # a forward reference is evaluated.
        "Formatter", "get_type_hints", "ForwardRef",
        # The classes deriving from one, a function's module namespace, a
        # frame's, and a store by a computed name.
        "__subclasses__", "__globals__", "f_globals", "__setattr__",
    }
)
#: Methods that read the attributes a format string names, counted when
#: called (``args.format == "github"`` reads nothing).
_FORMAT_CALLS = frozenset({"format", "format_map", "vformat"})
#: Builtins that compile or run a string: counted as a bare name only
#: (``re.compile`` is no ``compile``).
_GROUP_BUILTINS = frozenset({"eval", "exec", "compile"})
#: Standard modules that look nothing up by name, which a group module may
#: import (and their submodules, but ``unittest.mock``, whose ``patch`` takes
#: a dotted name: :func:`_mock_targets`). ``__future__`` is a compiler
#: directive.
_GROUP_STDLIB = frozenset(
    {
        "os", "sys", "re", "json", "pathlib", "dataclasses", "typing", "enum", "collections", "itertools",
        "functools", "argparse", "textwrap", "datetime", "logging", "unittest", "string", "__future__",
        "fnmatch", "contextlib", "io", "tempfile",
    }
)
#: Mock libraries a group module may import when every target it patches is
#: a literal outside the group (:func:`_mock_targets`).
_MOCK_MODULES = ("unittest.mock", "mock")
_YAML_LOAD = re.compile(r"\byaml\s*\.\s*(?:\w*load\w*)\b")


def _stdlib_allowed(dotted: str) -> bool:
    parts = dotted.split(".")
    # `logging.config` builds handlers from dotted names.
    return parts[0] in _GROUP_STDLIB and not _is_mock(dotted) and not dotted.startswith("logging.config")


def _is_mock(dotted: str) -> bool:
    return any(dotted == m or dotted.startswith(m + ".") for m in _MOCK_MODULES)


def _main_guarded(call: Node) -> bool:
    """``call`` is a statement of its own directly under a module-level
    ``if __name__ == "__main__":``: it runs only when the module is the
    program, and then only that module's tests."""
    statement = call.parent
    block = None if statement is None or statement.type != "expression_statement" else statement.parent
    guard = None if block is None or block.type != "block" else block.parent
    if guard is None or guard.type != "if_statement" or guard.child_by_field_name("consequence") is None:
        return False
    if guard.child_by_field_name("consequence").id != block.id or guard.parent is None or guard.parent.type != "module":
        return False
    condition = guard.child_by_field_name("condition")
    if condition is None or condition.type != "comparison_operator":
        return False
    sides = [c for c in condition.named_children if c.type != "comment"]
    operators = [c for c in condition.children if not c.is_named]
    if len(sides) != 2 or [o.type for o in operators] != ["=="]:
        return False
    texts = {_text(sides[0]), _text(sides[1])}
    return "__name__" in texts and bool(texts & {'"__main__"', "'__main__'"})


def _group_lookup(root: Node) -> str | None:
    """The first name of a group module that may look something up by
    name or run something (:data:`_GROUP_LOOKUPS`, :data:`_GROUP_BUILTINS`,
    a runner of :data:`_RUNNERS` but ``unittest`` itself, ``unittest.main``),
    or None."""
    for n in mock_stubs._walk(root):
        if n.type != "identifier":
            continue
        word = _text(n)
        parent = n.parent
        attribute = None if parent is None or parent.type != "attribute" else parent.child_by_field_name("attribute")
        member = attribute is not None and attribute.id == n.id
        if word in _GROUP_LOOKUPS:
            return word
        if word in _GROUP_BUILTINS and not member:
            return word
        if word == "namespace" and parent is not None and parent.type == "keyword_argument" and (
            parent.child_by_field_name("name").id == n.id
        ):
            # `parser.parse_args(argv, namespace=obj)` sets attributes of
            # `obj` named by its `dest` strings.
            return "namespace="
        if word in _FORMAT_CALLS and member and parent.parent is not None and parent.parent.type == "call":
            return word
        if word == "main" and member and _text(parent.child_by_field_name("object")) == "unittest":
            call = parent.parent
            if not (
                call is not None and call.type == "call" and call.child_by_field_name("function").id == parent.id
                and _main_guarded(call)
            ):
                return "unittest.main"
            continue
        if word == "main" and parent is not None and parent.type in ("dotted_name", "aliased_import"):
            statement = parent.parent
            while statement is not None and statement.type not in ("import_from_statement", "module"):
                statement = statement.parent
            if statement is not None and statement.type == "import_from_statement" and _text(
                statement.child_by_field_name("module_name")
            ) == "unittest":
                return "unittest.main"
        if word == "unittest":
            continue
        if word in _RUNNERS and not (member and word in _BUILTIN_RUNNERS):
            return word
        if word.startswith(("exec", "spawn", "posix_spawn")) and not member:
            return word
    if _YAML_LOAD.search(_text(root)):
        return "yaml.load"
    return None


def _group_imports(path: str, root: Node, checkout: "_Checkout") -> tuple[set[str], str | None, bool]:
    """The checkout's files a group module imports, the first module it
    imports that is neither one of them nor allowed (:func:`_stdlib_allowed`),
    and whether it imports a mock library (:data:`_MOCK_MODULES`, judged by
    :func:`_mock_targets`; an alias in that import refuses)."""
    found: set[str] = set()
    mocked = False
    for node in mock_stubs._walk(root):
        if node.type == "import_statement":
            names = []
            for name in node.named_children:
                dotted = name.child_by_field_name("name") if name.type == "aliased_import" else name
                names.append(_text(dotted))
                if name.type == "aliased_import" and _is_mock(_text(dotted)):
                    return found, f"{_text(dotted)} (aliased)", mocked
        elif node.type == "import_from_statement":
            module = node.child_by_field_name("module_name")
            if module is None:
                return found, "?", mocked
            if module.type == "relative_import":
                prefix = next((c for c in module.children if c.type == "import_prefix"), None)
                base = Path(path).parent
                for _ in range(len(_text(prefix).strip()) - 1):
                    base = base.parent
                dotted = next((c for c in module.named_children if c.type == "dotted_name"), None)
                target = base / _text(dotted).replace(".", "/") if dotted is not None else base
                targets = [target] + [
                    target / _text(n.child_by_field_name("name") if n.type == "aliased_import" else n)
                    for n in node.children_by_field_name("name")
                ]
                hits = {
                    str(f.resolve())
                    for t in targets
                    for f in (t.with_suffix(".py"), t / "__init__.py")
                    if f.exists()
                }
                if not hits:
                    return found, _text(module), mocked
                found |= hits
                continue
            base = _text(module)
            members = [
                f"{base}.{_text(n.child_by_field_name('name') if n.type == 'aliased_import' else n)}"
                for n in node.children_by_field_name("name")
            ]
            hits = set().union(*(checkout.modules_named(d) for d in [base, *members]))
            if hits:
                # A module of the checkout (or a namespace package holding
                # one): what it binds that is no module is its attribute.
                found |= hits
                continue
            names = [base, *members]
            if any(_is_mock(d) for d in names) and any(
                n.type == "aliased_import" for n in node.children_by_field_name("name")
            ):
                return found, f"{base} (aliased)", mocked
        else:
            continue
        for dotted in names:
            hits = checkout.modules_named(dotted)
            if hits:
                found |= hits
            elif _is_mock(dotted):
                mocked = True
            elif not _stdlib_allowed(dotted):
                return found, dotted, mocked
    return found, None, mocked


def _import_targets(name: str, path: str, root: Node, checkout: "_Checkout") -> list[set[str]] | None:
    """For each import of the module binding ``name``, the checkout files
    the bound object may come from (empty for a module outside the
    checkout); None when ``name`` is also bound otherwise (an assignment, a
    parameter, a definition, a loop or ``with`` target, ``global``)."""
    found: list[set[str]] = []
    for node in mock_stubs._walk(root):
        if node.type == "import_statement":
            for item in node.named_children:
                dotted = _text(item.child_by_field_name("name") if item.type == "aliased_import" else item)
                bound = _text(item.child_by_field_name("alias")) if item.type == "aliased_import" else dotted.split(".")[0]
                if bound == name:
                    target = dotted if item.type == "aliased_import" else bound
                    found.append(checkout.modules_exactly(target))
        elif node.type == "import_from_statement":
            module = node.child_by_field_name("module_name")
            for item in node.children_by_field_name("name"):
                original = _text(item.child_by_field_name("name") if item.type == "aliased_import" else item)
                bound = _text(item.child_by_field_name("alias")) if item.type == "aliased_import" else original
                if bound != name:
                    continue
                if module is None:
                    return None
                if module.type == "relative_import":
                    prefix = next((c for c in module.children if c.type == "import_prefix"), None)
                    base = Path(path).parent
                    for _ in range(len(_text(prefix).strip()) - 1):
                        base = base.parent
                    dotted = next((c for c in module.named_children if c.type == "dotted_name"), None)
                    target = base / _text(dotted).replace(".", "/") if dotted is not None else base
                    found.append({
                        str(f.resolve())
                        for t in (target, target / original)
                        for f in (t.with_suffix(".py"), t / "__init__.py")
                        if f.exists()
                    })
                else:
                    found.append(
                        checkout.modules_exactly(_text(module)) | checkout.modules_exactly(f"{_text(module)}.{original}")
                    )
    if _rebound(root, name):
        return None
    return found


#: Nodes whose ``left`` (or ``name``) field binds a name.
_BINDERS = ("assignment", "augmented_assignment", "for_statement", "for_in_clause", "named_expression")
#: Containers a target may be nested in.
_TARGET_SHELLS = (
    "pattern_list", "tuple_pattern", "list_pattern", "tuple", "list", "parenthesized_expression",
    "expression_list", "list_splat_pattern", "list_splat",
)


def _is_target(node: Node) -> bool:
    """Whether ``node`` (an identifier or an attribute) is written: the
    target of an assignment, an augmented assignment, a loop, a walrus, a
    ``with``/``except`` alias or a ``del``."""
    current = node
    while current.parent is not None and current.parent.type in _TARGET_SHELLS:
        current = current.parent
    parent = current.parent
    if parent is None:
        return False
    if parent.type in _BINDERS:
        left = parent.child_by_field_name("left") or parent.child_by_field_name("name")
        return left is not None and left.id == current.id
    return parent.type in ("delete_statement", "as_pattern_target")


def _rebound(root: Node, name: str) -> bool:
    """Whether the module binds ``name`` other than by an import."""
    for n in mock_stubs._walk(root):
        if n.type != "identifier" or _text(n) != name:
            continue
        parent = n.parent
        if parent is None:
            continue
        if _is_target(n):
            return True
        if parent.type in ("function_definition", "class_definition") and parent.child_by_field_name("name").id == n.id:
            return True
        if parent.type in (
            "parameters", "lambda_parameters", "default_parameter", "typed_parameter", "typed_default_parameter",
            "list_splat_pattern", "dictionary_splat_pattern", "global_statement", "nonlocal_statement",
        ):
            return True
    return False


def _mock_targets(path: str, root: Node, checkout: "_Checkout") -> str | None:
    """Why a group module importing a mock library may patch the group, or
    None: every ``patch(...)``/``patch.dict(...)`` target is a string literal
    whose dotted prefixes name no module of the checkout (so neither a group
    module nor an attribute of one, nor the module whose constant a judged
    string may itself be the patch target of),
    every ``patch.object(X, "name")`` has an ``X`` bound only by an import
    of a module outside the checkout and a literal name, and ``patch`` is
    spelled only so (any other spelling computes a target)."""
    names = checkout._module_names()
    for n in mock_stubs._walk(root):
        if n.type != "identifier" or _text(n) != "patch":
            continue
        parent = n.parent
        if parent is not None and parent.type in ("dotted_name", "aliased_import"):
            continue  # the import
        expression = parent if parent is not None and parent.type == "attribute" and parent.child_by_field_name(
            "attribute"
        ).id == n.id else n
        holder = expression.parent
        kind = None
        call = None
        if holder is not None and holder.type == "call" and holder.child_by_field_name("function").id == expression.id:
            kind, call = "patch", holder
        elif holder is not None and holder.type == "attribute" and holder.child_by_field_name("object").id == expression.id:
            attribute = _text(holder.child_by_field_name("attribute"))
            if attribute == "stopall":
                continue
            outer = holder.parent
            if attribute in ("object", "dict") and outer is not None and outer.type == "call" and (
                outer.child_by_field_name("function").id == holder.id
            ):
                kind, call = attribute, outer
        if call is None:
            return f"patch spelled as a value at line {n.start_point[0] + 1}"
        arguments = [a for a in call.child_by_field_name("arguments").named_children if a.type != "comment"]
        positional = [a for a in arguments if a.type not in ("keyword_argument", "list_splat", "dictionary_splat")]
        if kind in ("patch", "dict"):
            target = _literal_strings(positional[0]) if positional and arguments[0].id == positional[0].id else None
            if target is None or len(target) != 1:
                return f"a computed patch target at line {call.start_point[0] + 1}"
            dotted = next(iter(target))
            parts = dotted.split(".")
            for i in range(1, len(parts) + 1):
                if names.get(".".join(parts[:i])):
                    # A module of the checkout: of the group, or the one
                    # defining what the string names (the string may be
                    # the very patch target).
                    return f"patch({dotted!r}) names a module of the checkout"
            continue
        if len(positional) < 2 or arguments[0].id != positional[0].id or arguments[1].id != positional[1].id:
            return f"a computed patch.object at line {call.start_point[0] + 1}"
        attribute = _literal_strings(positional[1])
        if attribute is None or len(attribute) != 1:
            return f"a computed patch.object name at line {call.start_point[0] + 1}"
        receiver = positional[0]
        while receiver.type == "attribute":
            receiver = receiver.child_by_field_name("object")
        if receiver.type != "identifier":
            return f"a computed patch.object target at line {call.start_point[0] + 1}"
        sources = _import_targets(_text(receiver), path, root, checkout)
        if not sources or any(s for s in sources):
            return f"patch.object({_text(receiver)}, ...) at line {call.start_point[0] + 1} may patch the group"
    return None


def _group_inert(path: str, checkout: "_Checkout") -> tuple[bool, str]:
    """Whether a string in module ``path`` cannot become an attribute lookup,
    wherever its value goes: in the module group (``path``, every module of
    the checkout importing a member, recursively, or naming one in a string,
    and every module of the checkout a member imports) no module spells a
    lookup by name or a runner (:func:`_group_lookup`), and every module a
    member imports is a member, an allowed standard module
    (:func:`_stdlib_allowed`), or a mock library patching nothing of the
    checkout (:func:`_mock_targets`). With why not, for a refusal."""
    sources = checkout.sources()
    if sources is None:
        return False, "a file cannot be read"
    texts = dict(sources)
    start = str(Path(path).resolve())
    group = {start}
    pending = [start]
    mocking: list[tuple[str, Node]] = []
    while pending:
        member = pending.pop()
        text = texts.get(member)
        if text is None:
            try:
                text = Path(member).read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                return False, f"{member}: unreadable"
        root = syntax._parse(text, "python")
        if root.has_error:
            return False, f"{member}: unparsed"
        looked = _group_lookup(root)
        if looked is not None:
            return False, f"{member}: spells {looked}"
        imported, outside, mocked = _group_imports(member, root, checkout)
        if outside is not None:
            return False, f"{member}: imports {outside}"
        if mocked:
            mocking.append((member, root))
        for other in sorted(imported - group):
            group.add(other)
            pending.append(other)
        for importer in checkout.importers(member):
            if importer not in group:
                group.add(importer)
                pending.append(importer)
    for member, root in mocking:
        why = _mock_targets(member, root, checkout)
        if why is not None:
            return False, f"{member}: {why}"
    return True, ""


#: Spellings that may write a module attribute by a name given as a value.
_MODULE_WRITES = re.compile(
    r"setattr|delattr|__dict__|__globals__|f_globals|\bvars\b|\bglobals\b|__setattr__|__delattr__|\bpatch\b"
)
#: Spellings that reach a module object without importing it by name.
_MODULE_REACH = re.compile(
    r"\bmodules\b|import_module|__import__|\breload\b|__globals__|f_globals|\bglobals\b|getmodule|_getframe"
    r"|currentframe|get_objects|__subclasses__"
)
#: Identifiers that write by a name passed as a value (:func:`_written_names`).
_WRITE_CALLS = frozenset({"setattr", "delattr", "__setattr__", "__delattr__"})
_WRITE_MAPPINGS = frozenset({"__dict__", "__globals__", "f_globals"})


def _plain_string(node: Node | None) -> str | None:
    """The value of ``node`` when it is one plain string literal: no prefix
    but ``r``/``u``, no placeholder, no escape, no implicit concatenation."""
    if node is None or node.type != "string":
        return None
    start = next((c for c in node.children if c.type == "string_start"), None)
    if start is None or any(ch in _text(start).lower() for ch in "fb") or '"""' in _text(start) or "\'\'\'" in _text(start):
        return None
    content = ""
    for child in node.children:
        if child.type in ("string_start", "string_end"):
            continue
        if child.type != "string_content" or any(c.type != "string_content" for c in child.children):
            return None
        content += _text(child)
    return None if "\\" in content else content


def _written_names(root: Node) -> set[str] | None:
    """The names a module writes or patches through a value: ``setattr``,
    ``delattr``, ``__setattr__``, ``__delattr__`` (a ``monkeypatch``'s
    too), a subscript of ``vars(...)``, ``globals()``, ``__dict__``,
    ``__globals__`` or ``f_globals``, and ``patch``/``patch.object``/
    ``patch.dict`` targets. None when one is computed (not a single plain
    string literal, :func:`_plain_string`) or such a name is spelled any
    other way."""
    found: set[str] = set()
    for n in mock_stubs._walk(root):
        if n.type != "identifier":
            continue
        word = _text(n)
        parent = n.parent
        if parent is not None and parent.type in ("dotted_name", "aliased_import"):
            continue  # an import
        member = parent is not None and parent.type == "attribute" and parent.child_by_field_name("attribute").id == n.id
        expression = parent if member else n
        holder = expression.parent
        if word in _WRITE_CALLS:
            if holder is None or holder.type != "call" or holder.child_by_field_name("function").id != expression.id:
                return None
            arguments = [a for a in holder.child_by_field_name("arguments").named_children if a.type != "comment"]
            if any(a.type in ("keyword_argument", "list_splat", "dictionary_splat") for a in arguments):
                return None
            receiver = _text(parent.child_by_field_name("object")) if member else ""
            if member and word in ("setattr", "delattr") and arguments and _plain_string(arguments[0]) is not None and (
                len(arguments) == (1 if word == "delattr" else 2)
            ):
                found.add(_plain_string(arguments[0]).rsplit(".", 1)[-1])
                continue
            explicit = not member or receiver in ("object", "type") or word in ("setattr", "delattr")
            index = 1 if explicit else 0
            value = _plain_string(arguments[index]) if len(arguments) > index else None
            if value is None:
                return None
            found.add(value)
        elif word in ("vars", "globals") and not member:
            if holder is None or holder.type != "call" or holder.child_by_field_name("function").id != n.id:
                return None
            if _import_namespace(holder):
                continue
            subscript = holder.parent
            if subscript is None or subscript.type != "subscript" or subscript.child_by_field_name("value").id != holder.id:
                return None
            key = _plain_string(subscript.child_by_field_name("subscript"))
            if key is None:
                return None
            found.add(key)
        elif word in _WRITE_MAPPINGS:
            if not member or holder is None or holder.type != "subscript" or holder.child_by_field_name("value").id != parent.id:
                return None
            key = _plain_string(holder.child_by_field_name("subscript"))
            if key is None:
                return None
            found.add(key)
        elif word == "patch":
            if holder is not None and holder.type == "call" and holder.child_by_field_name("function").id == expression.id:
                kind, call = "patch", holder
            elif holder is not None and holder.type == "attribute" and holder.child_by_field_name("object").id == expression.id:
                attribute = _text(holder.child_by_field_name("attribute"))
                if attribute == "stopall":
                    continue
                call = holder.parent
                if attribute not in ("object", "dict") or call is None or call.type != "call" or (
                    call.child_by_field_name("function").id != holder.id
                ):
                    return None
                kind = attribute
            else:
                return None
            arguments = [a for a in call.child_by_field_name("arguments").named_children if a.type != "comment"]
            index = 1 if kind == "object" else 0
            value = _plain_string(arguments[index]) if len(arguments) > index else None
            if value is None or kind == "dict" and ("__dict__" in value or "modules" in value):
                return None
            found.add(value.rsplit(".", 1)[-1])
    return found


def _import_namespace(call: Node) -> bool:
    """``call`` (``globals()``/``vars()``) is a positional argument of an
    ``__import__(...)`` call, which only reads it."""
    arguments = call.parent
    outer = None if arguments is None or arguments.type != "argument_list" else arguments.parent
    return outer is not None and outer.type == "call" and _text(outer.child_by_field_name("function")) == "__import__"


#: Identifiers that may reach a module object other than by importing it.
_REACH_NAMES = frozenset(
    {"modules", "import_module", "__import__", "reload", "__globals__", "f_globals", "globals", "getmodule",
     "_getframe", "currentframe", "get_objects", "__subclasses__"}
)


def _reaches(root: Node, reach: set[str], checkout: "_Checkout") -> bool:
    """Whether a module may reach a module of ``reach`` other than by
    importing it: an identifier of :data:`_REACH_NAMES` (prose does not
    count), unless it is ``import_module``/``__import__``/``reload`` of one
    plain literal, or a ``modules[...]`` subscript of one, naming no module
    of ``reach``, or ``globals()`` handed to ``__import__``."""
    for n in mock_stubs._walk(root):
        if n.type != "identifier" or _text(n) not in _REACH_NAMES:
            continue
        parent = n.parent
        if parent is not None and parent.type in ("dotted_name", "aliased_import"):
            continue
        member = parent is not None and parent.type == "attribute" and parent.child_by_field_name("attribute").id == n.id
        expression = parent if member else n
        holder = expression.parent
        literal = None
        if _text(n) in ("import_module", "__import__", "reload") and holder is not None and holder.type == "call":
            arguments = [a for a in holder.child_by_field_name("arguments").named_children if a.type != "comment"]
            literal = _plain_string(arguments[0]) if arguments else None
        elif _text(n) == "modules" and holder is not None and holder.type == "subscript" and (
            holder.child_by_field_name("value").id == expression.id
        ):
            literal = _plain_string(holder.child_by_field_name("subscript"))
        elif _text(n) == "globals" and holder is not None and holder.type == "call" and _import_namespace(holder):
            continue
        if literal is None:
            return True
        if checkout.modules_named(literal) & reach:
            return True
    return False


def _module_written(name: str, defining: str, checkout: "_Checkout") -> bool:
    """Whether some module may write ``name`` on the module ``defining`` by a
    name it computes: the module itself, every module importing it (or a
    module that does, recursively, which hands it on as an attribute), and
    every module that may reach a module object otherwise (``sys.modules``,
    ``importlib``, a function's ``__globals__``, a frame), when it spells a
    write by a value (:data:`_MODULE_WRITES`) whose name is computed or is
    ``name`` (:func:`_written_names`)."""
    sources = checkout.sources()
    if sources is None:
        return True
    texts = dict(sources)
    reach = {defining}
    pending = [defining]
    while pending:
        for importer in checkout.importers(pending.pop()):
            if importer not in reach:
                reach.add(importer)
                pending.append(importer)
    for other, text in sources:
        if not _MODULE_WRITES.search(text):
            continue
        if other not in reach and not _MODULE_REACH.search(text):
            continue
        root = syntax._parse(texts[other], "python")
        if root.has_error:
            return True
        if other not in reach and not _reaches(root, reach, checkout):
            continue
        written = _written_names(root)
        if written is None or name in written:
            return True
    return False


def _attribute_loads_only(name: str, path: str, checkout: "_Checkout") -> bool:
    """Whether every spelling of module-level ``name`` outside its module
    ``path`` reads it: ``M.name`` with ``M`` bound only by an import of that
    module, never written (an assignment, augmented assignment or ``del``
    target), and no other spelling (a string, a comment, a bare name, a
    ``setattr``/``patch`` naming it) in any such file; and no module that
    may reach the module object writes it through a name it computes
    (:func:`_module_written`)."""
    sources = checkout.sources()
    if sources is None:
        return False
    defining = str(Path(path).resolve())
    if _module_written(name, defining, checkout):
        return False
    word = re.compile(rf"(?<![\w]){re.escape(name)}(?![\w])")
    for other, text in sources:
        if other == defining:
            continue
        spelled = len(word.findall(text))
        if not spelled:
            continue
        root = syntax._parse(text, "python")
        if root.has_error:
            return False
        loads = 0
        resolved: dict[str, bool] = {}
        for n in mock_stubs._walk(root):
            if n.type != "identifier" or _text(n) != name:
                continue
            parent = n.parent
            if parent is None or parent.type != "attribute" or parent.child_by_field_name("attribute").id != n.id:
                return False
            module = parent.child_by_field_name("object")
            if module.type != "identifier" or _is_target(parent):
                return False
            alias = _text(module)
            if alias not in resolved:
                targets = _import_targets(alias, other, root, checkout)
                resolved[alias] = bool(targets) and all(t == {defining} for t in targets)
            if not resolved[alias]:
                return False
            loads += 1
        if loads != spelled:
            return False
    return True


def _class_constant(cls: Node, name: str, checkout: _Checkout) -> bool:
    """Whether ``self.<name>`` in a test of ``cls`` is a literal list or
    tuple the class body binds once, which nothing in the checkout can
    change. A CLOSED form: the name may be spelled in the checkout's code
    only as ``self.<name>`` or ``<Class>.<name>`` that is the iterable of a
    loop or comprehension, and as its one class-level assignment in the class
    body. Any other spelling refuses: a string (``"PAGES"``, a patch target,
    a ``getattr`` name), another attribute access (``cls.PAGES`` in
    ``setUpClass``, ``self.PAGES.append``), a keyword, an import, as does any
    non-Python, non-Markdown text file spelling it and any file spelling it
    that reads a class's attributes without spelling them (:data:`_REACHED`).
    Comments and docstrings run nothing and are not counted."""
    value = class_data(cls).get(name)
    if value is None or value.type not in ("list", "tuple"):
        return False
    sources = checkout.sources()
    if sources is None:
        return False
    texts = [text for _path, text in sources]
    owner = _text(cls.child_by_field_name("name"))
    word = re.compile(rf"(?<![\w]){re.escape(name)}(?![\w])")
    assigned = 0
    for path, text in sources:
        if not word.search(text):
            continue
        if _REACHED.search(text):
            return False
        root = syntax._parse(text, "python")
        if root.has_error:
            return False
        for node in mock_stubs._walk(root):
            if node.type == "string":
                if (
                    word.search(_text(node)) and not _bare_string(node)
                    and not _inert_rows_string(node, root, texts, path, checkout)
                ):
                    return False
                continue
            if node.type != "identifier" or _text(node) != name:
                continue
            parent = node.parent
            if parent is not None and parent.type == "attribute" and parent.child_by_field_name("attribute").id == node.id:
                head = parent.child_by_field_name("object")
                loop = parent.parent
                right = None if loop is None else loop.child_by_field_name("right")
                if (
                    head is not None and head.type == "identifier" and _text(head) in ("self", owner)
                    and loop is not None and loop.type in ("for_statement", "for_in_clause")
                    and right is not None and right.id == parent.id
                ):
                    continue
                return False
            statement = None if parent is None else parent.parent
            block = None if statement is None else statement.parent
            definition = None if block is None else block.parent
            if (
                parent is not None and parent.type == "assignment"
                and parent.child_by_field_name("left").id == node.id
                and statement.type == "expression_statement"
                and definition is not None and definition.type == "class_definition"
                and _text(definition.child_by_field_name("name")) == owner
            ):
                assigned += 1
                continue
            return False
    if assigned != 1:
        return False
    from flag_cleanup.python_overrides import _other_text_files, _read_text

    for file in _other_text_files(checkout.repo_dir):
        try:
            text = _read_text(file)
        except FileNotFoundError:
            continue
        except OSError:
            return False
        if text is not None and word.search(text):
            return False
    return True


#: A target field of these binds what it spells (an attribute or subscript target binds nothing).
_TARGET_FIELDS = {
    "assignment": "left", "augmented_assignment": "left", "for_statement": "left",
    "for_in_clause": "left", "named_expression": "name",
}
#: Every name these spell is counted as bound by them: an ``as`` target, a
#: match pattern (a capture, a class or a value alike), ``global``,
#: ``nonlocal``, an import, a parameter list (its defaults and annotations
#: too) and a type parameter. Counting more than binds only refuses more.
_BINDING_WHOLE = frozenset(
    {
        "as_pattern_target", "case_pattern", "global_statement", "nonlocal_statement",
        "import_statement", "import_from_statement", "future_import_statement",
        "parameters", "lambda_parameters", "type_parameter", "type_alias_statement",
    }
)


def _target_names(target: Node | None) -> list[Node]:
    """The identifiers a target binds: not those inside an attribute or a
    subscript (``self.x = …``, ``rows[i] = …`` bind nothing)."""
    if target is None:
        return []
    if target.type == "identifier":
        return [target]
    if target.type in ("attribute", "subscript"):
        return []
    return [n for c in target.named_children for n in _target_names(c)]


def bindings(scope: Node) -> dict[str, list[Node]]:
    """``name -> [the node binding it]`` for every binding anywhere in
    ``scope`` (nested functions, lambdas and comprehensions included):
    assignment, augmented assignment, walrus, ``for`` and comprehension
    targets, every ``as`` (``with``, ``except``, a match pattern), every name
    of a match pattern, imports, ``def``/``class`` names, parameters,
    ``global``/``nonlocal``, ``del`` and type parameters. ``scope``'s own
    name is bound outside it and not counted."""
    found: dict[str, list[Node]] = {}
    for node in mock_stubs._walk(scope):
        kind = node.type
        if kind in _TARGET_FIELDS:
            names = _target_names(node.child_by_field_name(_TARGET_FIELDS[kind]))
        elif kind in ("function_definition", "class_definition"):
            name = node.child_by_field_name("name")
            names = [] if name is None or node.id == scope.id else [name]
        elif kind == "delete_statement":
            names = [n for c in node.named_children for n in _target_names(c)]
        elif kind in _BINDING_WHOLE:
            names = [n for n in mock_stubs._walk(node) if n.type == "identifier"]
        elif kind == "except_clause":
            # An older grammar's `except E as e`: the name after `as`.
            names, after = [], False
            for child in node.children:
                after = after or child.type == "as"
                if after and child.type == "identifier":
                    names.append(child)
        else:
            continue
        for name in names:
            found.setdefault(_text(name), []).append(node)
    return found


def _literal_strings(node: Node | None) -> frozenset[str] | None:
    """The values ``node`` can take when it is built from string literals
    alone: a plain string, a parenthesised one, an implicit concatenation of
    plain strings, or a conditional expression choosing between such.
    ``None`` for anything else."""
    if node is None:
        return None
    if node.type == "parenthesized_expression":
        inner = [c for c in node.named_children if c.type != "comment"]
        return _literal_strings(inner[0]) if len(inner) == 1 else None
    if node.type == "string":
        start = next((c for c in node.children if c.type == "string_start"), None)
        if start is None or b"f" in start.text.lower() or any(c.type == "interpolation" for c in node.children):
            return None
        return frozenset({"".join(_text(c) for c in node.children if c.type not in ("string_start", "string_end"))})
    if node.type == "concatenated_string":
        parts = [_literal_strings(c) for c in node.named_children if c.type != "comment"]
        if any(p is None or len(p) != 1 for p in parts):
            return None
        return frozenset({"".join(next(iter(p)) for p in parts)})
    if node.type == "conditional_expression":
        branches = [c for c in node.named_children if c.type != "comment"]
        if len(branches) != 3:
            return None
        chosen = [_literal_strings(branches[0]), _literal_strings(branches[2])]
        return None if any(c is None for c in chosen) else chosen[0] | chosen[1]
    return None


#: The most strings a formatted string is expanded into before it is refused.
_MAX_FORMATTED = 64


def formatted_values(
    unit: Node, texts: list[str] | None = None, foreign: Callable[[str], bool] | None = None
) -> list[str] | None:
    """Every string ``unit`` (a string, or an implicit concatenation of
    strings) can evaluate to, or ``None`` when that is not a finite set
    PROVABLE from its own scope: each placeholder must be one bare name (no
    conversion, format spec or ``=``) whose every binding in the enclosing
    function, or the module outside any function (:func:`bindings`, nested
    scopes included), is a plain assignment of string literals
    (:func:`_literal_strings`). A name bound otherwise (a parameter, a loop
    target, ``global``, an import) refuses. A name free in its function
    counts when, given ``texts`` (every ``.py`` text of the checkout), every
    binding of it in the module is such an assignment and no other file
    spells it (another module could rebind it), or ``foreign(name)`` says
    every other file's spelling only reads it (:func:`_attribute_loads_only`)."""
    scope = unit
    while scope.parent is not None and scope.type != "function_definition":
        scope = scope.parent
    bound = bindings(scope)
    parts = unit.named_children if unit.type == "concatenated_string" else [unit]
    pieces: list[list[str]] = []
    for part in parts:
        if part.type == "comment":
            continue
        if part.type != "string":
            return None
        for child in part.children:
            if child.type in ("string_start", "string_end"):
                continue
            if child.type != "interpolation":
                pieces.append([_text(child)])
                continue
            expression = child.child_by_field_name("expression")
            if expression is None or expression.type != "identifier" or any(
                c.type not in ("{", "}") and c.id != expression.id for c in child.children
            ):
                return None
            nodes = bound.get(_text(expression))
            if not nodes and scope.type == "function_definition" and texts is not None:
                module = scope
                while module.parent is not None:
                    module = module.parent
                word = re.compile(rf"(?<![\w]){re.escape(_text(expression))}(?![\w])")
                if (
                    foreign(_text(expression))
                    if foreign is not None
                    else sum(1 for text in texts if word.search(text)) == 1
                ):
                    nodes = bindings(module).get(_text(expression))
            if not nodes:
                return None
            values: set[str] = set()
            for node in nodes:
                left = node.child_by_field_name("left") if node.type == "assignment" else None
                found = _literal_strings(node.child_by_field_name("right")) if left is not None and left.type == "identifier" else None
                if found is None:
                    return None
                values |= found
            pieces.append(sorted(values))
    total = 1
    for piece in pieces:
        total *= len(piece)
        if total > _MAX_FORMATTED:
            return None
    return ["".join(combination) for combination in itertools.product(*pieces)]


#: Names that run a command, a test runner or code built from a string, or
#: reach one through a value: a file spelling any of them may hand a
#: formatted string to one.
_RUNNERS = frozenset(
    {
        "subprocess", "system", "popen", "Popen", "getoutput", "getstatusoutput", "check_output", "check_call",
        "pty", "runpy", "run_path", "run_module", "pytest", "unittest", "nose", "nose2", "call_command",
        "run_tests", "get_runner", "DiscoverRunner", "TestLoader", "defaultTestLoader", "TestProgram",
        "loadTestsFromName", "loadTestsFromNames", "loadTestsFromModule", "loadTestsFromTestCase",
        "importlib", "import_module", "__import__", "eval", "compile", "modules", "builtins",
        "__builtins__", "globals", "locals", "vars", "getattr", "manage",
    }
)


#: Builtins among :data:`_RUNNERS` that count only as a bare name: ``re.compile``
#: is no ``compile``.
_BUILTIN_RUNNERS = frozenset({"compile", "eval", "exec", "vars", "getattr", "globals", "locals", "__import__"})


def runs_commands(root: Node) -> bool:
    """Whether a module spells anything that may run a command or a test
    runner (:data:`_RUNNERS`, ``exec*``, ``spawn*``, ``posix_spawn*``), in
    any position (a call, an import, an alias, an attribute), but a builtin
    of :data:`_BUILTIN_RUNNERS` only as a bare name."""
    for n in mock_stubs._walk(root):
        if n.type != "identifier":
            continue
        word = _text(n)
        if not (word in _RUNNERS or word.startswith(("exec", "spawn", "posix_spawn"))):
            continue
        parent = n.parent
        attribute = None if parent is None or parent.type != "attribute" else parent.child_by_field_name("attribute")
        if attribute is not None and attribute.id == n.id and word in _BUILTIN_RUNNERS:
            continue
        return True
    return False


def _loop_names(test: Node, rows_ok) -> frozenset[str]:
    """The names a literal-rows loop header of ``test`` binds (``rows_ok``
    judges a header) when that header is their ONLY binding in the whole
    test (:func:`bindings`): a second header, a match capture, an ``as``, a
    walrus, a nested parameter or any other binding makes the name's value
    unknown wherever it is read."""
    counts = {name: len(nodes) for name, nodes in bindings(test).items()}
    trusted: set[str] = set()
    for node in mock_stubs._walk(test):
        if node.type == "for_statement" and rows_ok(node):
            trusted.update(_text(n) for n in _target_names(node.child_by_field_name("left")))
    return frozenset(n for n in trusted if counts.get(n, 0) == 1)


def kept_with_shape(
    test: Node, pins: list[Node], cls: Node, root: Node, repo_dir: str
) -> str | None:
    """How a test of class ``cls`` (pinned to the removed value) whose only
    pins of the flag are the kept-value ``with_item`` nodes ``pins`` relates
    to the class pin: :data:`BOTH`, :data:`KEPT` or ``None`` (see above).

    Everything outside the kept ``with`` statements ran the class's removed
    value. A statement there is inert only when it is one of the runner's pure
    assertions or ``self.subTest`` handed literals and names a literal-rows
    loop binds (:func:`_inert_statement_outside`); anything else (a call of
    the project, a response assertion, a callable assertion, ``reverse``, a
    name bound inside the ``with``) reached the removed value, so the test is
    :data:`BOTH` and goes. A ``with`` item after the pin is evaluated under
    the kept value and counts as inside."""
    bindings = _module_bindings(root)
    if bindings is None:
        return None
    owners: dict[int, list[Node]] = {}
    for item in pins:
        clause = item.parent
        statement = None if clause is None else clause.parent
        if clause is None or clause.type != "with_clause" or statement is None or statement.type != "with_statement":
            return None
        owners.setdefault(statement.id, []).append(item)
    skip = frozenset(owners)
    checkout = _Checkout(repo_dir)
    rows_memo: dict[int, bool] = {}

    def rows_ok(statement: Node) -> bool:
        if statement.id not in rows_memo:
            right = statement.child_by_field_name("right")
            rows_memo[statement.id] = (
                right is not None
                and not _off_whitelist(right, bindings, skip)
                and not any(c.type in ("else_clause", "async") for c in statement.children)
                and _bound_names(statement.child_by_field_name("left"))
                and _literal_rows(right, cls, bindings, checkout)
            )
        return rows_memo[statement.id]

    loop_names = _loop_names(test, rows_ok)
    off = False
    closed = True
    seen: set[int] = set()

    def walk(block: Node | None, loops: int) -> None:
        nonlocal off, closed
        if block is None:
            closed = False
            return
        for statement in block.named_children:
            if statement.type == "with_statement":
                clause = next((c for c in statement.named_children if c.type == "with_clause"), None)
                items = [] if clause is None else [c for c in clause.named_children if c.type == "with_item"]
                pinned = {p.id for p in owners.get(statement.id, [])}
                for item in items:
                    if item.id in pinned:
                        # The items after it are evaluated under the kept value.
                        break
                    if not _self_call(item.child_by_field_name("value"), frozenset({"subTest"}), loop_names):
                        off = True
                if pinned:
                    # Its body runs on the kept value: nothing to judge here.
                    seen.add(statement.id)
                    closed = closed and loops > 0
                else:
                    walk(statement.child_by_field_name("body"), loops)
                continue
            if statement.type == "for_statement":
                right = statement.child_by_field_name("right")
                off = off or right is None or _off_whitelist(right, bindings, skip)
                closed = closed and rows_ok(statement)
                walk(statement.child_by_field_name("body"), loops + 1)
                continue
            if not _inert_statement_outside(statement, loop_names):
                off = True

    walk(test.child_by_field_name("body"), 0)
    if off:
        return BOTH
    return KEPT if closed and seen == set(owners) else None
