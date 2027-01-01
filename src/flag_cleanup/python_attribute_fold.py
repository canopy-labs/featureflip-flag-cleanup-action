"""Fold the reads of a private Python attribute the run bound to a literal.

A flag read stored on ``self`` stops at the assignment::

    self._is_enabled = flag_is_active("k", user)    # -> self._is_enabled = True
    if self._is_enabled: ...                        # left as written

and the residue gate refuses the file, because an attribute is visible to every
method, to subclasses and to whatever else holds the object. This pass proves
the cases where nothing outside the class can see it, then replaces each read
with the literal (through the marker the engine folds, as a read bound to a local
is) and deletes the assignment. Every condition below must hold, and any other
shape keeps the old refusal:

* **The assignment is the run's.** A single ``self.<name> = True|False``
  statement, directly in a method body of a top-level class, whose value was not
  that literal before the run. Where it is all the method does, ``pass`` takes its place:
  the method may be called with arguments or run in a subclass's chain, so it is not deleted.
* **It runs at construction.** The method is ``__init__``, or a method of the
  class called as a bare ``self.<method>()`` statement directly in ``__init__``,
  the only definition of its name.
* **The attribute is private** (one leading underscore, not a dunder) and the
  class is plain: no decorator, no base class or metaclass, no ``__slots__``,
  no ``__getattr__``/``__getattribute__``/``__setattr__``/``__delattr__``.
* **Every occurrence of the name in the checkout is one of those this folds.**
  The name's text is counted over every text file of the checkout (ignored files
  included, whatever the suffix; a binary file or bytecode cannot spell it and is
  skipped, others are read with undecodable bytes replaced): it must equal the number of ``<first
  parameter>.<name>`` attribute nodes in the class, one store and the rest plain
  loads. A string, a comment, a keyword argument, a read in another file or another
  class, a second store, ``del`` or an augmented assignment each add a count the
  nodes do not account for, and the file is left alone.
* **Each read is a plain load of the method's own first parameter**, in a method
  that is neither a ``staticmethod`` nor a ``classmethod``, with nothing in it
  rebinding that parameter, and not the receiver of an attribute or subscript or
  a called function.
* **No dynamic access reaches the object.** A text rule, not a call shape: the class's
  file, and every file that names the class, refuse when they hold any of ``getattr``,
  ``setattr``, ``delattr``, ``hasattr``, ``attrgetter``, ``__setattr__``,
  ``__getattribute__``, ``__dict__``, ``vars(`` or ``dir(`` as a token.

Not seen: dynamic access (``getattr``, and ``setattr`` as well) in a file that never names
the class, reaching an instance it was handed. The name would have to be built to spell a
private attribute that appears nowhere in the checkout as text. A read that ran before the
store used to raise ``AttributeError`` and now sees the literal.
"""

from __future__ import annotations

import ast
import bisect
import io
import os
import re
import subprocess
import sys
import tokenize
from pathlib import Path

from flag_cleanup import python_fold, python_view, source_index

#: The ``bindings`` kind of a private attribute the run folded and deleted.
REMOVED_KIND = "removed attribute"

_LONE_CR = re.compile(r"\r(?!\n)")
_HOOKS = frozenset({"__slots__", "__getattr__", "__getattribute__", "__setattr__", "__delattr__", "__dict__"})
_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
_CLASS_LEVEL = re.compile(r"staticmethod|classmethod|__class_getitem__")


def inline_attribute_reads(before: str, after: str, marker: str, *, path: str, repo_dir: str) -> str:
    """``after`` with one qualifying attribute's reads folded through ``marker``
    and its assignment deleted; ``after`` itself when none qualifies."""
    if after == before or marker in after or _LONE_CR.search(after):
        return after
    try:
        tree = python_view.parse(after)
        previous = python_view.parse(before)
    except (SyntaxError, ValueError):
        return after
    data = after.encode("utf-8")
    lines = _line_starts(data)
    parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
    for klass in tree.body:
        if not isinstance(klass, ast.ClassDef):
            continue
        for statement, method, name, literal in _new_literals(klass, previous):
            edits = _plan(klass, statement, method, name, literal, parents, data, lines, marker)
            if edits is None:
                continue
            inside = sum(1 for n in ast.walk(klass) if isinstance(n, ast.Attribute) and n.attr == name)
            if after.count(name) != inside or not _unseen_elsewhere(name, klass.name, after, path, repo_dir):
                continue
            for start, end, text in sorted(edits, reverse=True):
                data = data[:start] + text.encode("utf-8") + data[end:]
            # What was replaced, for the PR's list of removed attributes.
            _state()["folded"][(str(Path(path).resolve()), klass.name, name)] = len(edits) - 1
            return data.decode("utf-8")
    return after


def _new_literals(klass: ast.ClassDef, previous: ast.Module):
    """``(statement, method, name, value)`` for each private ``self.<name> =
    True|False`` that ``previous`` held as something else (or not at all)."""
    held = {
        (c.name, n.targets[0].attr)
        for c in previous.body
        if isinstance(c, ast.ClassDef)
        for f in ast.walk(c)
        if isinstance(f, _FUNCTIONS)
        for n in ast.walk(f)
        if isinstance(n, ast.Assign) and len(n.targets) == 1 and isinstance(n.targets[0], ast.Attribute)
        and not (isinstance(n.value, ast.Constant) and isinstance(n.value.value, bool))
    }
    for method in klass.body:
        if not isinstance(method, _FUNCTIONS) or not method.args.args:
            continue
        owner = method.args.args[0].arg
        for statement in method.body:
            if not (isinstance(statement, ast.Assign) and len(statement.targets) == 1):
                continue
            target, value = statement.targets[0], statement.value
            if not (
                isinstance(target, ast.Attribute)
                and isinstance(target.value, ast.Name)
                and target.value.id == owner
                and isinstance(value, ast.Constant)
                and isinstance(value.value, bool)
            ):
                continue
            name = target.attr
            if name.startswith("_") and not name.startswith("__") and (klass.name, name) in held:
                yield statement, method, name, value.value


def _plan(klass, statement, method, name, literal, parents, data, lines, marker):
    """The byte edits that fold ``name``, or ``None`` when the class does not qualify."""
    if klass.decorator_list or klass.bases or klass.keywords:
        return None
    if any(isinstance(n, ast.Name) and n.id in _HOOKS for n in ast.walk(klass)):
        return None
    for item in klass.body:
        if isinstance(item, _FUNCTIONS) and item.name in _HOOKS:
            return None
    if not _runs_at_construction(klass, method):
        return None
    reads: list[ast.Attribute] = []
    stores = 0
    for function in (f for f in ast.walk(klass) if isinstance(f, _FUNCTIONS)):
        # Only a method of the class itself owns `self`; one nested in a method is
        # judged through that method.
        if function not in klass.body:
            continue
        owner = function.args.args[0].arg if function.args.args else None
        for node in ast.walk(function):
            if not (isinstance(node, ast.Attribute) and node.attr == name):
                continue
            if node is statement.targets[0]:  # identity: Python ast nodes
                stores += 1
                continue
            if not _plain_read(node, owner, function, parents):
                return None
            reads.append(node)
    counted = sum(1 for n in ast.walk(klass) if isinstance(n, ast.Attribute) and n.attr == name)
    if stores != 1 or counted != stores + len(reads):
        return None
    edits = [(*_span(node, lines), f"{marker}({literal})") for node in reads]
    if len(method.body) == 1:
        # The method may be called or overridden, so it stays, with a body that does nothing.
        start, end = _span(statement, lines)
        line = data[start : lines[statement.end_lineno] if statement.end_lineno < len(lines) else len(data)]
        rest = line[end - start :]
        if rest.strip() and not rest.lstrip().startswith(b"#"):
            return None
        edits.append((start, start + len(line.rstrip()), "pass"))
        return edits
    removal = _statement_lines(statement, data, lines)
    if removal is None:
        return None
    edits.append((*removal, ""))
    return edits


def _runs_at_construction(klass: ast.ClassDef, method) -> bool:
    if method.name == "__init__":
        return sum(1 for i in klass.body if isinstance(i, _FUNCTIONS) and i.name == "__init__") == 1
    constructors = [i for i in klass.body if isinstance(i, _FUNCTIONS) and i.name == "__init__"]
    if len(constructors) != 1 or not constructors[0].args.args:
        return False
    if sum(1 for i in klass.body if isinstance(i, _FUNCTIONS) and i.name == method.name) != 1:
        return False
    self_name = constructors[0].args.args[0].arg
    return any(
        isinstance(s, ast.Expr)
        and isinstance(s.value, ast.Call)
        and not s.value.args
        and not s.value.keywords
        and isinstance(s.value.func, ast.Attribute)
        and s.value.func.attr == method.name
        and isinstance(s.value.func.value, ast.Name)
        and s.value.func.value.id == self_name
        for s in constructors[0].body
    )


def _plain_read(node: ast.Attribute, owner: str | None, function, parents) -> bool:
    if owner is None or not isinstance(node.ctx, ast.Load):
        return False
    if not (isinstance(node.value, ast.Name) and node.value.id == owner):
        return False
    if any(_CLASS_LEVEL.search(ast.unparse(d)) for d in function.decorator_list):
        return False
    parent = parents.get(node)
    if (
        isinstance(parent, ast.Attribute)
        or (isinstance(parent, ast.Call) and parent.func is node)  # identity: Python ast nodes
        or (isinstance(parent, ast.Subscript) and parent.value is node)  # identity: Python ast nodes
        or isinstance(parent, (ast.Delete, ast.AugAssign))
    ):
        return False
    # Nothing in the method binds the parameter's name again, by any statement or
    # pattern, and no nested scope takes one of that name.
    for inner in ast.walk(function):
        if _binds(inner, owner):
            return False
        if inner is not function and isinstance(inner, (*_FUNCTIONS, ast.Lambda)):  # identity: Python ast nodes
            arguments = inner.args
            names = [a.arg for a in (*arguments.posonlyargs, *arguments.args, *arguments.kwonlyargs)]
            names += [a.arg for a in (arguments.vararg, arguments.kwarg) if a is not None]
            if owner in names:
                return False
        if isinstance(inner, ast.ClassDef):
            return False
    return True


def _binds(node: ast.AST, name: str) -> bool:
    """Whether ``node`` binds ``name`` (a store or delete, a walrus, an import alias, a pattern capture,
    a handler, a ``global``/``nonlocal``, a nested definition or a type parameter)."""
    if isinstance(node, ast.Name):
        return node.id == name and not isinstance(node.ctx, ast.Load)
    if isinstance(node, (ast.Global, ast.Nonlocal)):
        return name in node.names
    if isinstance(node, ast.alias):
        return (node.asname or node.name).split(".")[0] == name
    if isinstance(node, (ast.MatchAs, ast.MatchStar, ast.ExceptHandler)):
        return node.name == name
    if isinstance(node, ast.MatchMapping):
        return node.rest == name
    if isinstance(node, (*_FUNCTIONS, ast.ClassDef)):
        return node.name == name or any(getattr(p, "name", None) == name for p in getattr(node, "type_params", ()))
    return type(node).__name__ in ("TypeVar", "ParamSpec", "TypeVarTuple") and node.name == name


def _line_starts(data: bytes) -> list[int]:
    starts = [0]
    for match in re.finditer(rb"\n", data):
        starts.append(match.end())
    return starts


def _span(node: ast.AST, lines: list[int]) -> tuple[int, int]:
    return lines[node.lineno - 1] + node.col_offset, lines[node.end_lineno - 1] + node.end_col_offset


def _statement_lines(statement: ast.stmt, data: bytes, lines: list[int]) -> tuple[int, int] | None:
    """The whole lines ``statement`` sits on, when it shares them with nothing but
    indentation and a trailing comment."""
    start, end = _span(statement, lines)
    first = lines[statement.lineno - 1]
    finish = lines[statement.end_lineno] if statement.end_lineno < len(lines) else len(data)
    if data[first:start].strip():
        return None
    rest = data[end:finish].strip()
    if rest and not rest.startswith(b"#"):
        return None
    return first, finish


_FALLBACK: dict = {}


def _state() -> dict:
    """What this pass remembers for one transform: the scans of the checkout and the attributes it folded."""
    memo = source_index.transform_memo("python-attribute-fold")
    state = _FALLBACK if memo is None else memo
    state.setdefault("scan", {})
    state.setdefault("folded", {})
    return state


def _text_files(root: Path):
    """Every file below ``root`` that git tracks, does not ignore, or ignores, as paths.

    A gitlink or a symlink to a directory is walked into, following symlinks, each real directory
    once. Without git the whole tree is walked the same way, ``.git`` left out."""
    seen: set[str] = set()
    try:
        names: set[str] = set()
        for args in (("--cached",), ("--others", "--exclude-standard"), ("--others", "--ignored", "--exclude-standard")):
            names.update(source_index._ls_files(str(root), *args))
        entries = [root / n for n in sorted(names)]
    except (OSError, subprocess.CalledProcessError):
        entries = [root]
    for entry in entries:
        if entry.is_dir():
            yield from _walk(entry, seen)
        else:
            yield entry


def _walk(directory: Path, seen: set[str]):
    for current, dirs, names in os.walk(directory, followlinks=True):
        real = os.path.realpath(current)
        if real in seen:
            dirs[:] = []
            continue
        seen.add(real)
        dirs[:] = sorted(d for d in dirs if d != ".git")
        for name in sorted(names):
            yield Path(current) / name


def _unseen_elsewhere(name: str, klass_name: str, after: str, path: str, repo_dir: str) -> bool:
    """Whether nothing outside the class folded here names the attribute, and no
    dynamic access can reach it: see the module docstring.

    The checkout is streamed, one file in memory at a time, and only the verdict is kept per
    (checkout, file, name, class) for the transform."""
    if _reaches_by_name(after, python=True, name=name):
        return False
    key = (source_index.checkout_root(repo_dir), str(Path(path).resolve()), name, klass_name)
    scans = _state()["scan"]
    if key not in scans:
        scans[key] = _scan(Path(key[0]), Path(key[1]), name, klass_name)
    return scans[key]


def _scan(root: Path, here: Path, name: str, klass_name: str) -> bool:
    word = re.compile(rf"\b{re.escape(klass_name)}\b")
    for entry in _text_files(root):
        if entry.suffix == ".pyc" or entry.resolve() == here:
            continue
        try:
            data = entry.read_bytes()
        except FileNotFoundError:
            continue  # a dangling link
        except OSError:
            return False
        if b"\0" in data[:8192]:
            continue
        text = data.decode("utf-8", errors="replace")
        if name in text or (word.search(text) and _reaches_by_name(text, python=entry.suffix in (".py", ".pyi"), name=name)):
            return False
    return True


#: Any spelling of a dynamic attribute access, as a token: a file holding one that names the
#: class could reach the attribute by a name built at run time. The ``getattr`` family has no
#: trailing boundary (``getattr_static``); ``vars`` and ``dir`` are whole tokens.
_DYNAMIC = re.compile(
    r"(?<![A-Za-z0-9_])(?:getattr|setattr|delattr|hasattr|attrgetter|getmembers|__getstate__|__delattr__|"
    r"__setattr__|__getattribute__|__dict__|(?:vars|dir)(?![A-Za-z0-9_]))"
)


_NAMED_ACCESS = frozenset({"getattr", "hasattr", "setattr", "delattr"})
#: Names that run, build or look up code by a string: any use in a file this judges refuses.
_CODE_BY_STRING_NAMES = frozenset({"eval", "exec", "compile", "__import__"})
_CODE_BY_STRING_MEMBERS = frozenset({"methodcaller", "attrgetter", "import_module"})
#: A literal attribute name that hands back the machinery itself.
_MACHINERY = frozenset(
    {
        "getattr", "setattr", "delattr", "hasattr", "attrgetter", "methodcaller", "vars", "dir", "eval", "exec",
        "compile", "builtins", "operator", "importlib", "import_module", "getmembers", "getattr_static",
    }
)
#: Text in a string that spells a dynamic access, whatever runs the string later.
_ACCESS_IN_STRING = ("__getattribute__", "getattr(", "__dict__", "__setattr__", "__delattr__", "attrgetter", "methodcaller")


def _plain_literal(node: ast.AST, name: str) -> bool:
    """One str literal naming an attribute that is neither the folded one, a dunder nor the machinery."""
    if not (isinstance(node, ast.Constant) and isinstance(node.value, str)):
        return False
    value = node.value
    if not value or name in value or value == name:
        return False
    return not any(
        (part.startswith("__") and part.endswith("__")) or part in _MACHINERY for part in value.split(".")
    )


def _reaches_by_name(text: str, *, python: bool, name: str = "") -> bool:
    """Whether ``text`` holds a dynamic attribute access this cannot rule out.

    A Python file is refused for: any use of ``eval``, ``exec``, ``compile``, ``__import__``,
    ``methodcaller``, ``attrgetter`` or ``import_module``; a string spelling ``__getattribute__``,
    ``getattr(``, ``__dict__`` and the like; a star import from a module that is not the standard
    library's (it could bind its own ``getattr``). Every token of :data:`_DYNAMIC` must then be the
    callee of the builtin ``getattr``/``hasattr``/``setattr``/``delattr`` handed a second argument that
    is one plain string literal (:func:`_plain_literal`: not a dunder, not the machinery such as
    ``__dict__`` or ``getattr``, not the folded name), or pytest's ``monkeypatch.setattr`` with such a
    literal. Any other spelling (a rebinding of the name, ``inspect.getattr_static``, ``vars``, a name
    built at run time) keeps the refusal, as does a file that does not parse and any file that is not
    Python and holds a token."""
    matches = list(_DYNAMIC.finditer(text))
    if not python:
        return bool(matches)
    try:
        tree = python_view.parse(text)
    except (SyntaxError, ValueError):
        return True
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and (node.id in _CODE_BY_STRING_NAMES or node.id in _CODE_BY_STRING_MEMBERS):
            return True
        if isinstance(node, ast.Attribute) and node.attr in _CODE_BY_STRING_MEMBERS:
            return True
        if isinstance(node, ast.alias) and (node.name.split(".")[-1] in _CODE_BY_STRING_MEMBERS | _CODE_BY_STRING_NAMES):
            return True
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and any(w in node.value for w in _ACCESS_IN_STRING):
            return True
        if isinstance(node, ast.ImportFrom) and any(a.name == "*" for a in node.names):
            module = (node.module or "").split(".")[0]
            if node.level or module not in sys.stdlib_module_names:
                return True
    if not matches:
        return False
    starts = _line_starts(text.encode("utf-8"))
    # Only a NAME token is code: the word in a comment or a string is no access.
    try:
        names = {
            token.start
            for token in tokenize.generate_tokens(io.StringIO(text).readline)
            if token.type == tokenize.NAME and _DYNAMIC.match(token.string)
        }
    except (tokenize.TokenError, SyntaxError, IndentationError):
        return True
    accepted: set[tuple[int, int]] = set()
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id in _NAMED_ACCESS
            and len(node.args) >= 2
            and not any(isinstance(a, ast.Starred) for a in node.args)
            and not any(k.arg is None for k in node.keywords)
            and _plain_literal(node.args[1], name)
        ):
            accepted.add((node.func.lineno, node.func.col_offset))
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "setattr"
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "monkeypatch"
            and not any(isinstance(a, ast.Starred) for a in node.args)
            and len(node.args) in (2, 3)
            and _plain_literal(node.args[0 if len(node.args) == 2 else 1], name)
            and all(k.arg == "raising" for k in node.keywords)
        ):
            # pytest's `monkeypatch.setattr(target, "name", value)` or
            # `monkeypatch.setattr("pkg.mod.name", value)`: the name is a literal.
            accepted.add((node.func.end_lineno, node.func.end_col_offset - len("setattr")))
    for match in matches:
        if (text.count("\n", 0, match.start()) + 1, match.start() - (text.rfind("\n", 0, match.start()) + 1)) not in names:
            continue
        offset = len(text[: match.start()].encode("utf-8"))
        line = bisect.bisect_right(starts, offset)
        if match.group(0) not in _NAMED_ACCESS or (line, offset - starts[line - 1]) not in accepted:
            return True
    return False


# Re-exported so the caller needs one import for the pass and the marker it shares.
marker_for = python_fold.marker_for


def removed_attributes(before: str, after: str, path: str | None = None) -> tuple[str, ...]:
    """``Class.name (N reads folded)`` for each private attribute this pass folded in ``path``: N is the
    number of reads it replaced, and the attribute must also be gone from ``after``."""
    folded = _state()["folded"]
    if path is None or after == before:
        return ()
    here = str(Path(path).resolve())
    rows = []
    for (owner, klass, name), replaced in folded.items():
        if owner == here and replaced >= 1 and name not in after:
            rows.append(f"{klass}.{name} ({replaced} read{'s' if replaced != 1 else ''} folded)")
    return tuple(sorted(rows))
