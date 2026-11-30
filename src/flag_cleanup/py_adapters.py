"""Which async adapters a Python file provably takes from their library.

``await sync_to_async(is_on)(request, "k")`` and ``await asyncio.to_thread(is_on,
request, "k")`` are folded as reads of ``is_on`` (``rules/python_accessors.toml``).
The rule matches the adapter by NAME, and a name proves nothing: a file can define
its own ``sync_to_async`` that negates the result, import one from a module of its
own, or rebind it in an ``except ImportError:`` fallback. So the engine folds such
a call only in a file carrying this module's fact for the adapter, and the fact is
written only when every binding of the name in the file is an accepted import.

The proof is a whitelist, and it is complete by construction rather than by
enumerating binders. A name counts only when:

* the file has an ACCEPTED import of it: ``from asgiref.sync import
  sync_to_async``, ``from channels.db import database_sync_to_async``, ``from
  asyncio import to_thread`` (no alias), or ``import asyncio`` for the
  ``asyncio.to_thread`` form, as a statement directly in the module body (not in
  a function, ``if``, ``try`` or ``with``, where it may not run, or be replaced);
* every NAME token spelling it in the file is one this analysis models: one of
  those imports, a load (``ast.Name`` in load context), an attribute name, a
  keyword-argument name, or a module path segment of another import; and the
  file has no star import, which binds names no token spells. Any other
  token (a ``def``, an assignment, a parameter, ``as``, ``global``, ``del``, a
  ``case`` capture, ``type X = ...``, any other import of the name, relative ones
  included) is a binding the analysis did not account for, and the name is not
  proven. This is the inliner's completeness argument (``python_fold``): binder
  forms nobody enumerated, including future ones, fail the count.

Two more ways to rebind a name fail the proof outright, since they spell no
token for it. An attribute store or ``del`` of the adapter's name
(``asyncio.to_thread = neg``, ``asgiref.sync.sync_to_async = neg``, a ``for``
target). And any way of reaching a namespace by a computed name, judged
structurally (:func:`_reaches_a_namespace`): a dunder outside a short list of
harmless ones (``__name__``, ``__all__``, ``__init__``, ...), any of
``globals``, ``locals``, ``vars``, ``exec``, ``eval``, ``compile``,
``setattr``, ``delattr`` or ``importlib``, or a frame attribute (``_getframe``,
``f_globals``, ``gi_frame``, ``tb_frame``, ...), each as a name, a string or
bytes constant, or a dot-separated segment of one (``getattr(f,
"__globals__")``, ``attrgetter("gi_frame.f_globals")``), an import of ``sys``,
``inspect``, ``importlib``, ``builtins``, ``ctypes``, ``gc`` or ``types``, or an
import of the file's own module. Any file importing ``sys`` or ``inspect``, or
using ``setattr`` or ``__dict__``, therefore folds no adapter read: the call is
left as written. ``import a.b`` binds ``a``, so its first segment is a binder
like any other.

Not seen: another module patching the library or this one at run time (a
test's ``monkeypatch.setattr(asyncio, "to_thread", fake)``), which no proof
over one file can rule out; and a reflective name built at run time
(``getattr(f, "__glob" + "als__")``, ``"".join(...)``, an f-string split
around a placeholder), which is obfuscation rather than code.
"""

from __future__ import annotations

import ast
import io
import os
import re
import tokenize
from pathlib import Path

from flag_cleanup import python_view

#: Each adapter name and the module it must be imported from.
_ADAPTERS = {
    "sync_to_async": "asgiref.sync",
    "database_sync_to_async": "channels.db",
    "to_thread": "asyncio",
}

#: The module an attribute-form adapter is read from (``asyncio.to_thread``).
_MODULES = frozenset({"asyncio"})

#: Dunder names a file may spell and still prove an adapter. Every other
#: `__x__` (`__globals__`, `__setattr__`, `__builtins__`, `__dict__`,
#: `__import__`, ...) can reach a namespace by a computed name.
_ALLOWED_DUNDERS = frozenset({
    "__name__", "__file__", "__all__", "__doc__", "__version__", "__init__",
    "__main__", "__future__", "__slots__", "__str__", "__repr__",
})

#: Names that read or write a namespace by a computed name, as NAME tokens:
#: the builtins that do, and the frame attributes that hand out a module's
#: globals without an import of `sys` or `inspect` (`os.sys._getframe()`, a
#: generator's `gi_frame`, a traceback's `tb_frame`, `f_back` up the stack).
_DYNAMIC_NAMES = frozenset({
    "globals", "locals", "vars", "exec", "eval", "compile", "setattr", "delattr",
    "importlib",
    "_getframe", "f_globals", "f_locals", "f_back", "gi_frame", "cr_frame",
    "ag_frame", "tb_frame",
})

#: Modules that hand out frames, module objects or namespaces: importing any
#: of them, in any form, proves no adapter in the file.
_REFLECTIVE_MODULES = frozenset({
    "sys", "inspect", "importlib", "builtins", "ctypes", "gc", "types",
})

_DUNDER = re.compile(r"__\w+__")


def _reaches_a_namespace(tree: ast.AST, tokens: list[str], module: str | None) -> bool:
    """Whether the file can bind a global, its own or a library module's, by
    a computed name: a dunder outside :data:`_ALLOWED_DUNDERS` or a name in
    :data:`_DYNAMIC_NAMES`, as a NAME token or a string or bytes constant (or
    a dot-separated segment of one), an import of a :data:`_REFLECTIVE_MODULES` module,
    or an import of itself (``module``, its dotted name or stem, when known).

    Structural rather than a list of exploits: three review rounds found a new
    in-file rebind each time (``locals()[...]``, ``f.__globals__[...]``,
    ``inspect.currentframe().f_globals``, ``__builtins__["setattr"]``,
    ``getattr(sys, "modules")``, ``_me.__setattr__``), and each reaches the
    namespace only through one of these; a fourth spelled them as strings
    (``getattr(f, "__globals__")``) or reached a frame without an import
    (``os.sys._getframe()``, ``gen.gi_frame``). Costs a fold in any file importing
    ``sys`` or ``inspect`` or using ``setattr``/``__dict__``: the call is left
    as written, which is safe.
    """
    if any(_reflective(token) for token in tokens):
        return True
    # The same names as a string are the same reach: `getattr(f,
    # "__globals__")`, `operator.attrgetter("gi_frame.f_globals")`, `getattr(b,
    # "setattr")`, `b"__globals__".decode()`. A string is read whole and by
    # each dot-separated segment (implicit concatenation and an f-string's
    # literal text included), so a name BUILT at run time (`"__glob" +
    # "als__"`, `"".join(...)`, an f-string split around a placeholder) is
    # not seen: that is obfuscation, and catching it would mean refusing
    # every computed `getattr`.
    for node in ast.walk(tree):
        if not isinstance(node, ast.Constant):
            continue
        value = node.value
        if isinstance(value, bytes):
            value = value.decode("latin-1")
        if isinstance(value, str) and any(_reflective(part) for part in value.split(".")):
            return True
    own = {module, module.rsplit(".", 1)[-1]} if module else set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.split(".")[0] in _REFLECTIVE_MODULES:
                    return True
                if alias.name in own or alias.name.rsplit(".", 1)[-1] in own:
                    return True
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0 and (node.module or "").split(".")[0] in _REFLECTIVE_MODULES:
                return True
            if node.module and (node.module in own or node.module.rsplit(".", 1)[-1] in own):
                return True
            if any(alias.name in _REFLECTIVE_MODULES or alias.name in own for alias in node.names):
                return True
    return False


def _reflective(name: str) -> bool:
    """Whether ``name`` is a dunder outside :data:`_ALLOWED_DUNDERS` or one of
    :data:`_DYNAMIC_NAMES`."""
    if name in _DYNAMIC_NAMES:
        return True
    return _DUNDER.fullmatch(name) is not None and name not in _ALLOWED_DUNDERS


#: The fact keys the adapter rules filter on.
ADAPTER_FACT = "python_adapter"
MODULE_FACT = "python_adapter_module"


def facts(source: str, module: str | None = None) -> list[dict[str, str]]:
    """The engine facts naming each adapter, or adapter module, ``source``
    provably binds only by its accepted import. ``module`` is the file's own
    module name, dotted or its stem, for the self-import check."""
    if not any(name in source for name in (*_ADAPTERS, *_MODULES)):
        return []
    try:
        tree = ast.parse(python_view.view(source))
    except (SyntaxError, ValueError):
        return []
    tokens = _name_tokens(source)
    if tokens is None:
        return []
    if any(
        isinstance(node, ast.ImportFrom) and any(alias.name == "*" for alias in node.names)
        for node in ast.walk(tree)
    ):
        # A star import binds names no token spells.
        return []
    if _reaches_a_namespace(tree, tokens, module):
        # Code that can bind a module global by a computed name
        # (`globals().update(sync_to_async=neg)`, `exec("...")`,
        # `sys.modules[__name__].x = ...`) spells no token for the name.
        return []
    found: list[dict[str, str]] = []
    for name, module in _ADAPTERS.items():
        accepted = sum(
            1
            for statement in tree.body
            if isinstance(statement, ast.ImportFrom)
            and statement.level == 0
            and statement.module == module
            for alias in statement.names
            if alias.name == name and alias.asname is None
        )
        if accepted and _only_accepted(tree, tokens, name, accepted):
            found.append({ADAPTER_FACT: name})
    for name in _MODULES:
        accepted = sum(
            1
            for statement in tree.body
            if isinstance(statement, ast.Import)
            for alias in statement.names
            if alias.name == name and alias.asname is None
        )
        members = frozenset(adapter for adapter, module in _ADAPTERS.items() if module == name)
        if accepted and _only_accepted(tree, tokens, name, accepted, members):
            found.append({MODULE_FACT: name})
    return found


def file_facts(paths: list[str]) -> dict[str, list[dict[str, str]]]:
    """:func:`facts` for each Python file in ``paths``, by absolute path."""
    result: dict[str, list[dict[str, str]]] = {}
    for path in paths:
        if not path.endswith((".py", ".pyi")):
            continue
        try:
            source = Path(path).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        found = facts(source, _module_name(path))
        if found:
            result[os.path.abspath(path)] = found
    return result


def _module_name(path: str) -> str | None:
    """The file's module name as far as its path tells: its dotted path below
    the outermost directory holding an ``__init__.py`` chain, else its stem (a
    package's ``__init__.py`` is the package). Only the self-import check
    reads it, and it matches the last segment too, so a guess that is too
    short still catches ``import m`` and ``from pkg import m``. When even the
    stem is unknown, a self-import binds the adapter only through an
    attribute store (``_me.sync_to_async = ...``) or a dunder
    (``_me.__setattr__``), which the other two checks refuse."""
    file = Path(path)
    parts = [file.parent.name] if file.stem == "__init__" else [file.stem]
    directory = file.parent if file.stem != "__init__" else file.parent.parent
    while (directory / "__init__.py").exists() and directory.name:
        parts.insert(0, directory.name)
        directory = directory.parent
    name = ".".join(part for part in parts if part)
    return name or None


def _only_accepted(
    tree: ast.AST, tokens: list[str], name: str, accepted: int, members: frozenset[str] = frozenset()
) -> bool:
    """Whether every NAME token spelling ``name`` is an accepted import of it
    (``accepted`` of them) or a use this analysis models.

    An attribute store or delete of ``name`` (``asgiref.sync.sync_to_async =
    neg``, ``sys.modules[__name__].sync_to_async = neg``), or of one of
    ``members`` for a module proof (``asyncio.to_thread = neg``), replaces the
    function the read reaches through, so it fails the proof outright.
    """
    modelled = accepted
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id == name:
            if not isinstance(node.ctx, ast.Load):
                return False
            modelled += 1
        elif isinstance(node, ast.Attribute) and (node.attr == name or node.attr in members):
            if not isinstance(node.ctx, ast.Load):
                return False
            modelled += node.attr == name
        elif isinstance(node, ast.keyword) and node.arg == name:
            modelled += 1
        elif isinstance(node, ast.ImportFrom):
            # A module path segment (`from asyncio import x`) names a module,
            # not this binding. The bound names are tokens too, and only the
            # accepted import's are modelled.
            modelled += (node.module or "").split(".").count(name)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                segments = alias.name.split(".")
                if alias.asname is None:
                    # `import a.b` binds `a`: its first segment is a binder,
                    # modelled only as the accepted `import asyncio` itself.
                    segments = segments[1:]
                modelled += segments.count(name)
    return tokens.count(name) == modelled


def _name_tokens(source: str) -> list[str] | None:
    try:
        return [
            token.string
            for token in tokenize.generate_tokens(io.StringIO(source).readline)
            if token.type == tokenize.NAME
        ]
    except (tokenize.TokenError, SyntaxError):
        return None
