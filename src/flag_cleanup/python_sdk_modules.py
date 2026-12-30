"""Python names a file provably takes from a known package: a flag SDK's read function, and
a template library's registration decorator.

``waffle.switch_is_active(name)`` after ``import waffle`` runs django-waffle's own function
and nothing of the repository's, whatever the repository itself calls ``switch_is_active``.
A name is never enough: it counts only when

* the name the expression starts from is bound by one absolute import wherever the
  expression can see (:func:`flag_cleanup.trusted_accessors._qualified`), so a parameter, an
  assignment, a second or a relative import, or a ``*`` import leaves it unresolved;
* the qualified name it resolves to is one listed here
  (:data:`flag_cleanup.sdk_signatures.PYTHON_MODULE_READS`, :data:`_DECORATORS`);
* the checkout holds no top-level module of the package's name, which would be what the
  import loads (:func:`_repository_module`);
* no production file writes the function, or the name it is read through, onto an object
  (:func:`_written`) or names the package, the module or the function in a string handed to
  code that may replace it (:func:`_replaced_by_name`), and the file itself does not reach
  its own namespace by name (``globals()``, ``exec``).

Anything else is judged as it was: an unresolved call or an unknown decorator refuses.
"""

from __future__ import annotations

import re
from pathlib import Path

from tree_sitter import Node

from flag_cleanup import sdk_signatures, source_index, trusted_accessors

#: Functions through which a file may bind one of its own names unseen.
_NAMESPACE = frozenset({"globals", "locals", "vars", "exec", "eval", "__dict__"})

#: Registration decorators that store the function and return that same function: how many
#: positional string literals a call form takes, and its keywords (literals only).
#: django-jinja: https://github.com/niwinz/django-jinja/blob/master/django_jinja/library.py
_DECORATORS: dict[str, tuple[int, frozenset[str]]] = {
    "django_jinja.library.global_function": (1, frozenset({"name"})),
    "django_jinja.library.filter": (1, frozenset({"name"})),
    "django_jinja.library.test": (1, frozenset({"name"})),
}
#: The same, as methods of an instance of Django's template library, built in the file.
#: https://docs.djangoproject.com/en/stable/howto/custom-template-tags/
_LIBRARY = frozenset({"django.template.Library", "django.template.library.Library"})
_LIBRARY_DECORATORS: dict[str, tuple[int, frozenset[str]]] = {
    "simple_tag": (0, frozenset({"name", "takes_context"})),
    "filter": (1, frozenset({"name", "is_safe", "needs_autoescape", "expects_localtime"})),
}
_LITERALS = frozenset({"true", "false", "none"})


def _text(node: Node | None) -> str:
    return "" if node is None else node.text.decode("utf-8", "replace")


def _root(node: Node) -> Node:
    while node.parent is not None:
        node = node.parent
    return node


def _walk(node: Node):
    from flag_cleanup.wrapper_python import _walk as walk

    return walk(node)


def _head(expression: Node) -> str:
    return _text(expression).split(".", 1)[0].strip()


def _project_roots(repo_dir: str) -> frozenset[Path]:
    """The checkout's root and every directory holding a ``manage.py``: imports start there
    even when an ``__init__.py`` makes the directory look like a package."""
    memo = source_index.run_memo("python_sdk_modules.roots")
    top = Path(source_index.checkout_root(repo_dir)).resolve()
    if memo is not None and top in memo:
        return memo[top]
    roots = frozenset(
        {top, *(Path(f.path).resolve().parent for f in source_index.files(repo_dir, (".py",)) if Path(f.path).name == "manage.py")}
    )
    if memo is not None:
        memo[top] = roots
    return roots


def _modules(repo_dir: str):
    """The checkout's modules by dotted name (:class:`python_accessor_patches.Modules`)."""
    from flag_cleanup.python_accessor_patches import Modules

    memo = source_index.run_memo("python_sdk_modules.modules")
    key = source_index.checkout_root(repo_dir)
    modules = memo.get(key) if memo is not None else None
    if modules is None:
        modules = Modules(repo_dir)
        if memo is not None:
            memo[key] = modules
    return modules


def _repository_module(repo_dir: str, package: str, path: str) -> bool:
    """Whether the checkout holds a module ``package`` that ``import package`` in the file at
    ``path`` may load: under a directory that is no package itself, a project's root
    (:func:`_project_roots`), or the file's own directory or one above it."""
    if _modules(repo_dir).find(package):
        return True
    top, file = Path(source_index.checkout_root(repo_dir)).resolve(), Path(path).resolve()
    above = {d for d in file.parents if d == top or top in d.parents}
    return any(
        (d / f"{package}.py").is_file() or (d / package / "__init__.py").is_file()
        for d in above | _project_roots(repo_dir)
    )


def _written(repo_dir: str, name: str, module: str) -> bool:
    """Whether a Python file of the repository outside test code may write the attribute
    ``name`` onto something other than its own ``self``/``cls``: ``waffle.switch_is_active =
    …``, ``setattr(…, "switch_is_active", …)``, or a write to ``module``'s namespace that
    names nothing (``vars(waffle)[…]``, a computed ``setattr``)."""
    from flag_cleanup.wrapper_python import parse

    memo = source_index.run_memo("python_sdk_modules.written")
    key = (source_index.checkout_root(repo_dir), name, module)
    if memo is not None and key in memo:
        return memo[key]
    spelled = re.compile(rf"\.\s*{re.escape(name)}\b")
    named = re.compile(rf"\b(?:setattr|delattr|__setattr__|__delattr__)\s*\([^)]*?[\"']{re.escape(name)}[\"']")
    last = module.rpartition(".")[2]
    found = False
    for source in source_index.files(repo_dir, (".py",)):
        if trusted_accessors._TEST_PATH.search(str(source.path).replace("\\", "/")):
            continue
        try:
            text = Path(source.path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if named.search(text) or (last in text and trusted_accessors._writes_module_namespace(text, module)):
            found = True
        elif spelled.search(text):
            found = any(
                node.type == "attribute"
                and _text(node.child_by_field_name("attribute")) == name
                and _text(node.child_by_field_name("object")) not in ("self", "cls")
                and trusted_accessors._is_target(node)
                for node in _walk(parse(text))
            )
        if found:
            break
    if memo is not None:
        memo[key] = found
    return found


#: Calls that only look at, list or register what a string names. A call of anything else
#: handed the package's name may put something in its place (``sys.modules.setdefault``,
#: ``mock.patch``, ``wrapt.wrap_function_wrapper``, a helper of the repository's).
_HARMLESS_CALLS = frozenset(
    {
        # logging and text
        "getLogger", "get_logger", "debug", "info", "warning", "error", "exception", "critical", "print",
        "startswith", "endswith", "join", "split",
        # reads
        "get", "getattr", "hasattr",
        # Django's application registry, content types and routes
        "is_installed", "get_app_config", "get_model", "get_models", "get_by_natural_key",
        "path", "re_path", "url", "include", "reverse",
        # an installed distribution
        "find_spec", "version", "distribution",
    }
)
#: Calls filling a list, whose names a file that reaches loaded modules may go through.
_LIST_CALLS = frozenset({"append", "extend", "insert", "remove", "index", "count"})
#: Keywords and assigned names holding Django's own lists of dotted names.
_SETTINGS = re.compile(r"(?:^|_)(?:APPS|MIDDLEWARE(?:_CLASSES)?)$")
_APP_LABEL = re.compile(r"(?:^|__)app_label(?:__in)?$")
#: Calls whose string beside an object registers or reads a name rather than replacing one.
_NAMING_CALLS = frozenset(
    {"getattr", "hasattr", "simple_tag", "filter", "tag", "inclusion_tag", "global_function", "test", "path", "re_path", "url"}
)


def _last(expression: Node | None) -> str:
    return _text(expression).rsplit(".", 1)[-1].strip()


def _literal(node: Node) -> str | None:
    from flag_cleanup import python_patches

    if node.type == "concatenated_string":
        parts = [python_patches._string(c) for c in node.named_children if c.type != "comment"]
        return None if None in parts else "".join(parts)
    return python_patches._string(node)


#: What a file reaches loaded modules with: there, a name held outside a call may still be
#: handed to one (``for name in ["waffle"]: sys.modules[name] = …``).
_REACHES_MODULES = re.compile(r"\b(?:modules|importlib|import_module|__import__|mock|patch|wrapt)\b")


_TEXT_METHODS = frozenset({"format", "join", "lower", "upper", "strip", "replace", "title"})
#: Statements through which such a helper could do more than make text.
_BEYOND_TEXT = frozenset(
    {
        "import_statement", "import_from_statement", "global_statement", "nonlocal_statement", "delete_statement",
        "with_statement", "decorator", "yield", "await",
    }
)
_NO_MODULE = frozenset({"dictionary", "list", "integer", "float", "true", "false", "none"})


def _harmless_string(node: Node, reaches: bool) -> bool:
    """Whether a string naming the package, its module or its function stands where it cannot
    have the function replaced: in a call or a settings list that only looks it up, as the
    key a plain mapping is read with, in a comparison, or in no call and no subscript of a
    file that does not reach loaded modules (``reaches``)."""
    if _settings_value(node):
        return True
    child, parent = node, node.parent
    while parent is not None:
        if parent.type == "keyword_argument":
            name = _text(parent.child_by_field_name("name"))
            if _SETTINGS.search(name) or _APP_LABEL.search(name):
                return True
        elif parent.type == "pair" and parent.child_by_field_name("key") == child:
            # A tuple is no module's name, and a dictionary, list or number is no module.
            value = parent.child_by_field_name("value")
            if child.type == "tuple" or value is not None and value.type in _NO_MODULE:
                return True
        elif parent.type == "call":
            function = parent.child_by_field_name("function")
            holder = function.child_by_field_name("object")
            if _last(function) in _HARMLESS_CALLS:
                return not _last(holder).endswith("modules")
            if _last(function) in _LIST_CALLS:
                return not reaches or _SETTINGS.search(_last(holder)) is not None
            # What such a helper answers holds the name: judged where it goes.
            if not _local_text_helper(function):
                # `PERMISSIONS.update({…})`: a constant is no module table where none is reached.
                return not reaches and _last(function) == "update" and _constant(holder)
        elif parent.type == "subscript":
            if parent.child_by_field_name("value") == child:
                return True
            mapping = parent.child_by_field_name("value")
            if _last(mapping).endswith("modules"):
                return False
            # `LOGGING["loggers"]["django"] = {…}`: a settings constant is no module table.
            return not trusted_accessors._is_target(parent) or (not reaches and _constant(mapping))
        elif parent.type == "comparison_operator" or (parent.type == "expression_statement" and child == node):
            return True  # `"waffle" in sys.modules`, a docstring
        elif parent.type in ("module", "block"):
            break
        child, parent = parent, parent.parent
    return not reaches


def _constant(mapping: Node | None) -> bool:
    """Whether a mapping is held by an upper-case name (``LOGGING["loggers"]``)."""
    return re.split(r"[.\[]", _text(mapping), maxsplit=1)[0].isupper()


def _local_text_helper(function: Node | None) -> bool:
    """Whether a call is of a function its own file defines once, undecorated, whose body
    runs nothing but text methods and writes only its own names: what it is handed goes
    nowhere but into its answer (``_permissions("waffle", "flag", EDIT)``)."""
    if function is None or function.type != "identifier":
        return False
    name = _text(function)
    root = _root(function)
    bound = [
        n for n in _walk(root)
        if n.type == "identifier" and _text(n) == name and trusted_accessors._may_bind(n)
        and trusted_accessors._shadows(n, function)
    ]
    if len(bound) != 1 or any(n.type == "wildcard_import" for n in root.named_children):
        return False
    definition = bound[0].parent
    if (
        definition is None
        or definition.type != "function_definition"
        or definition.child_by_field_name("name") != bound[0]
        or definition.parent != root
    ):
        return False
    for node in _walk(definition):
        if node.type in _BEYOND_TEXT:
            return False
        if node.type == "call":
            callee = node.child_by_field_name("function")
            if callee is None or callee.type != "attribute" or _last(callee) not in _TEXT_METHODS:
                return False
        if node.type in ("attribute", "subscript") and trusted_accessors._is_target(node):
            return False
        if node.type in ("binary_operator", "augmented_assignment") and any(c.type in ("|", "|=") for c in node.children):
            return False
    return True


def _settings_value(value: Node) -> bool:
    """Whether a value is (part of) what a settings list is assigned
    (``INSTALLED_APPS = env.list("APPS", default=[…])``)."""
    node = value.parent
    while node is not None and node.type not in ("module", "block"):
        if node.type in ("assignment", "augmented_assignment"):
            return _SETTINGS.search(_last(node.child_by_field_name("left"))) is not None
        node = node.parent
    return False


def _replaces_by_name(call: Node, attribute: str, spellings: frozenset[str]) -> bool:
    """Whether a call names the function beside the object that holds it
    (``patch.object(waffle, "switch_is_active", …)``, ``patch.multiple(waffle,
    switch_is_active=…)``), or the package as a module table's keyword
    (``sys.modules.update(waffle=…)``)."""
    arguments, function = call.child_by_field_name("arguments"), call.child_by_field_name("function")
    if arguments is None or arguments.type != "argument_list" or function is None:
        return False
    items = [c for c in arguments.named_children if c.type != "comment"]
    held = False  # an object precedes the name
    for item in items:
        keyword = _text(item.child_by_field_name("name")) if item.type == "keyword_argument" else None
        value = item.child_by_field_name("value") if keyword is not None else item
        if keyword is not None and keyword in spellings and "modules" in _text(call):
            return True
        if keyword == attribute and _last(function) == "multiple":
            return True
        if value is not None and _literal(value) == attribute:
            if held and _last(function) not in _NAMING_CALLS:
                return True
        elif value is not None and value.type not in ("string", "concatenated_string", "integer", "float", *_LITERALS):
            held = True
    return False


def _replaced_by_name(repo_dir: str, qualified: str) -> bool:
    """Whether a Python file of the repository outside test code may replace the function
    ``qualified``, its module or its package through a string: ``sys.modules["waffle"] = …``,
    ``mock.patch("waffle.switch_is_active", …).start()``, ``wrapt.wrap_function_wrapper("waffle",
    "switch_is_active", …)``."""
    from flag_cleanup.wrapper_python import parse

    memo = source_index.run_memo("python_sdk_modules.replaced")
    key = (source_index.checkout_root(repo_dir), qualified)
    if memo is not None and key in memo:
        return memo[key]
    parts = qualified.split(".")
    attribute = parts[-1]
    dotted = frozenset(".".join(parts[: i + 1]) for i in range(len(parts)))
    found = False
    for source in source_index.files(repo_dir, (".py",)):
        if trusted_accessors._TEST_PATH.search(str(source.path).replace("\\", "/")):
            continue
        try:
            text = Path(source.path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        # Every shape judged below spells one of these; most files spell none.
        if parts[0] not in text and attribute not in text:
            continue
        reaches = _REACHES_MODULES.search(text) is not None
        for node in _walk(parse(text)):
            if node.type in ("string", "concatenated_string"):
                inner = node.parent is not None and node.parent.type == "concatenated_string"
                found = not inner and _literal(node) in dotted and not _harmless_string(node, reaches)
            elif node.type == "call":
                found = _replaces_by_name(node, attribute, dotted)
            if found:
                break
        if found:
            break
    if memo is not None:
        memo[key] = found
    return found


def _reaches_own_namespace(root: Node) -> bool:
    return any(node.type == "identifier" and _text(node) in _NAMESPACE for node in _walk(root))


def _package_name(expression: Node, at: Node, path: str, repo_dir: str, known) -> str | None:
    """The qualified name ``expression``, read at ``at`` in the file at ``path``, provably is,
    when it is one of ``known``."""
    root = _root(at)
    qualified = trusted_accessors._qualified(expression, at, root, path)
    if qualified is None or qualified not in known:
        return None
    module, _, attribute = qualified.rpartition(".")
    head = _head(expression)
    if (
        _repository_module(repo_dir, qualified.split(".", 1)[0], path)
        or _reaches_own_namespace(root)
        or _written(repo_dir, attribute, module)
        or (head != attribute and _written(repo_dir, head, module))
        or _replaced_by_name(repo_dir, qualified)
    ):
        return None
    return qualified


# --- reads -------------------------------------------------------------------------


def read_of(call: Node, path: str, repo_dir: str) -> str | None:
    """The qualified name of the known SDK read ``call``, in the file at ``path``, runs
    (:data:`flag_cleanup.sdk_signatures.PYTHON_MODULE_READS`), or None."""
    function = call.child_by_field_name("function")
    if function is None or function.type not in ("identifier", "attribute"):
        return None
    return _package_name(function, call, path, repo_dir, sdk_signatures.PYTHON_MODULE_READS)


def runs_without(call: Node, name: str, path: str, repo_dir: str) -> bool:
    """Whether ``call`` is a known SDK read whose answer a replacement of ``name`` (another
    known SDK read's function, wherever the replacement is set) cannot change: the call
    looks up neither, the SDK's functions do not call each other, and the repository gives
    the SDK no code of its own to run (a custom waffle model, a PostHog client)."""
    reads = sdk_signatures.PYTHON_MODULE_READS
    function = call.child_by_field_name("function")
    spelled = trusted_accessors._dotted(function) if function is not None else None
    if spelled is None or name in spelled or name not in {q.rpartition(".")[2] for q in reads}:
        return False
    qualified = read_of(call, path, repo_dir)
    if qualified is None or qualified.rpartition(".")[2] == name:
        return False
    extended_by = reads[qualified].extended_by
    return extended_by is None or not _mentions(repo_dir, extended_by)


def _mentions(repo_dir: str, pattern: str) -> bool:
    memo = source_index.run_memo("python_sdk_modules.mentions")
    key = (source_index.checkout_root(repo_dir), pattern)
    if memo is not None and key in memo:
        return memo[key]
    compiled = re.compile(pattern)
    found = False
    for source in source_index.files(repo_dir, (".py",)):
        try:
            found = compiled.search(Path(source.path).read_text(encoding="utf-8", errors="replace")) is not None
        except OSError:
            continue
        if found:
            break
    if memo is not None:
        memo[key] = found
    return found


def plain_argument(node: Node, subscripts: bool) -> bool:
    """Whether evaluating an argument runs no call: a literal, a name, an attribute, a
    literal collection of those, or (``subscripts``) an entry under a literal
    (``context["request"]``)."""
    if node.type in ("identifier", "integer", "float", "comment", *_LITERALS):
        return True
    if node.type == "string":
        return not any(c.type == "interpolation" for c in node.named_children)
    if node.type == "attribute":
        return plain_argument(node.child_by_field_name("object"), subscripts)
    if node.type in ("dictionary", "list", "tuple", "pair", "parenthesized_expression", "unary_operator"):
        return all(plain_argument(c, subscripts) for c in node.named_children)
    if node.type == "subscript" and subscripts:
        index = node.child_by_field_name("subscript")
        return (
            index is not None
            and index.type in ("string", "integer")
            and plain_argument(index, subscripts)
            and plain_argument(node.child_by_field_name("value"), subscripts)
        )
    return False


# --- decorators --------------------------------------------------------------------


def _library_instance(name: str, at: Node, path: str, repo_dir: str) -> bool:
    """Whether ``name`` is the file's one ``register = template.Library()``: bound by that
    module-level statement and by nothing else anywhere in the file."""
    root = _root(at)
    built: Node | None = None
    for node in _walk(root):
        if node.type == "wildcard_import":
            return False
        if node.type != "identifier" or _text(node) != name or not trusted_accessors._may_bind(node):
            continue
        assignment = node.parent
        if (
            built is not None
            or assignment is None
            or assignment.type != "assignment"
            or assignment.child_by_field_name("left") != node
            or assignment.parent is None
            or assignment.parent.type != "expression_statement"
            or assignment.parent.parent != root
        ):
            return False
        built = assignment.child_by_field_name("right")
    if built is None or built.type != "call":
        return False
    function, arguments = built.child_by_field_name("function"), built.child_by_field_name("arguments")
    if function is None or arguments is None or any(c.type != "comment" for c in arguments.named_children):
        return False
    return _package_name(function, built, path, repo_dir, _LIBRARY) is not None and not _written(repo_dir, name, "django.template")


def _registers_only(call: Node, takes: tuple[int, frozenset[str]]) -> bool:
    """Whether a decorator's own call hands it only what names or marks the registration: a
    function among its arguments would be registered, and called, in the decorated one's place."""
    positional, keywords = takes
    arguments = call.child_by_field_name("arguments")
    if arguments is None or arguments.type != "argument_list":
        return False
    for item in arguments.named_children:
        if item.type == "comment":
            continue
        value = item
        if item.type == "keyword_argument":
            if _text(item.child_by_field_name("name")) not in keywords:
                return False
            value = item.child_by_field_name("value")
        else:
            positional -= 1
            if positional < 0 or item.type != "string":
                return False
        if value is None or not (value.type in _LITERALS or (value.type == "string" and plain_argument(value, False))):
            return False
    return True


def registers_unchanged(decorator: Node, path: str, repo_dir: str) -> bool:
    """Whether a decorator only registers the function with a template library and hands the
    same function back, so a Python caller's key reaches the body as it was."""
    expression = next((c for c in decorator.named_children if c.type != "comment"), None)
    call = expression if expression is not None and expression.type == "call" else None
    if call is not None:
        expression = call.child_by_field_name("function")
    if expression is None or expression.type not in ("identifier", "attribute"):
        return False
    qualified = _package_name(expression, decorator, path, repo_dir, _DECORATORS)
    takes = _DECORATORS.get(qualified) if qualified is not None else None
    if takes is None and expression.type == "attribute":
        method = _text(expression.child_by_field_name("attribute"))
        owner = expression.child_by_field_name("object")
        if (
            method in _LIBRARY_DECORATORS
            and owner is not None
            and owner.type == "identifier"
            and _library_instance(_text(owner), decorator, path, repo_dir)
            and not _written(repo_dir, method, "django.template")
        ):
            takes = _LIBRARY_DECORATORS[method]
    return takes is not None and (call is None or _registers_only(call, takes))
