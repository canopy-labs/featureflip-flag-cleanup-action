"""Accessors the customer declares trusted (the ``trusted-accessors`` input).

A trusted accessor is named by its qualified name (``myapp.features.has``): the
customer's word that the callable returns the flag's value for the key it is
handed. A call that provably resolves to exactly that name is not judged by the
key proof (:func:`flag_cleanup.orchestrate._refuse_unproven_accessors`); its
body, however it is bound (``has = default_manager.has``), is never read.
Everything else about the fold is unchanged: the key must still be a literal or
a resolved key constant at the accessor's key position, and every later gate
(test doubles, positions, the build gates) still runs.

The resolution is deliberately narrow, and a call it cannot resolve is judged as
any other call is. Python:

- ``has(...)``: the module imports the name (``from myapp.features import has``);
- ``features.has(...)``: the module imports the module
  (``from myapp import features``, ``import myapp.features as features``);
- ``myapp.features.has(...)``: the module imports it (``import myapp.features``,
  or ``import myapp``).

In each case the name the call starts from must be bound by that import alone,
wherever the call can see: an assignment, a parameter, a ``def``, a loop or
``with`` target at module level, in a function or lambda around the call, or in
the class body the call sits in directly (a method does not see class-level
names), an import of the name from elsewhere, or a ``*`` import anywhere in the
file makes it unresolved. A relative import is never resolved by itself; beside an
absolute one it must name the same module, unless the call cannot see it. What
sits under ``if TYPE_CHECKING:`` never runs, when that is ``typing``'s name.

TypeScript and JavaScript entries (``src/lib/features#isOn``) are
:mod:`flag_cleanup.ts_trusted_reads`'s.
"""

from __future__ import annotations

import re
from typing import Any

from tree_sitter import Node

#: Node types that pass a target on: what holds one is a target when the node is.
_TARGET_HOLDERS = frozenset(
    {
        "pattern_list", "tuple_pattern", "list_pattern", "list_splat_pattern", "parenthesized_list_splat",
        # The grammar reads a `with` target as an expression, and wraps a `type` statement's name.
        "as_pattern_target", "tuple", "list", "list_splat", "expression_list", "parenthesized_expression", "type",
    }
)
#: (parent type, field) pairs whose subtree is written. The one list of what writes a name
#: (:func:`_may_bind`) or an attribute (:mod:`flag_cleanup.python_sdk_modules`).
_BINDING_FIELDS = (
    ("assignment", "left"),
    ("augmented_assignment", "left"),
    ("for_statement", "left"),
    ("for_in_clause", "left"),
    ("named_expression", "name"),
    ("function_definition", "name"),
    ("class_definition", "name"),
    ("as_pattern", "alias"),
    ("type_alias_statement", "left"),
)
#: Ancestors under which any identifier is a binding (or may be one).
_BINDING_ANCESTORS = frozenset(
    {
        "parameters", "lambda_parameters", "global_statement", "nonlocal_statement", "delete_statement",
        "case_pattern", "import_statement", "import_from_statement", "future_import_statement",
        "except_clause", "type_parameter",
    }
)


def _field_of(node: Node) -> str | None:
    parent = node.parent
    if parent is None:
        return None
    for index, child in enumerate(parent.children):
        if child.id == node.id:
            return parent.field_name_for_child(index)
    return None


def _is_target(node: Node) -> bool:
    """Whether an expression (a name, ``x.name``) is written or deleted where it stands: a
    target of an assignment (annotated, augmented, unpacked), a loop, a comprehension, a
    ``with`` or a ``del``. The object of ``x.name = …`` is only read."""
    while node.parent is not None:
        parent = node.parent
        if parent.type == "delete_statement" or (parent.type, _field_of(node)) in _BINDING_FIELDS:
            return True
        if parent.type not in _TARGET_HOLDERS:
            return False
        node = parent
    return False


def _may_bind(identifier: Node) -> bool:
    """Whether an identifier occurrence is, or may be, a binding of its name (a superset:
    anything inside a parameter list or an import, say, counts)."""
    child, ancestor = identifier, identifier.parent
    while ancestor is not None:
        # An `except` clause binds only its `as` target; its handler body is a block
        # like any other, judged by the fields below.
        if ancestor.type in _BINDING_ANCESTORS and not (ancestor.type == "except_clause" and child.type == "block"):
            return True
        child, ancestor = ancestor, ancestor.parent
    return _is_target(identifier)


def _import_binding(statement: Node, name: str) -> str | None:
    """The module path ``name`` is bound to by one import statement, or None: for
    ``from a.b import name`` the qualified ``a.b.name``, for ``import a.b as name`` or
    ``from a import b as name`` the module ``a.b``, for ``import a.b`` (``name`` == ``a``)
    the head ``a``. A relative module is never resolved."""
    from flag_cleanup.wrapper_python import _text

    if statement.type == "import_from_statement":
        module = statement.child_by_field_name("module_name")
        if module is None or module.type != "dotted_name":
            return None  # `from . import x`: relative
        base = _text(module)
        for child in statement.children_by_field_name("name"):
            if child.type == "aliased_import":
                alias, real = child.child_by_field_name("alias"), child.child_by_field_name("name")
                if alias is not None and real is not None and _text(alias) == name:
                    return f"{base}.{_text(real)}"
            elif child.type == "dotted_name" and _text(child) == name:
                return f"{base}.{name}"
        return None
    if statement.type == "import_statement":
        for child in statement.children_by_field_name("name"):
            if child.type == "aliased_import":
                alias, real = child.child_by_field_name("alias"), child.child_by_field_name("name")
                if alias is not None and real is not None and _text(alias) == name:
                    return _text(real)
            elif child.type == "dotted_name" and _text(child).split(".")[0] == name:
                return name
    return None


def _relative_binding(statement: Node, name: str) -> tuple[Node, int, list[str]] | None:
    """For a ``from .a import b as name``: where it binds ``name``, how many dots it starts
    with and the path after them (``["a", "b"]``); None for any other statement."""
    from flag_cleanup.wrapper_python import _text

    module = statement.child_by_field_name("module_name")
    if statement.type != "import_from_statement" or module is None or module.type != "relative_import":
        return None
    for child in statement.children_by_field_name("name"):
        aliased = child.type == "aliased_import"
        bound, real = (child.child_by_field_name(f) for f in ("alias", "name")) if aliased else (child, child)
        if bound is not None and real is not None and _text(bound) == name:
            spelled = "".join(_text(module).split())
            after = spelled.lstrip(".")
            return bound, len(spelled) - len(after), [*(after.split(".") if after else ()), _text(real)]
    return None


def _same_module(path: str | None, dots: int, after: list[str], absolute: str) -> bool:
    """Whether a relative import in the file at ``path`` names what the absolute ``absolute``
    does: the directory it starts from, followed by ``after``, ends in that dotted path, and
    what is left is a directory imports may start from (no package, or the project's root)."""
    from pathlib import Path

    if path is None:
        return False
    directory = Path(path).resolve().parent
    for _ in range(dots - 1):
        directory = directory.parent
    spelled, wanted = [*directory.parts, *after], absolute.split(".")
    # The package a relative import starts from is in the absolute path too: no import starts inside it.
    if len(wanted) <= len(after) or len(spelled) <= len(wanted) or spelled[-len(wanted):] != wanted:
        return False
    root = Path(*spelled[: -len(wanted)])
    return not (root / "__init__.py").exists() or (root / "manage.py").exists() or (root / ".git").exists()


def _package_rebinds(directory: Any, name: str) -> bool:
    """Whether the package at ``directory`` may bind ``name`` to something other than its module
    of that name: ``from . import features`` reads the package's attribute first."""
    from flag_cleanup.wrapper_python import _read, _text, _walk, parse

    init = directory / "__init__.py"
    if not init.is_file():
        return False
    text = _read(str(init))
    root = None if text is None else parse(text)
    if root is None or root.has_error:
        return True
    module = [*directory.parts, name]
    for node in _walk(root):
        if node.type == "wildcard_import":
            return True
        if node.type != "identifier" or not _may_bind(node) or _binding_scope(node) is not None and not _global(node):
            continue
        if _text(node) == "__getattr__":
            return True
        if _text(node) != name:
            continue
        statement = node.parent
        while statement is not None and statement.type not in ("import_statement", "import_from_statement"):
            statement = statement.parent
        if statement is None:
            return True
        target, relative = _import_binding(statement, name), _relative_binding(statement, name)
        if target is not None and module[-len(target.split(".")):] != target.split("."):
            return True
        if relative is not None and relative[1:] != (1, [name]):
            return True
    return False


def _global(node: Node) -> bool:
    return node.parent is not None and node.parent.type == "global_statement"


def _same_file(path: str | None, dots: int, after: list[str], absolute: str) -> bool:
    """Whether a relative import in the file at ``path`` and the absolute ``absolute`` load the
    same file of the checkout, for an import root :func:`_same_module` does not accept: the
    file's own directory (``from features import has`` beside ``from .features import has``, a
    file run as a script or as a module of its package), or one above it that is a package.
    No other directory an import may start from may hold a file the absolute one could load,
    and the package a bare ``from . import x`` reads must not bind ``x`` itself."""
    from pathlib import Path

    from flag_cleanup import python_sdk_modules, source_index

    if path is None:
        return False
    file = Path(path).resolve()
    repo_dir = str(file.parent)
    top = Path(source_index.checkout_root(repo_dir)).resolve()
    directory = file.parent
    for _ in range(dots - 1):
        directory = directory.parent
    spelled, wanted = [*directory.parts, *after], absolute.split(".")
    if len(spelled) <= len(wanted) or spelled[-len(wanted):] != wanted:
        return False
    above = {d for d in file.parents if d == top or top in d.parents}
    root = Path(*spelled[: -len(wanted)])
    if root not in above or (len(after) == 1 and _package_rebinds(directory, after[0])):
        return False
    # The last name is a module, or a name in the module before it.
    names = [n for n in (wanted, wanted[:-1]) if n]

    def loaded(start: Path) -> set[Path]:
        places = [start.joinpath(*n) for n in names]
        return {f for p in places for f in (p.with_name(p.name + ".py"), p / "__init__.py") if f.is_file()}

    modules = python_sdk_modules._modules(repo_dir)
    ours = loaded(root)
    others = {Path(f) for n in names for f in modules.find(".".join(n))}
    others = others.union(*(loaded(d) for d in above | python_sdk_modules._project_roots(repo_dir)))
    return bool(ours) and others <= ours


_TYPE_CHECKING = frozenset({"typing.TYPE_CHECKING", "typing_extensions.TYPE_CHECKING"})


def _is_type_checking(condition: Node) -> bool:
    """Whether an ``if``'s condition is ``typing.TYPE_CHECKING``, which is ``False`` when the
    code runs: every binding of the name it reads is an import of it (or of ``typing`` or
    ``typing_extensions``), or a module-level assignment of ``False``."""
    from flag_cleanup.wrapper_python import _text, _walk

    parts = _dotted(condition)
    if parts is None or parts[-1] != "TYPE_CHECKING":
        return False
    root = condition
    while root.parent is not None:
        root = root.parent
    name, bound = parts[0], False
    for node in _walk(root):
        if node.type == "wildcard_import":
            return False
        if node.type == "attribute" and _text(node.child_by_field_name("attribute")) == "TYPE_CHECKING" and _is_target(node):
            return False  # `typing.TYPE_CHECKING = True`
        if node.type != "identifier" or _text(node) != name or not _may_bind(node) or not _shadows(node, condition):
            continue
        statement = node.parent
        while statement is not None and statement.type not in ("import_statement", "import_from_statement"):
            statement = statement.parent
        if statement is None:
            assignment = node.parent
            value = assignment.child_by_field_name("right") if assignment.type == "assignment" else None
            if len(parts) > 1 or value is None or value.type != "false" or _scope(node) is not None:
                return False
        else:
            target = _import_binding(statement, name)
            if target is None:
                if _relative_binding(statement, name) is not None:
                    return False
                continue  # `from typing import Any` binds no `typing`
            if ".".join([target, *parts[1:]]) not in _TYPE_CHECKING:
                return False
        bound = True
    return bound


def _only_for_types(node: Node) -> bool:
    """Whether a binding sits in the body of an ``if TYPE_CHECKING:``, which never runs."""
    child, parent = node, node.parent
    while parent is not None:
        if parent.type == "if_statement" and _field_of(child) == "consequence":
            condition = parent.child_by_field_name("condition")
            if condition is not None and _is_type_checking(condition):
                return True
        child, parent = parent, parent.parent
    return False


_SCOPES = frozenset(
    {"function_definition", "lambda", "class_definition", "list_comprehension", "set_comprehension",
     "dictionary_comprehension", "generator_expression"}
)


def _scope(node: Node) -> Node | None:
    """The nearest enclosing function, lambda, class or comprehension of ``node``, or None
    at module level."""
    current = node.parent
    while current is not None:
        if current.type in _SCOPES:
            return current
        current = current.parent
    return None


def _binding_scope(identifier: Node) -> Node | None:
    """The scope a binding of ``identifier`` binds in: a ``def``'s or ``class``'s own name
    binds in the scope around it."""
    parent = identifier.parent
    if parent is not None and parent.type in ("function_definition", "class_definition") and parent.child_by_field_name("name") == identifier:
        return _scope(parent)
    return _scope(identifier)


def _shadows(identifier: Node, call: Node) -> bool:
    """Whether a binding of the name at ``identifier`` may be what ``call`` reads: one at
    module level always; one in a function, lambda or comprehension only for a call inside
    it; one at class level only for a call directly in that class body (methods do not see
    class-level names). ``global``/``nonlocal`` always count."""
    ancestor = identifier.parent
    while ancestor is not None:
        if ancestor.type in ("global_statement", "nonlocal_statement"):
            return True
        ancestor = ancestor.parent
    scope = _binding_scope(identifier)
    if scope is None:
        return True
    if scope.type == "class_definition":
        return _scope(call) == scope
    current = call.parent
    while current is not None:
        if current == scope:
            return True
        current = current.parent
    return False


def _resolved_head(root: Node, name: str, call: Node, path: str | None = None) -> str | None:
    """What ``name`` read at ``call`` is bound to: the path of its one import, or None when
    a binding of the name another way may be what the call reads, the file imports it
    from two places, or it star-imports anything. A relative import the call may read must
    name, from the file at ``path``, the module the absolute one does."""
    from flag_cleanup.wrapper_python import _text, _walk

    bound: set[str] = set()
    relative: list[tuple[int, list[str]]] = []
    for node in _walk(root):
        if node.type == "wildcard_import":
            return None
        if node.type in ("import_statement", "import_from_statement"):
            target = _import_binding(node, name)
            if target is not None:
                bound.add(target)
            elif (found := _relative_binding(node, name)) is not None:
                where, dots, after = found
                if _shadows(where, call) and not _only_for_types(node):
                    relative.append((dots, after))
            continue
        if node.type == "identifier" and _text(node) == name and _may_bind(node):
            parent = node.parent
            while parent is not None and parent.type not in ("import_statement", "import_from_statement"):
                parent = parent.parent
            if parent is None and _shadows(node, call) and not _only_for_types(node):
                return None  # another binding of the name the call may read
    # `import a.x` and `import a.y` both bind `a` to the package `a`: one binding.
    if len(bound) != 1:
        return None
    absolute = bound.pop()
    same = all(_same_module(path, d, after, absolute) or _same_file(path, d, after, absolute) for d, after in relative)
    return absolute if same else None


def _dotted(node: Node) -> list[str] | None:
    """``a.b.c`` as ``["a", "b", "c"]`` when it is identifiers joined by attribute access."""
    from flag_cleanup.wrapper_python import _text

    parts: list[str] = []
    while node.type == "attribute":
        attribute = node.child_by_field_name("attribute")
        obj = node.child_by_field_name("object")
        if attribute is None or obj is None:
            return None
        parts.append(_text(attribute))
        node = obj
    if node.type != "identifier":
        return None
    parts.append(_text(node))
    return list(reversed(parts))


def python_qualified(call: Node, root: Node, path: str | None = None) -> str | None:
    """The qualified name a Python call's callee resolves to through the module's
    imports, or None."""
    function = call.child_by_field_name("function")
    return None if function is None else _qualified(function, call, root, path)


def _qualified(function: Node, call: Node, root: Node, path: str | None = None) -> str | None:
    """The qualified name ``function``, read at ``call`` in the file at ``path``, resolves to, or None."""
    parts = _dotted(function)
    if parts is None:
        return None
    head = parts[0]
    bound = _resolved_head(root, head, call, path)
    if bound is None:
        return None
    # `import a.b` binds `a` to the package `a`; `from a import b` binds `b` to `a.b`.
    return ".".join([bound, *parts[1:]])


#: A test file: its patches and fakes are the test's business, not production's.
_TEST_PATH = re.compile(r"(?:^|/)(?:tests?|testing)/|(?:^|/)test_[^/]*\.py$|_test\.py$|(?:^|/)conftest\.py$")


def _module_spellings(text: str, module: str) -> set[str]:
    """How a file's imports spell the module ``module`` (``features``, ``f``, ``myapp.features``)."""
    parent, _, last = module.rpartition(".")
    spellings: set[str] = set()
    for alias in re.findall(rf"^\s*from\s+{re.escape(parent)}\s+import\s+[^\n]*?\b{re.escape(last)}\b(?:\s+as\s+(\w+))?", text, re.M):
        spellings.add(alias or last)
    for alias in re.findall(rf"^\s*import\s+{re.escape(module)}\b(?:\s+as\s+(\w+))?", text, re.M):
        spellings.add(alias or module)
    if parent and re.search(rf"^\s*import\s+{re.escape(parent)}\b", text, re.M):
        spellings.add(module)
    return spellings


def _writes_module_namespace(text: str, module: str) -> bool:
    """Whether a file writes the module's namespace in a way no attribute name spells: through
    its ``__dict__`` or ``vars()``, or ``setattr`` on it with a computed name."""
    for spelled in _module_spellings(text, module):
        name = re.escape(spelled)
        if re.search(
            rf"(?<![\w.]){name}\s*\.\s*__dict__\b|\bvars\s*\(\s*{name}\s*\)|\bsetattr\s*\(\s*{name}\s*,\s*(?![\"'])",
            text,
        ):
            return True
    return False


def rebound_elsewhere(repo_dir: str, qualified: str) -> bool:
    """Whether a Python file of the repository, other than the trusted name's own module
    and test files, may rebind the trusted attribute: an assignment to ``<anything>.<attr>``,
    a ``setattr(…, "<attr>", …)``, or a write it cannot name (through a ``__dict__``,
    ``vars()`` or ``globals()``, or a ``setattr`` with a computed name). The customer vouched
    for the module's own binding, not for one made elsewhere at run time. A text superset."""
    from pathlib import Path

    from flag_cleanup import source_index

    memo = source_index.run_memo("trusted_accessors.rebound_elsewhere")
    key = (source_index.checkout_root(repo_dir), qualified)
    if memo is not None and key in memo:
        return memo[key]
    module, attribute = qualified.rsplit(".", 1)
    homes = (module.replace(".", "/") + ".py", module.replace(".", "/") + "/__init__.py")
    pattern = re.compile(
        rf"\.\s*{re.escape(attribute)}\s*(?:[+\-*/|&]?=)(?!=)|\bsetattr\s*\([^,]+,\s*[\"']{re.escape(attribute)}[\"']"
    )
    found = False
    for source in source_index.files(repo_dir, (".py",), with_ignored=True):
        relative = str(source.path).replace("\\", "/")
        if _TEST_PATH.search(relative) or relative.endswith(homes):
            continue
        try:
            text = Path(source.path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if pattern.search(text) or _writes_module_namespace(text, module):
            found = True
            break
    if memo is not None:
        memo[key] = found
    return found


def python_calls_trusted(
    path: str, accessor: str, key: str, constants: frozenset[str], positions: frozenset[int], trusted: frozenset[str],
    repo_dir: str | None = None, declared=None,
) -> bool:
    """Whether ``path`` calls ``accessor`` handed the key (a literal or one of
    ``constants``, at one of ``positions`` or by keyword) at least once, and every such
    call resolves to one of the ``trusted`` qualified names."""
    from flag_cleanup import python_locals
    from flag_cleanup.wrapper_python import _call_items, _hands_key_py, _key_keywords, _read, _text, _walk, parse

    text = _read(path)
    if text is None:
        return False
    root = parse(text)
    if root.has_error:
        return False
    names = python_locals.Lazy(path, text)
    seen = False
    for node in _walk(root):
        if node.type != "call":
            continue
        function = node.child_by_field_name("function")
        if function is None or function.type not in ("identifier", "attribute"):
            continue
        name = _text(function) if function.type == "identifier" else _text(function.child_by_field_name("attribute"))
        if name != accessor:
            continue
        # The key proof's own question (`KeyProfile.key_calls`): a call it counts is one this counts.
        items = _call_items(node)
        positional = [c for c in items if c.type != "keyword_argument"]
        keyed = any(
            p < len(positional) and _hands_key_py(positional[p], key, constants, names) for p in positions
        ) or bool(_key_keywords(items, positions, key, constants, names, path, declared))
        if not keyed:
            continue
        qualified = python_qualified(node, root, path)
        if qualified not in trusted or (repo_dir is not None and rebound_elsewhere(repo_dir, qualified)):
            return False
        seen = True
    return seen


def python_hand_off_trusted(path: str, spans, trusted: frozenset[str], repo_dir: str) -> bool:
    """Whether every reference to the accessor in a hand-off of the key
    (:class:`flag_cleanup.python_key_reach.HandOff`) resolves to a ``trusted`` name."""
    from flag_cleanup.wrapper_python import _read, parse

    text = _read(path)
    if text is None or not spans:
        return False
    root = parse(text)
    for start, end in spans:
        node = root.descendant_for_point_range(start, end)
        qualified = _qualified(node, node, root, path) if node is not None else None
        if qualified not in trusted or rebound_elsewhere(repo_dir, qualified):
            return False
    return True
