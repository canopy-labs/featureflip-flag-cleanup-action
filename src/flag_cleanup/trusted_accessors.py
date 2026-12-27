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
file makes it unresolved. A relative import is never resolved.

TypeScript and JavaScript entries (``src/lib/features#isOn``) are
:mod:`flag_cleanup.ts_trusted_reads`'s.
"""

from __future__ import annotations

import re

from tree_sitter import Node

#: Node types whose named children are binding targets wherever they appear.
_TARGET_HOLDERS = frozenset(
    {"pattern_list", "tuple_pattern", "list_pattern", "list_splat_pattern", "parenthesized_list_splat"}
)
#: (parent type, field) pairs whose subtree binds the names in it.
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
    node = identifier
    while node.parent is not None:
        parent = node.parent
        field = _field_of(node)
        if (parent.type, field) in _BINDING_FIELDS:
            return True
        if parent.type in _TARGET_HOLDERS or (parent.type in ("tuple", "list", "parenthesized_expression", "expression_list") and node.type != "call"):
            node = parent
            continue
        if parent.type == "attribute" and field == "object":
            return False  # `name.x = …` writes an attribute, not the name
        if parent.type == "subscript" and field == "value":
            return False
        return False
    return False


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


def _resolved_head(root: Node, name: str, call: Node) -> str | None:
    """What ``name`` read at ``call`` is bound to: the path of its one import, or None when
    a binding of the name another way may be what the call reads, the file imports it
    from two places, or it star-imports anything."""
    from flag_cleanup.wrapper_python import _text, _walk

    bound: set[str] = set()
    for node in _walk(root):
        if node.type == "wildcard_import":
            return None
        if node.type in ("import_statement", "import_from_statement"):
            target = _import_binding(node, name)
            if target is not None:
                bound.add(target)
            continue
        if node.type == "identifier" and _text(node) == name and _may_bind(node):
            parent = node.parent
            while parent is not None and parent.type not in ("import_statement", "import_from_statement"):
                parent = parent.parent
            if parent is None and _shadows(node, call):
                return None  # another binding of the name the call may read
    # `import a.x` and `import a.y` both bind `a` to the package `a`: one binding.
    return bound.pop() if len(bound) == 1 else None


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


def python_qualified(call: Node, root: Node, memo: dict[str, str | None]) -> str | None:
    """The qualified name a Python call's callee resolves to through the module's
    imports, or None."""
    function = call.child_by_field_name("function")
    return None if function is None else _qualified(function, call, root)


def _qualified(function: Node, call: Node, root: Node) -> str | None:
    """The qualified name ``function``, read at ``call``, resolves to, or None."""
    parts = _dotted(function)
    if parts is None:
        return None
    head = parts[0]
    bound = _resolved_head(root, head, call)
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
    repo_dir: str | None = None,
) -> bool:
    """Whether ``path`` calls ``accessor`` handed the key (a literal or one of
    ``constants``, at one of ``positions`` or by keyword) at least once, and every such
    call resolves to one of the ``trusted`` qualified names."""
    from flag_cleanup import python_locals
    from flag_cleanup.wrapper_python import _call_items, _hands_key_py, _keyword_values, _read, _text, _walk, parse

    text = _read(path)
    if text is None:
        return False
    root = parse(text)
    if root.has_error:
        return False
    names = python_locals.Lazy(path, text)
    memo: dict[str, str | None] = {}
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
        ) or any(_hands_key_py(value, key, constants, names) for value in _keyword_values(items))
        if not keyed:
            continue
        qualified = python_qualified(node, root, memo)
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
        qualified = _qualified(node, node, root) if node is not None else None
        if qualified not in trusted or rebound_elsewhere(repo_dir, qualified):
            return False
    return True
