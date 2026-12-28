"""Who can load an exported flag table, and does each of them read it by a literal key?

:mod:`flag_cleanup.ts_table_reads` proves a table's own file. An EXPORTED table
is also read from other modules, and a read there by a runtime key
(``tables[name]``) would change when the entry goes. This module decides
whether every module that can load the declaring file is RESOLVED and reads the
table by literals only. Anything unresolved or unexplained holds.

* A static import, re-export, ``require('lit')`` or ``import('lit')`` anywhere
  in the checkout (TS/JS files and the script blocks of Vue, Svelte, Astro and
  MDX files) is resolved with the checkout's own resolver
  (:func:`flag_cleanup.cross_file_ts._resolve`: relative paths, tsconfig
  ``paths``, workspace packages). One that resolves to the declaring file, or to
  a barrel that re-exports it, is an importer. One that resolves to nothing is
  harmless when it is provably an external package
  (:func:`~flag_cleanup.cross_file_ts.package_outside`: no config can alias it,
  no workspace names it) or a relative path that names no module of the table;
  otherwise it may be any module carrying the table (a ``paths`` entry of a
  config that is not installed, an alias, a hoisted install), and is read as
  a load of each of them: what it binds is followed like an importer's, and a
  re-export of all of it, or of a name the table is carried under, holds.
* A load whose module cannot be read (``import(expr)``, ``require(expr)``,
  a ``createRequire`` function called with either) may load ANY module, the
  table's from another package too: Node resolves a relative path across
  package boundaries. Its result is read as a namespace import of every
  module carrying the table, so it holds unless it is discarded or read only
  by names the table is not exported under. Only one whose literal start
  names a package (``import(`pkg/${x}`)``) is scoped by package. Any other
  loader (``import.meta.glob``, ``require.context``, ``require`` handed on)
  anywhere in the checkout holds.
* In an importer, a named import must be read as ``N.lit``, ``N['lit']`` or
  ``N[CONST]``; a namespace import ``NS`` only as ``NS.NAME.lit`` (and
  ``NS.other``, and called: ``NS()`` reads none of it); everything else
  holds, and so does ``eval``, ``Function`` or ``with`` in the importer.
* Any other file that is not TS/JS, a component, or inert prose and that names
  the declaring module's path or package holds.
"""

from __future__ import annotations

import contextvars
import os
import re
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from tree_sitter import Node

from flag_cleanup import cross_file_ts, source_bytes, source_index, ts_flag_maps, ts_new, ts_syntax, ts_table_reads

_TRANSPARENT = frozenset(
    {"parenthesized_expression", "as_expression", "non_null_expression", "satisfies_expression", "type_assertion"}
)
_OBJECT_MEMBERS = frozenset(
    {
        "valueOf", "toString", "toLocaleString", "hasOwnProperty", "isPrototypeOf", "propertyIsEnumerable",
        "constructor", "__proto__", "__defineGetter__", "__defineSetter__", "__lookupGetter__", "__lookupSetter__",
    }
)
_SCRIPT_SUFFIXES = (".ts", ".mts", ".cts", ".tsx", ".js", ".jsx", ".mjs", ".cjs")
_INERT = frozenset({".md", ".markdown", ".rst", ".txt", ".lock", ".log", ".csv", ".tsv"})
#: Source files of other languages: none loads a JavaScript module (Kotlin's
#: `require(…)` is a precondition).
_OTHER_LANGUAGES = frozenset(
    {
        ".kt", ".kts", ".java", ".scala", ".groovy", ".cs", ".fs", ".vb", ".go", ".py", ".rb", ".php", ".swift",
        ".dart", ".rs", ".c", ".h", ".cc", ".cpp", ".hpp", ".m", ".mm", ".ex", ".exs", ".erl", ".hs", ".lua", ".r",
    }
)
#: Configs of tools that read code without running it: naming a module there
#: (knip's `entry`) loads nothing.
_STATIC_TOOL_CONFIGS = frozenset({"knip.json", "knip.jsonc", ".knip.json", ".knip.jsonc"})
_DYNAMIC_NAMES = ("import.meta.glob", "import.meta.globEager", "require.context")


def _text(node: Node) -> str:
    return node.text.decode("utf-8", "replace")


def _outer(node: Node) -> Node:
    while node.parent is not None and node.parent.type in _TRANSPARENT:
        node = node.parent
    return node


def _string_value(node: Node | None) -> str | None:
    if node is None:
        return None
    while node.type in _TRANSPARENT and node.named_children:
        node = node.named_children[0]
    if any(c.type == "escape_sequence" for c in node.named_children):
        return None  # a string spelled with an escape is not the text it shows
    if node.type == "string":
        return "".join(_text(c) for c in node.named_children if c.type == "string_fragment")
    if node.type == "template_string" and not any(c.type == "template_substitution" for c in node.named_children):
        return _text(node).strip("`")
    return None


class _Unreadable:
    """A module specifier spelled with an escape or a substitution
    (``'.\\x2fflags'``): not the text it shows, so where it loads from cannot
    be read. :func:`_specs` and :func:`_export_form` hand it on in place of the
    specifier, and every caller holds on it, so no check depends on another
    having run first."""

    __slots__ = ()

    def __repr__(self) -> str:
        return "UNREADABLE"


UNREADABLE = _Unreadable()
_UNREADABLE_REASON = "a module specifier spelled with an escape or a substitution"


def _real(path: str) -> str:
    return os.path.realpath(path)


@dataclass
class _Unit:
    """One body of code: a TS/JS file, or one script block of a component."""

    path: str
    text: str  # the whole file, for the mention scan
    root: Node
    shift: int  # byte offset of the code within ``text``
    whole: bool  # the code IS the file (not a block)
    #: An MDX ESM block whose end could not be found: it runs to the end of
    #: the document, so its string, regex and comment text may be prose.
    doubtful: bool = False


def _units(repo_dir: str, files: dict[str, tuple[str, Node]]) -> tuple[list[_Unit], str | None]:
    """Every body of code in the checkout, or ``(units, reason)`` when a component's code cannot be told apart."""
    units = [_Unit(path, source, root, 0, True) for path, (source, root) in files.items()]
    for listed in source_index.files(repo_dir, source_index.COMPONENT_SUFFIXES):
        location = listed.path if listed.path.is_absolute() else Path(repo_dir) / listed.path
        try:
            text = location.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return units, f"{location} cannot be read"
        doubtful: set[int] = set()
        regions = _code_regions(str(location), text, doubtful)
        outside = text
        if regions is not None:
            pieces, at = [], 0
            for tag, start, end in regions:
                if start in doubtful:
                    continue  # code that may be prose: its loads count here too
                pieces.append(text[at:tag])
                at = end
            pieces.append(text[at:])
            outside = "".join(pieces)
        if _LOAD_CALL.search(outside):
            return units, f"the markup of {location} loads modules (`import(`, `require(`, `import.meta` or another loader)"
        if regions is None:
            if re.search(r"\bimport\b|\brequire\b", text):
                return units, f"the code of {location} cannot be told from its markup"
            continue
        for _tag, start, end in regions:
            code = text[start:end]
            if code.strip():
                # MDX's ESM is JavaScript with JSX; a script block is read as TypeScript.
                grammar = "tsx" if str(location).endswith(".mdx") else "ts"
                units.append(_Unit(str(location), text, ts_syntax._parse(code, grammar), len(text[:start].encode("utf-8")), False, start in doubtful))
    return units, None


def _code_regions(path: str, text: str, doubtful: set[int] | None = None) -> list[tuple[int, int, int]] | None:
    """``cross_file_ts._script_regions``, plus an MDX document's ESM blocks
    (``import``/``export`` at the top level, :func:`cross_file_ts._mdx_layout`),
    which are code with no tag (``tag`` is ``start``). In order. ``doubtful``
    (when given) collects the start of each ESM block whose end the lexer
    could not find."""
    regions = cross_file_ts._script_regions(path, text)
    if regions is None or not path.endswith(".mdx"):
        return regions
    esm = [(start, start, end) for start, end, kind in cross_file_ts._mdx_layout(text, doubtful) if kind == "code"]
    return sorted(regions + esm)


def _jsx_unread(unit: "_Unit") -> bool:
    """Whether a component block read as TypeScript may hold JSX (``</``,
    ``/>``): that grammar lexes JSX as regex, string or comment text even in
    a parse with no error, so none of that text may be skipped."""
    if unit.whole or unit.path.endswith(".mdx"):
        return False
    code = unit.root.text  # root-text-ok: a containment test, no offsets
    return b"</" in code or b"/>" in code


def hold_reason(
    repo_dir: str,
    files: dict[str, tuple[str, Node]],
    declaring: str,
    names: set[str],
    *,
    keys=None,
    use=None,
    cache: dict | None = None,
) -> str | None:
    """Why the exported table ``names`` of ``declaring`` cannot be proven read only by literals, else ``None``.

    ``keys`` (a :class:`flag_cleanup.ts_table_keys.Prover`) also accepts a read
    by a key it proves (a constant of another module, or a parameter whose
    callers are proven). ``use(unit, outer, holder)`` replaces the test of
    each use altogether: the key-parameter proof asks this same question of a
    function, whose uses must be calls with proven keys. ``cache`` keeps the
    checkout-wide work (units, dynamic loads, resolutions) across calls over
    the same ``files``.
    """
    cache = {} if cache is None else cache
    stop = cross_file_ts._stop_for(repo_dir)
    if "units" not in cache:
        cache["units"] = _units(repo_dir, files)
    units, why = cache["units"]
    if why is not None:
        return why
    resolved: dict[tuple[str, str], str | None] = cache.setdefault("resolved", {})
    if use is None:
        use = _table_use(keys)

    def resolve(path: str, spec: str) -> str | None:
        key = (path, spec)
        if key not in resolved:
            # `solution`: a Vite app's `tsconfig.json` holds only `references`;
            # the project that includes the reader holds its `paths` (`@/*`).
            found = cross_file_ts._resolve(path, spec, stop, workspace=True, solution=True)
            resolved[key] = _real(found) if found else None
        return resolved[key]

    carrying: dict[str, set[str]] = {_real(declaring): set(names)}
    stems = _stems(declaring)
    # No load is scoped by the package that holds it. Node resolves a
    # relative path across package boundaries; a computed part, or a literal
    # `..`, climbs out of a package named first (`pkg/../../app/flags`); an
    # undeclared name can reach a hoisted workspace package; and an `imports`
    # map, a bundler alias or a tsconfig `paths` entry sends a name anywhere.
    # The packages say only where a build may put a file (`_BuiltPaths`).
    from flag_cleanup.ts_exported_props import _Packages

    packages = cache.setdefault("packages", _Packages(repo_dir))
    if "aliases" not in cache:
        cache["aliases"] = _alias_state(repo_dir)
    if "hazards" not in cache:
        cache["hazards"] = [(unit.path, why) for unit in units if (why := _dynamic_hazard(unit)) is not None]
    for where, why in cache["hazards"]:
        return f"{why} in {where}"
    # Re-exports, to a fixpoint: the files that hand the table on, and its names there.
    changed = True
    while changed:
        changed = False
        for unit in units:
            here = _real(unit.path)
            for node in ts_syntax._walk(unit.root):
                kind = _export_form(node)
                if kind is None:
                    continue
                spec, items = kind
                if spec is UNREADABLE:
                    return f"{_UNREADABLE_REASON} in {unit.path}"
                source_module = resolve(unit.path, spec) if spec is not None else None
                if spec is not None:
                    if source_module not in carrying:
                        continue
                    wanted = carrying[source_module]
                    escaped = _escaped_name_in(node)
                    if escaped is not None:
                        return f"a re-export of the module in {unit.path} names `{_text(escaped)}` with an escape"
                    if _string_names(node):
                        return f"a re-export of the module in {unit.path} names an export by a string"
                    if any(c.type == "namespace_export" for c in node.named_children):
                        return f"`export * as` in {unit.path} hands the module on as a namespace"
                    if any(imported == "default" for imported, _ in items) and _DEFAULT_IS_MODULE in _namespace_names(wanted, source_module):
                        # `export { default as all } from './flags'`: of a module
                        # that may be CommonJS, the whole module.
                        return f"a re-export of the default of a module that may be CommonJS in {unit.path} hands the whole module on"
                    for imported, exported in items:
                        if imported == "*":
                            new = set(wanted)
                        elif imported in wanted:
                            new = {exported}
                        else:
                            continue
                        if not new <= carrying.setdefault(here, set()):
                            carrying[here] |= new
                            changed = True
                else:
                    # `export { L as A }` of a name this file imported from a carrying module.
                    for imported, exported in items:
                        origin = _imported_from(unit, imported, resolve, carrying)
                        if origin and _string_names(node):
                            return f"an export of the table in {unit.path} names it by a string"
                        if origin and exported not in carrying.setdefault(here, set()):
                            carrying[here].add(exported)
                            changed = True
    carrying = {k: v for k, v in carrying.items() if v}
    for module in carrying:
        stems |= _stems(module)
    if "unit_paths" not in cache:
        cache["unit_paths"] = frozenset(_real(unit.path) for unit in units)
    built = _BuiltPaths(carrying, packages, cache["unit_paths"])
    by_path: dict[str, list[_Unit]] = {}
    for unit in units:
        by_path.setdefault(_real(unit.path), []).append(unit)
    why = _module_object(carrying, by_path)
    if why is not None:
        return why
    token = _CARRIED_EXPORTS.set(_carried_exports(carrying, by_path, resolve))
    try:
        for unit in units:
            with cross_file_ts.keeping_package_answers(cache.setdefault("package_answers", {})):
                why = _unit_reason(unit, repo_dir, resolve, carrying, stems, declaring, use, cache["aliases"], built)
            if why is not None:
                return why
    finally:
        _CARRIED_EXPORTS.reset(token)
    folders: dict[str, set[str]] = {}
    for module in (*carrying, _real(declaring)):
        folders.setdefault(Path(module).stem, set()).add(Path(module).parent.name)
    modules = frozenset((*carrying, _real(declaring)))
    asked = ("other", _real(declaring), frozenset(stems), modules)
    if asked not in cache:
        cache[asked] = _other_files(repo_dir, declaring, stems, folders, modules, packages)
    return cache[asked]


def _module_object(carrying: dict[str, set[str]], by_path: dict[str, list["_Unit"]]) -> str | None:
    """Why a carrying module may read the table through its own module
    object, else ``None``.

    Under CommonJS emit ``this`` at the top level, ``module`` and ``exports``
    ARE the module object, and a function called through the module
    (``ns.pick(k)``) gets it as ``this``: ``Object.values(module.exports)``
    reaches the table even from a function imported by name. Calls through
    the module hold where they are made (:func:`_called`); here, any free
    ``this``, ``module`` or ``exports`` in a carrying module holds, with no
    value followed. The one use let through is a write that discards its
    value: ``module.exports = v``, ``module.exports.x = v``, ``exports.x = v``
    as a statement (it reads no property). A carrying module that cannot be
    read holds."""
    for module in carrying:
        units = by_path.get(module)
        if not units:
            return f"{module} carries the table and cannot be read for its module object"
        for unit in units:
            for node in ts_syntax._walk(unit.root):
                if node.type == "this":
                    named = "this"
                elif (
                    node.type in ("identifier", "shorthand_property_identifier") and node.child_count == 0
                    and _text(node) in ("module", "exports") and not _export_write(node)
                    and not ts_table_reads.type_only(node)
                ):
                    named = _text(node)
                else:
                    continue
                line = unit.text.encode("utf-8")[: node.start_byte + unit.shift].count(b"\n") + 1
                return (
                    f"`{named}` in {unit.path} (line {line}) may be the module object carrying the table "
                    "(under CommonJS emit), which may be read whole"
                )
    return None


def _export_write(node: Node) -> bool:
    """Whether ``node`` (``module`` or ``exports``) only opens a write whose
    value is discarded: ``module.exports = v;``, ``module.exports.x = v;``,
    ``exports.x = v;``."""

    def member_of(inner: Node, prop: str | None) -> Node | None:
        holder = inner.parent
        if holder is None or holder.type != "member_expression" or holder.child_by_field_name("object") != inner:
            return None
        name = holder.child_by_field_name("property")
        if name is None or name.type != "property_identifier" or (prop is not None and _text(name) != prop):
            return None
        if _text(name) == "__proto__" or _escaped(name):
            return None  # a store of the module's prototype: its members get the module as `this`
        return holder

    def written(target: Node) -> bool:
        assignment = target.parent
        return (
            assignment is not None and assignment.type == "assignment_expression"
            and assignment.child_by_field_name("left") == target
            and assignment.parent is not None and assignment.parent.type == "expression_statement"
        )

    if node.type != "identifier":
        return False
    if _text(node) == "exports":
        member = member_of(node, None)
        return member is not None and written(member)
    exports = member_of(node, "exports")
    if exports is None:
        return False
    if written(exports):
        value = exports.parent.child_by_field_name("right")
        # `module.exports = { __proto__: x }` sets the module's prototype.
        return value is None or not any(
            "__proto__" in _text(key).strip("'\"") or _escaped(key)
            for part in value.named_children if part.type == "pair" and (key := part.child_by_field_name("key")) is not None
        )
    member = member_of(exports, None)
    return member is not None and written(member)


#: Every name a carrying module exports, while :func:`hold_reason` reads the
#: units; ``None`` when that set is open (or outside a proof).
_CARRIED_EXPORTS: contextvars.ContextVar[frozenset[str] | None] = contextvars.ContextVar("_CARRIED_EXPORTS", default=None)

#: Members a module object may have without exporting them: a CommonJS
#: ``exports`` inherits ``Object.prototype`` (``ns.valueOf()`` is the module
#: itself), and an ESM namespace (null prototype) cannot be told from it.
#: ``call``/``apply``/``bind`` and ``default`` (interop) for safety.
_INHERITED = _OBJECT_MEMBERS | frozenset({"call", "apply", "bind", "default"})


def _carried_exports(carrying: dict[str, set[str]], by_path: dict[str, list["_Unit"]], resolve) -> frozenset[str] | None:
    """Every name any carrying module exports, or ``None`` when one of them
    may export a name this cannot list: a module that cannot be read,
    ``export *`` of one whose names are open (a package, a specifier nothing
    resolves), ``export =``, a CommonJS store under a computed key, or
    ``module.exports =`` anything but an object literal of static keys and
    no spread. Followed through ``export *`` of modules it reads."""
    names: set[str] = set()
    seen: set[str] = set()
    queue = list(carrying)
    while queue:
        module = queue.pop()
        if module in seen:
            continue
        seen.add(module)
        units = by_path.get(module)
        if not units:
            return None
        for unit in units:
            found = _exported_names(unit)
            if found is None:
                return None
            listed, stars = found
            names |= listed
            for spec in stars:
                target = resolve(unit.path, spec)
                if target is None:
                    return None
                queue.append(_real(target))
    return frozenset(names)


def _exported_names(unit: "_Unit") -> tuple[set[str], list[str]] | None:
    """``(names, specifiers of export *)`` a unit exports, over-approximated
    (a type, a pattern's default value counts too), or ``None`` when open:
    also when a name is spelled with an escape, or a store names
    ``__proto__``."""
    names: set[str] = set()
    stars: list[str] = []

    def bound(pattern: Node) -> None:
        if pattern.type == "identifier":
            names.add(_text(pattern))
            return
        for part in ts_syntax._walk(pattern):
            if part.type in ("identifier", "shorthand_property_identifier_pattern"):
                names.add(_text(part))

    for node in ts_syntax._walk(unit.root):
        if node.type == "export_statement":
            source = node.child_by_field_name("source")
            if source is not None and _string_value(source) is None:
                return None
            star = any(c.type == "*" for c in node.children)
            space = next((c for c in node.named_children if c.type == "namespace_export"), None)
            if space is not None:
                inner = next((c for c in space.named_children), None)
                if inner is None:
                    return None
                names.add(_text(inner).strip("'\""))
            elif star:
                stars.append(_string_value(source))
            if any(c.type == "default" for c in node.children):
                names.add("default")
            for clause in node.named_children:
                if clause.type == "export_clause":
                    for part in clause.named_children:
                        inner, alias = part.child_by_field_name("name"), part.child_by_field_name("alias")
                        if part.type == "export_specifier" and inner is not None:
                            names.add(_text(alias if alias is not None else inner).strip("'\""))
            declaration = node.child_by_field_name("declaration")
            if declaration is not None:
                if declaration.type in ("lexical_declaration", "variable_declaration"):
                    for declarator in declaration.named_children:
                        name = declarator.child_by_field_name("name") if declarator.type == "variable_declarator" else None
                        if name is not None:
                            bound(name)
                else:
                    name = declaration.child_by_field_name("name")
                    if name is not None:
                        names.add(_text(name))
                    else:
                        # `export import x = …`, `export declare …`: every
                        # name in it, more than it exports.
                        names.update(_text(n) for n in ts_syntax._walk(declaration) if n.type in ("identifier", "type_identifier"))
        elif node.type == "export_assignment":
            return None  # `export = x`: whatever `x` holds
        elif node.type == "assignment_expression":
            left, right = node.child_by_field_name("left"), node.child_by_field_name("right")
            target = _text(left) if left is not None else ""
            if target in ("module.exports", "exports"):
                if right is None or right.type != "object":
                    return None
                for part in right.named_children:
                    if part.type == "shorthand_property_identifier":
                        names.add(_text(part))
                    elif part.type in ("pair", "method_definition"):
                        key = part.child_by_field_name("key") if part.type == "pair" else part.child_by_field_name("name")
                        if key is None or key.type not in ("property_identifier", "string", "number"):
                            return None
                        names.add(_text(key).strip("'\""))
                    elif part.type != "comment":
                        return None  # a spread, a computed key
            elif left is not None and left.type in ("member_expression", "subscript_expression"):
                holder = left.child_by_field_name("object")
                if holder is not None and _text(holder) in ("module.exports", "exports"):
                    if left.type == "member_expression":
                        prop = left.child_by_field_name("property")
                        names.add(_text(prop) if prop is not None else "")
                    else:
                        key = left.child_by_field_name("index")
                        value = _string_value(key) if key is not None else None
                        if value is None:
                            return None
                        names.add(value)
    if any("\\" in name for name in names) or "__proto__" in names:
        # A name spelled with an escape is not the text recorded; a store
        # of `__proto__` hands the module another object's members.
        return None
    return names, stars


def _foreign(prop: Node) -> bool:
    """Whether a member called through a carrying module's namespace names
    nothing any carrying module has: a static name, not escaped, in no
    carrying module's (closed) export set and not one a module object may
    inherit. Such a call reads nothing of the module."""
    carried = _CARRIED_EXPORTS.get()
    return (
        carried is not None and prop.type == "property_identifier" and not _escaped(prop)
        and _text(prop) not in carried and _text(prop) not in _INHERITED
    )


def _called(member: Node) -> bool:
    """Whether ``member`` (``o.m``) is called on ``o``: ``o.m(…)``,
    ``o.m?.(…)``, ``(o.m)(…)``, ``o.m`…` ``. The call hands ``o`` to ``m`` as
    ``this``."""
    top = _outer(member)
    call = top.parent
    return call is not None and call.type == "call_expression" and call.child_by_field_name("function") == top


def _stems(path: str) -> set[str]:
    p = Path(path)
    return {p.stem}


def _export_form(node: Node) -> tuple[str | _Unreadable | None, list[tuple[str, str]]] | None:
    """``(source or None, [(imported, exported)])`` for an ``export`` statement
    of names, and ``(UNREADABLE, [])`` for any ``export … from`` whose source
    cannot be read."""
    if node.type != "export_statement":
        return None
    source = node.child_by_field_name("source")
    spec = _string_value(source) if source is not None else None
    if source is not None and spec is None:
        return UNREADABLE, []
    items: list[tuple[str, str]] = []
    star = any(c.type in ("*", "namespace_export") for c in node.children)
    if star:
        return spec, [("*", "*")]
    for clause in node.named_children:
        if clause.type == "export_clause":
            for part in clause.named_children:
                if part.type != "export_specifier":
                    continue
                inner, alias = part.child_by_field_name("name"), part.child_by_field_name("alias")
                if inner is not None:
                    items.append((_text(inner), _text(alias) if alias is not None else _text(inner)))
    if not items:
        return None
    return spec, items


def _imported_from(unit: _Unit, local: str, resolve, carrying: dict[str, set[str]]) -> bool:
    """Whether ``local`` is a named import in ``unit`` of a name a carrying module exports."""
    for node in ts_syntax._walk(unit.root):
        if node.type != "import_statement":
            continue
        source = node.child_by_field_name("source")
        if source is None:
            continue  # `import x = require(...)`: read by `_specs`
        spec = _string_value(source)
        if spec is None:
            return True  # unreadable: it may be a carrying module
        module = resolve(unit.path, spec)
        if module not in carrying:
            continue
        for part in ts_syntax._walk(node):
            if part.type == "import_specifier":
                inner, alias = part.child_by_field_name("name"), part.child_by_field_name("alias")
                if inner is not None and _text(inner) in carrying[module] and _text(alias or inner) == local:
                    return True
    return False


_META_ALLOWED = frozenset({"env", "url", "hot", "dirname", "filename"})
_NAME_NODES = frozenset({"identifier", "property_identifier", "shorthand_property_identifier"})


def _dynamic_hazard(unit: _Unit) -> str | None:
    """A way to load a module this cannot follow, found by token. A load of a
    module this cannot read (``import(x)``, ``require(x)``, a
    ``createRequire`` function's call) is no hazard: :func:`_unit_reason`
    follows its result.

    Held: any import of ``module`` or ``node:module`` but a named import of
    ``createRequire`` alone; the name ``require`` (identifier or property)
    anywhere but as the callee of a call with one argument or the object of
    ``require.resolve``; ``createRequire`` anywhere but there or called, its
    function called at once or bound to a ``const`` that is only called
    (:func:`_require_makers`); the names ``System`` and
    ``__non_webpack_require__``; the identifier ``module`` anywhere but as the
    object of ``module.exports``; a string subscript spelling any of those
    (``module['require']``); ``import()`` with anything but a specifier and
    an options object; and ``import.meta`` members outside ``env``, ``url``,
    ``hot``, ``dirname`` and ``filename``.
    """
    makers = _require_makers(unit.root)
    for node in ts_syntax._walk(unit.root):
        if node.type in ("import_statement", "export_statement"):
            source = node.child_by_field_name("source")
            if source is not None and _string_value(source) is None:
                return "a module specifier spelled with an escape or computed"
            for child in node.named_children:
                if child.type == "import_require_clause":
                    for part in child.named_children:
                        if part.type == "string" and _string_value(part) is None:
                            return "a module specifier spelled with an escape"
        if node.type in _NAME_NODES and node.child_count == 0:
            word = _text(node)
            if word == "require":
                if node.type != "identifier" or not (_plain_require(node) or _resolves_only(node) or _requires_maker(node)):
                    return "a use of `require` other than a call with one argument"
            elif word == "createRequire":
                if not _maker_use(node, makers):
                    return "`createRequire` used other than to make a `require` that is only called"
            elif word in ("System", "__non_webpack_require__"):
                return f"`{word}`"
            elif word == "module" and node.type == "identifier" and not _module_exports(node):
                return "`module` used other than as `module.exports`"
        elif node.type == "subscript_expression":
            key = _string_value(node.child_by_field_name("index"))
            if key in ("require", "createRequire", "System", "module", "__non_webpack_require__"):
                return f"a `[\"{key}\"]` subscript"
        elif node.type == "meta_property":
            parent = node.parent
            member = None
            if parent is not None and parent.type == "member_expression" and parent.child_by_field_name("object") == node:
                prop = parent.child_by_field_name("property")
                member = _text(prop) if prop is not None else None
            if member not in _META_ALLOWED:
                return "an `import.meta` member that can load modules"
        elif node.type == "call_expression":
            function = node.child_by_field_name("function")
            arguments = node.child_by_field_name("arguments")
            if function is not None and function.type == "import":
                args = [a for a in (arguments.named_children if arguments is not None else []) if a.type != "comment"]
                if not args or len(args) > 2:
                    return "an `import()` that is not a specifier and its options"
    for node, spec in _specs(unit):
        if spec is UNREADABLE:
            if _load_call(node, makers):
                continue  # its result is followed (`_unit_reason`)
            return _UNREADABLE_REASON
        if spec in ("module", "node:module") and not _imports_maker_only(node):
            return "a load of `module` (`import`, `export`, `require` or `import()`)"
    for node in ts_syntax._walk(unit.root):
        factory = _factory(node) if node.type == "call_expression" else None
        loader = _factory_loader(factory) if factory is not None else None
        if loader is None:
            continue
        calls = {c.id for c in _loader_calls(factory, loader)}
        for mention in ts_syntax._walk(factory):
            if mention.type != "identifier" or _text(mention) != loader or mention.child_count:
                continue
            if mention.parent is not None and mention.parent.type in ("required_parameter", "optional_parameter", "formal_parameters"):
                continue
            if mention.parent is not None and mention.parent.type == "arrow_function" and mention.parent.child_by_field_name("parameter") == mention:
                continue
            call = mention.parent
            while call is not None and call.type in ("await_expression", *_TRANSPARENT):
                call = call.parent
            if call is None or call.id not in calls:
                return "a mock factory's loader used other than by calling it"
    return None


def _module_exports(identifier: Node) -> bool:
    """``module`` as the object of ``module.exports``."""
    parent = identifier.parent
    if parent is None or parent.type != "member_expression" or parent.child_by_field_name("object") != identifier:
        return False
    prop = parent.child_by_field_name("property")
    return prop is not None and _text(prop) == "exports"


def _plain_require(identifier: Node) -> bool:
    """``require`` as the callee of a call with one argument: a load, read by
    :func:`_specs` (a computed one's result is followed)."""
    parent = identifier.parent
    if parent is None or parent.type != "call_expression" or parent.child_by_field_name("function") != identifier:
        return False
    arguments = parent.child_by_field_name("arguments")
    args = [a for a in (arguments.named_children if arguments is not None else []) if a.type != "comment"]
    return len(args) == 1


def _resolves_only(identifier: Node) -> bool:
    """``require`` as the object of ``require.resolve``: a path, nothing loaded."""
    member = identifier.parent
    if member is None or member.type != "member_expression" or member.child_by_field_name("object") != identifier:
        return False
    prop = member.child_by_field_name("property")
    return prop is not None and _text(prop) == "resolve"


def _requires_maker(identifier: Node) -> bool:
    """``require`` as the callee of ``require('module')``/``require('node:module')``
    destructured to ``createRequire`` alone (``const { createRequire } = require('node:module')``)."""
    call = identifier.parent
    if call is None or call.type != "call_expression" or call.child_by_field_name("function") != identifier:
        return False
    return _imports_maker_only(call)


def _imports_maker_only(node: Node) -> bool:
    """Whether a load of ``module``/``node:module`` takes ``createRequire``
    alone, by its own name: ``import { createRequire } from 'node:module'`` or
    ``const { createRequire } = require('node:module')``."""
    if node.type == "import_statement":
        clause = next((c for c in node.named_children if c.type == "import_clause"), None)
        if clause is None or [c.type for c in clause.named_children] != ["named_imports"]:
            return False
        parts = [c for c in clause.named_children[0].named_children if c.type != "comment"]
        return bool(parts) and all(
            p.type == "import_specifier" and p.child_by_field_name("alias") is None
            and _text(p.child_by_field_name("name")) == "createRequire"
            for p in parts
        )
    if node.type == "call_expression":
        declarator = node.parent
        if declarator is None or declarator.type != "variable_declarator":
            return False
        pattern = declarator.child_by_field_name("name")
        if pattern is None or pattern.type != "object_pattern":
            return False
        parts = [c for c in pattern.named_children if c.type != "comment"]
        return bool(parts) and all(p.type == "shorthand_property_identifier_pattern" and _text(p) == "createRequire" for p in parts)
    return False


def _require_makers(root: Node) -> frozenset[str]:
    """The names a script binds a ``createRequire(…)`` function to, by a
    ``const`` declarator naming one identifier, when that name is bound
    nowhere else in the script."""
    if b"createRequire" not in root.text:  # root-text-ok: a containment test, no offsets
        return frozenset()
    found: list[str] = []
    for node in ts_syntax._walk(root):
        if node.type != "variable_declarator":
            continue
        name, value = node.child_by_field_name("name"), node.child_by_field_name("value")
        declaration = node.parent
        if name is None or value is None or name.type != "identifier" or declaration is None:
            continue
        if declaration.type != "lexical_declaration" or not any(c.type == "const" for c in declaration.children):
            continue
        while value.type in _TRANSPARENT and value.named_children:
            value = value.named_children[0]
        callee = value.child_by_field_name("function") if value.type == "call_expression" else None
        if callee is not None and callee.type == "identifier" and _text(callee) == "createRequire":
            found.append(_text(name))
    bound = [_text(b) for b in ts_syntax.binding_nodes(root)]
    return frozenset(n for n in found if found.count(n) == 1 and bound.count(n) == 1)


def _maker_use(identifier: Node, makers: frozenset[str]) -> bool:
    """``createRequire`` named by an import of it alone, or called with its
    function called at once (``createRequire(base)(x)``) or bound to a name
    of :func:`_require_makers` every other mention of which is a call of it
    or of its ``resolve``."""
    parent = identifier.parent
    if parent is not None and parent.type in ("import_specifier", "shorthand_property_identifier_pattern"):
        return True  # the binding itself; `_imports_maker_only` judges the load
    if identifier.type == "shorthand_property_identifier_pattern":
        return True
    if parent is None or parent.type != "call_expression" or parent.child_by_field_name("function") != identifier:
        return False
    above = _outer(parent).parent
    if above is not None and above.type == "call_expression" and above.child_by_field_name("function") == _outer(parent):
        return True
    if above is None or above.type != "variable_declarator":
        return False
    name = above.child_by_field_name("name")
    if name is None or name.type != "identifier" or _text(name) not in makers:
        return False
    root = identifier
    while root.parent is not None:
        root = root.parent
    for node in ts_syntax._walk(root):
        if node.type != "identifier" or node.child_count or _text(node) != _text(name) or node.id == name.id:
            continue
        if ts_table_reads.type_only(node):
            continue
        if not _calls_maker(node):
            return False
    return True


def _calls_maker(identifier: Node) -> bool:
    """A mention of a ``createRequire`` function as a callee, or as the
    object of a called ``.resolve``."""
    parent = identifier.parent
    if parent is None:
        return False
    if parent.type == "call_expression" and parent.child_by_field_name("function") == identifier:
        return True
    if parent.type == "member_expression" and parent.child_by_field_name("object") == identifier:
        prop = parent.child_by_field_name("property")
        call = parent.parent
        return (
            prop is not None and _text(prop) == "resolve" and call is not None
            and call.type == "call_expression" and call.child_by_field_name("function") == parent
        )
    return False


def _maker_call(node: Node, makers: frozenset[str]) -> bool:
    """Whether ``node`` calls a ``createRequire`` function: ``createRequire(b)(x)``
    or ``req(x)`` for ``req`` in ``makers``."""
    if node.type != "call_expression":
        return False
    function = node.child_by_field_name("function")
    while function is not None and function.type in _TRANSPARENT and function.named_children:
        function = function.named_children[0]
    if function is None:
        return False
    if function.type == "identifier":
        return _text(function) in makers
    if function.type == "call_expression":
        inner = function.child_by_field_name("function")
        return inner is not None and inner.type == "identifier" and _text(inner) == "createRequire"
    return False


def _load_call(node: Node, makers: frozenset[str] | None = None) -> bool:
    """Whether ``node`` is a load call whose result :func:`_unit_reason`
    follows: ``import(…)``, ``require(…)``, a runner's ``importActual``-like
    loader, or a call of a ``createRequire`` function. A mock call, and a
    mock factory's loader, are not: what they load is the mock's module."""
    if node.type != "call_expression":
        return False
    function = node.child_by_field_name("function")
    if function is not None and (function.type == "import" or _text(function) == "require"):
        return True
    if _mock_api(node) == "loader":
        return True
    if makers is None:
        root = node
        while root.parent is not None:
            root = root.parent
        makers = _require_makers(root)
    return _maker_call(node, makers)


def _synchronous(call: Node, makers: frozenset[str]) -> bool:
    """Whether a load call answers the module itself rather than a promise
    of it: ``require``, a ``createRequire`` function, ``requireActual``.
    Anything else (``import()``, ``importActual``, a mock factory's
    ``importOriginal``) may answer a promise."""
    function = call.child_by_field_name("function")
    while function is not None and function.type in _TRANSPARENT and function.named_children:
        function = function.named_children[0]
    if function is None or function.type == "import":
        return False
    if _text(function) == "require" or _maker_call(call, makers):
        return True
    if _mock_api(call) == "loader":
        if function.type == "member_expression":
            prop = function.child_by_field_name("property")
            method = _text(prop) if prop is not None else ""
        else:
            root = call
            while root.parent is not None:
                root = root.parent
            method = mock_bindings(root)[1].get(_text(function), "")
        return method.startswith("require")
    return False


#: Explicit extensions of files that are not scripts: a relative import of one
#: cannot name the table's module.
_ASSET_SUFFIXES = frozenset(
    {
        ".css", ".scss", ".sass", ".less", ".styl", ".svg", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".avif", ".ico",
        ".json", ".md", ".txt", ".woff", ".woff2", ".ttf", ".otf", ".eot", ".mp3", ".mp4", ".webm", ".wasm",
        ".html", ".yaml", ".yml", ".graphql", ".gql", ".csv",
    }
)


def _config_time_only(path: str, repo_dir: str) -> bool:
    """Whether ``path`` runs only while a runner or bundler reads its config:
    a runner config itself or a module its loads reach
    (``ts_driven_clients.config_closure``), that no other script of the
    checkout loads (a test, a helper, product code) and no runner config names
    as a setup file. Node loads it before any alias or plugin the config
    declares applies, so its own loads are packages, whatever a plugin does
    later (``import tailwind from '@tailwindcss/vite'`` in ``vite.config.ts``).
    A module a test also imports runs under the runner too, every alias and
    plugin applied, and is no such file."""
    from flag_cleanup import ts_driven_clients, wrapper_ts

    state = ts_driven_clients._state(repo_dir)
    kept = state.__dict__.get("table_config_time")
    if kept is None:
        state.refresh()
        starts = [p.resolve() for p in ts_driven_clients._runner_configs(repo_dir) if p.suffix in _SCRIPT_SUFFIXES]
        reached, _unknown = ts_driven_clients.config_closure(repo_dir, starts)
        configs = frozenset(starts) | frozenset(reached)
        loaded: set[Path] = set()
        #: Scripts that may load what this cannot name (`tsImport`, `jiti`,
        #: `createRequire`, a computed `import()`, a mock loader of a
        #: computed specifier): any file they could reach.
        anything: list[str] = []
        for listed in state.listing:
            if not listed.endswith(_SCRIPT_SUFFIXES) or Path(listed).resolve() in configs:
                continue
            text = state.texts.get(listed)
            file = state.files.file(listed, text) if text is not None else None
            if file is None:
                anything.append(listed)
                continue
            specs, unknown = ts_driven_clients._known_loads(file.root)
            specs = list(specs)
            # A runner's loads by specifier (`vi.importActual('../build/x')`,
            # `vi.mock(…)`): a load of that file too.
            for node in ts_syntax._walk(file.root):
                if node.type == "call_expression" and _mock_api(node) is not None:
                    args = _arguments(node)
                    spec = mock_specifier(args[0]) if args else None
                    if spec is None:
                        unknown = True
                    else:
                        specs.append(spec)
            if unknown:
                anything.append(listed)
            for spec in specs:
                target = ts_driven_clients._resolve(listed, spec, repo_dir)
                if target is None and spec.startswith((".", "/")):
                    base = Path(listed).parent / spec
                    target = next((str(c) for c in (base, *(Path(str(base) + x) for x in _SCRIPT_SUFFIXES)) if c.is_file()), None)
                if target is not None:
                    loaded.add(Path(target).resolve())
        setups = wrapper_ts.setup_files(repo_dir)
        merged = _setup_tails(configs)
        setups = None if setups is None or merged is None else setups | merged
        kept = state.__dict__["table_config_time"] = (configs, frozenset(loaded), setups, tuple(anything))
    configs, loaded, setups, anything = kept
    resolved = Path(path).resolve()
    if resolved not in configs or resolved in loaded or setups is None:
        return False
    from flag_cleanup.ts_exported_props import _Packages

    packages = state.__dict__.setdefault("table_config_packages", _Packages(repo_dir))
    if any(packages.may_load(loader, str(resolved)) for loader in anything):
        return False  # a load this cannot name may be of it
    relative = resolved.as_posix()
    return not any(relative.endswith("/" + tail) or relative.rsplit(".", 1)[0].endswith("/" + tail) for tail in setups)


def _setup_tails(configs) -> frozenset[str] | None:
    """The setup files (``setupFiles``, ``globalSetup``…) every script of the
    config closure names, as :func:`wrapper_ts.setup_files` spells them: a
    helper a config merges (``mergeConfig(base, shared)``) may name them, and
    ``setup_files`` reads only files named like a runner config. ``None`` when
    one names them with a value this cannot read."""
    import re as _re

    from flag_cleanup import wrapper_ts

    tails: set[str] = set()
    for config in sorted(configs):
        try:
            text = Path(config).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return None
        for option in wrapper_ts._SETUP_OPTION.finditer(text):
            value = wrapper_ts._SETUP_VALUE.match(text, option.end())
            if value is None:
                return None
            for literal in _re.finditer(wrapper_ts._STRING, value.group(1)):
                spec = literal.group(0)[1:-1].replace("\\", "/")
                spec = _re.sub(r"^(<rootDir>/|\./)+", "", spec).strip("/")
                spec = _re.sub(r"^(\.\./)+", "", spec)
                if spec:
                    tails.add(spec)
    return frozenset(tails)


def _alias_files(
    spec: str, aliases: tuple, carrying: dict[str, set[str]], built: "_BuiltPaths | None" = None,
) -> list[str] | None:
    """The files every runner or bundler alias entry matching ``spec`` maps it
    to (``[]`` when none matches), or ``None`` when one cannot be told apart
    from the table's modules: a target this cannot read, or one naming a
    path that is, or holds, a module carrying the table.

    A readable target that names nothing listed (a package's ``dist/``, built
    before the tests run) is made from the checkout's own sources, which are
    read as units, so it adds no file here unless its path could be one.
    With ``built``, it could also be one wherever a carrying module's build
    may put it (:class:`_BuiltPaths`): inside that module's package."""
    from flag_cleanup import ts_driven_clients

    entries, listing = aliases
    if entries is None:
        return None
    found: list[str] = []
    for alias in entries:
        edges = ts_driven_clients._edges(alias, spec, listing)
        if edges == []:
            continue
        if edges is not None:
            found += [_real(e) for e in edges]
            continue
        value = ts_driven_clients._mapped(alias, spec)
        if not isinstance(value, str):
            return None
        base = alias.config.parent
        value = value.replace("<rootDir>", str(base))
        paths = [Path(value)] if Path(value).is_absolute() else []
        paths.append(base / value.lstrip("/"))
        for path in paths:
            named = _real(str(path))
            for module in carrying:
                if module == named or module.startswith(named.rstrip(os.sep) + os.sep) or Path(module).with_suffix("") == Path(named).with_suffix(""):
                    return None
            if built is not None and not built.elsewhere(str(path)):
                return None
    return found


def _alias_state(repo_dir: str) -> tuple:
    """``(every runner/bundler alias entry or None, the script listing)``."""
    from flag_cleanup import ts_driven_clients

    entries = ts_driven_clients.every_alias(repo_dir)
    state = ts_driven_clients._state(repo_dir)
    state.refresh()
    return entries, state.listing


def _provably_elsewhere(
    path: str, spec: str, repo_dir: str, carrying: dict[str, set[str]] | None = None, *,
    aliases: tuple | None = None, built: "_BuiltPaths | None" = None,
) -> bool:
    """A specifier that resolves to no file is harmless only when it provably names no module of the table.

    A relative path the resolver cannot map holds (a React Native ``.ios`` file,
    a directory ``package.json`` ``main`` and the like), unless it names a file
    with an explicit non-script extension, or (``built``) a path no build of a
    carrying module's package can hold, which no alias entry matches. A bare
    name must hold no ``..`` segment, be unaliasable by any config this reads,
    and be declared with a version in a ``package.json`` above the reader, or
    else be no package of the checkout and linked by no manifest in it
    (``package_outside(third_party=True)``). Which package holds the reader
    proves nothing: an undeclared name can reach a hoisted workspace package.
    """
    if spec.startswith((".", "/")):
        if Path(spec.split("?", 1)[0]).suffix.lower() in _ASSET_SUFFIXES:
            return True
        if built is None or not spec.startswith(("./", "../")) or "?" in spec or "#" in spec:
            return False
        if _alias_files(spec, aliases if aliases is not None else _alias_state(repo_dir), carrying or {}, built) != []:
            return False  # an alias entry matches it: it names what that maps to
        return built.elsewhere(os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(path)), spec)))
    from flag_cleanup import ts_driven_clients

    # Every alias entry of every runner or bundler config of the checkout is
    # applied, whatever project it is for: one that maps this name to code
    # this cannot read, or to a module that carries the table, holds. Then
    # the name must be a package the precise scan finds no other config
    # aliasing, declared by a version above the reader.
    files = _alias_files(spec, aliases if aliases is not None else _alias_state(repo_dir), carrying or {}, built)
    if files is None or any(f in (carrying or {}) for f in files):
        return False
    aliases_apply = not _config_time_only(path, repo_dir)
    if cross_file_ts.package_outside(path, spec, repo_dir, declared_only=True, runner_scoped=True, aliases_apply=aliases_apply):
        return True
    # Undeclared, but a name no package of the checkout has and no manifest
    # links: it can only be installed from the registry.
    if cross_file_ts.package_outside(path, spec, repo_dir, third_party=True, runner_scoped=True, aliases_apply=aliases_apply):
        return True
    # `path`, `fs`: Node's own, unless a compiler config reads the name as a file.
    from flag_cleanup import wrapper_ts

    return spec in wrapper_ts._NODE_BUILTINS and cross_file_ts.names_package(path, spec, repo_dir, every_reading=True)


#: Test-runner calls that replace a module (``vi.mock(spec, factory)``) or
#: load its real or automocked exports (``vi.importActual(spec)``): each takes
#: the specifier first, and the second kind loads the module like ``require``.
_MOCK_CALLS = frozenset({"mock", "doMock", "unstable_mockModule", "setMock", "module"})
_ACTUAL_LOADERS = frozenset({"importActual", "importMock", "requireActual", "requireMock", "createMockFromModule"})
_MOCK_OBJECTS = frozenset({"vi", "jest"})


def _arguments(call: Node) -> list[Node]:
    arguments = call.child_by_field_name("arguments")
    return [c for c in arguments.named_children if c.type != "comment"] if arguments is not None else []


def _mock_api(node: Node) -> str | None:
    """``"mock"`` for ``vi.mock``-like calls (Bun's and Node's
    ``mock.module`` too), ``"loader"`` for ``vi.importActual``-like ones,
    through any name the file binds a runner's mock object or one of its
    methods to (:func:`mock_bindings`)."""
    if node.type != "call_expression":
        return None
    function = node.child_by_field_name("function")
    while function is not None and function.type in _TRANSPARENT and function.named_children:
        function = function.named_children[0]
    if function is None:
        return None
    root = node
    while root.parent is not None:
        root = root.parent
    objects, functions = mock_bindings(root)
    if function.type == "identifier":
        name = functions.get(_text(function))  # `const { mock } = vi; mock('./m')`
    elif function.type == "member_expression":
        owner, prop = function.child_by_field_name("object"), function.child_by_field_name("property")
        if owner is None or prop is None:
            return None
        if owner.type == "member_expression":
            # `vt.vi.mock(…)` through `import * as vt from 'vitest'`
            inner, tail = owner.child_by_field_name("object"), owner.child_by_field_name("property")
            if inner is None or tail is None or inner.type != "identifier" or _text(inner) not in objects:
                return None
            if _text(tail) not in ("vi", "vitest", "jest", "mock"):
                return None
        elif owner.type != "identifier" or _text(owner) not in objects:
            return None
        name = _text(prop)
    else:
        return None
    if name is None:
        return None
    return "mock" if name in _MOCK_CALLS else "loader" if name in _ACTUAL_LOADERS else None


def mock_objects(root: Node) -> frozenset[str]:
    """The names a module binds a runner's mock object to (:func:`mock_bindings`)."""
    return mock_bindings(root)[0]


_BINDINGS_KEPT: dict[tuple[int, int, int], tuple[frozenset[str], dict[str, str]]] = {}


def mock_bindings(root: Node) -> tuple[frozenset[str], dict[str, str]]:
    """See :func:`_mock_bindings`; kept per tree (by its text, so a reused
    node address never answers for another file)."""
    key = (root.id, root.end_byte, hash(source_bytes.of(root)))
    found = _BINDINGS_KEPT.get(key)
    if found is None:
        if len(_BINDINGS_KEPT) > 512:
            _BINDINGS_KEPT.clear()
        found = _BINDINGS_KEPT[key] = _mock_bindings(root)
    return found


def _mock_bindings(root: Node) -> tuple[frozenset[str], dict[str, str]]:
    """``(objects, functions)``: the names a module's mock calls can go
    through. Objects: ``vi``, ``jest`` and ``vitest`` as globals, a runner's
    mock object imported under any name (``import { vi as v } from 'vitest'``,
    ``import { mock } from 'bun:test'``, ``import * as vt from 'vitest'``), and
    an alias of one anywhere in the file (``const v = vi``, in a ``describe``
    too). Functions: a method taken off one (``const { mock, importActual: ia }
    = vi``), by its local name. The runners' table
    (``ts_driven_clients._RUNNER_MODULES``) says what each package exports."""
    from flag_cleanup import ts_driven_clients

    objects = set(ts_driven_clients._RUNNER_GLOBALS)
    functions: dict[str, str] = {}
    for statement in root.named_children:
        if statement.type != "import_statement":
            continue
        runner = ts_driven_clients._RUNNER_MODULES.get(_string_value(statement.child_by_field_name("source")) or "")
        if runner is None:
            continue
        for part in ts_syntax._walk(statement):
            if part.type == "import_specifier":
                name, alias = part.child_by_field_name("name"), part.child_by_field_name("alias")
                if name is not None and _text(name) in runner:
                    objects.add(_text(alias or name))
            elif part.type == "namespace_import" or (part.type == "identifier" and part.parent is not None and part.parent.type == "import_clause"):
                ident = part if part.type == "identifier" else next((c for c in part.named_children if c.type == "identifier"), None)
                if ident is not None:
                    objects.add(_text(ident))
    declarators = [n for n in ts_syntax._walk(root) if n.type == "variable_declarator"]
    grew = True
    while grew:
        grew = False
        for declarator in declarators:
            name, value = declarator.child_by_field_name("name"), declarator.child_by_field_name("value")
            while value is not None and value.type in _TRANSPARENT and value.named_children:
                value = value.named_children[0]
            if name is None or value is None or value.type != "identifier" or _text(value) not in objects:
                continue
            if name.type == "identifier" and _text(name) not in objects:
                objects.add(_text(name))
                grew = True
            elif name.type == "object_pattern":
                for entry in name.named_children:
                    if entry.type == "shorthand_property_identifier_pattern":
                        local, method = _text(entry), _text(entry)
                    elif entry.type == "pair_pattern":
                        label, bound = entry.child_by_field_name("key"), entry.child_by_field_name("value")
                        if label is None or bound is None or bound.type != "identifier":
                            continue
                        local, method = _text(bound), _text(label)
                    else:
                        continue
                    if functions.get(local) != method:
                        functions[local] = method
                        grew = True
    return frozenset(objects), functions


def mock_specifier(first: Node) -> str | None:
    """A mock call's specifier: a plain string, or the one ``import('…')``
    spells (``vi.mock(import('./m'), …)``, which Vitest reads as the path)."""
    if first.type == "call_expression":
        function = first.child_by_field_name("function")
        args = _arguments(first)
        if function is not None and function.type == "import" and len(args) == 1:
            return _string_value(args[0])
        return None
    return _string_value(first)


def _mock_target(call: Node) -> bool:
    """Whether an ``import(…)`` call is the first argument of a mock call."""
    arguments = call.parent
    owner = arguments.parent if arguments is not None and arguments.type == "arguments" else None
    return owner is not None and _mock_api(owner) is not None and _arguments(owner)[:1] == [call]


def _factory(call: Node) -> Node | None:
    """The module factory of a ``vi.mock(spec, factory)`` call, when it is written inline."""
    args = _arguments(call)
    if _mock_api(call) == "mock" and len(args) >= 2 and args[1].type in ("arrow_function", "function_expression"):
        return args[1]
    return None


def _factory_loader(factory: Node) -> str | None:
    """The name of a factory's first parameter: Vitest hands it the module's
    real loader (``importOriginal``)."""
    single = factory.child_by_field_name("parameter")
    if single is not None:
        return _text(single) if single.type == "identifier" else None
    parameters = factory.child_by_field_name("parameters")
    first = next((c for c in parameters.named_children if c.type != "comment"), None) if parameters is not None else None
    if first is None:
        return None
    pattern = first.child_by_field_name("pattern") if first.type in ("required_parameter", "optional_parameter") else first
    return _text(pattern) if pattern is not None and pattern.type == "identifier" else None


def _callee(call: Node) -> Node | None:
    """A call's callee, past the ``await`` the grammar binds to it (``await f<T>()``)."""
    function = call.child_by_field_name("function")
    while function is not None and function.type in ("await_expression", *_TRANSPARENT) and function.named_children:
        function = function.named_children[-1] if function.type == "await_expression" else function.named_children[0]
    return function


def _loader_calls(factory: Node, loader: str) -> list[Node]:
    """The calls of the factory's loader parameter inside it."""
    return [
        n for n in ts_syntax._walk(factory)
        if n.type == "call_expression" and (c := _callee(n)) is not None and c.type == "identifier" and _text(c) == loader
    ]


def _returned_objects(factory: Node) -> list[Node]:
    """The object literals a module factory returns: its expression body, or a
    ``return`` of its own (not of a function nested in it)."""
    body = factory.child_by_field_name("body")
    if body is None:
        return []
    if body.type != "statement_block":
        inner = body
        while inner.type in _TRANSPARENT and inner.named_children:
            inner = inner.named_children[0]
        return [inner] if inner.type == "object" else []
    found: list[Node] = []
    for node in ts_syntax._walk(body):
        if node.type != "return_statement":
            continue
        owner = node.parent
        while owner is not None and owner.type not in ("arrow_function", "function_expression", "function_declaration", "method_definition", "generator_function", "generator_function_declaration"):
            owner = owner.parent
        if owner is None or owner.id != factory.id:
            continue
        value = next((c for c in node.named_children if c.type != "comment"), None)
        while value is not None and value.type in _TRANSPARENT and value.named_children:
            value = value.named_children[0]
        if value is not None and value.type == "object":
            found.append(value)
    return found


def _specs(unit: _Unit) -> Iterator[tuple[Node, str | _Unreadable]]:
    """Every module specifier of the unit, with its node: the static ones
    (``import``, ``export … from``, ``import x = require``) and the first
    argument of each ``require(…)`` / ``import(…)``. One that is not a plain
    string is :data:`UNREADABLE`, never skipped. A call of a
    ``createRequire`` function (:func:`_require_makers`) resolves from a base
    of its own, so only a specifier naming a package is read; any other is
    :data:`UNREADABLE`."""
    makers = _require_makers(unit.root)
    for node in ts_syntax._walk(unit.root):
        if node.type in ("import_statement", "export_statement"):
            source = node.child_by_field_name("source")
            if source is not None:
                spec = _string_value(source)
                yield node, UNREADABLE if spec is None else spec
            for child in node.named_children:
                if child.type == "import_require_clause":
                    for part in child.named_children:
                        if part.type == "string":
                            value = _string_value(part)
                            yield node, UNREADABLE if value is None else value
        elif node.type == "call_expression":
            function = node.child_by_field_name("function")
            arguments = node.child_by_field_name("arguments")
            if ts_table_reads.type_only(node):
                continue  # `typeof import('./m')`: a type, erased
            if function is not None and (_text(function) == "require" or function.type == "import") and arguments is not None:
                first = next((c for c in arguments.named_children if c.type != "comment"), None)
                if first is None:
                    continue  # `require()` loads nothing
                if _mock_target(node):
                    continue  # `vi.mock(import('./m'), …)`: the mock's specifier, read with the mock
                value = _string_value(first)
                yield node, UNREADABLE if value is None else value
            elif _maker_call(node, makers):
                first = _arguments(node)[0] if _arguments(node) else None
                if first is None:
                    continue
                value = _string_value(first)
                yield node, UNREADABLE if value is None or value.startswith((".", "/")) else value
            elif _mock_api(node) is not None:
                first = _arguments(node)[0] if _arguments(node) else None
                if first is None:
                    continue
                value = mock_specifier(first)
                yield node, UNREADABLE if value is None else value
                factory = _factory(node)
                loader = _factory_loader(factory) if factory is not None else None
                if loader is not None:
                    for call in _loader_calls(factory, loader):
                        yield call, UNREADABLE if value is None else value


def _bind_import(
    node: Node, unit: _Unit, wanted: set[str], module: str | None, namespaces: dict[str, set[str]],
    locals_: set[str], binders: set[int], dual: dict[str, set[str]] | None = None,
) -> str | None:
    """Bind what an import statement of a carrying module (``module``;
    ``None``: any module) hands over, or say why that cannot be followed.
    A default that may be either the table or the whole module goes to
    ``dual``."""
    whole = _namespace_names(wanted, module)
    escaped = _escaped_name_in(node)
    if escaped is not None:
        return f"an import of the module in {unit.path} names `{_text(escaped)}` with an escape"
    if _string_names(node):
        return f"an import of the module in {unit.path} names an export by a string"
    for clause in node.named_children:
        if clause.type == "import_require_clause":
            ident = next((c for c in clause.named_children if c.type == "identifier"), None)
            if ident is not None:
                namespaces[_text(ident)] = whole
                binders.add(ident.id)
            continue
        if clause.type != "import_clause":
            continue
        for item in clause.named_children:
            if item.type == "identifier":
                # A default import: the table only if the module hands it
                # on as `default`, or the whole module where it may be
                # CommonJS (interop's default is `module.exports`).
                if _both_defaults(wanted, whole):
                    why = _dual(_text(item), whole, dual, unit)
                    if why is not None:
                        return why
                    binders.add(item.id)
                elif "default" in wanted:
                    locals_.add(_text(item))
                    binders.add(item.id)
                elif _DEFAULT_IS_MODULE in whole:
                    namespaces[_text(item)] = whole
                    binders.add(item.id)
                continue
            if item.type not in ("namespace_import", "named_imports"):
                return f"an import clause in {unit.path} that is not understood"
            if item.type == "namespace_import":
                ident = next((c for c in item.named_children if c.type == "identifier"), None)
                if ident is not None:
                    namespaces[_text(ident)] = whole
                    binders.add(ident.id)
            elif item.type == "named_imports":
                for part in item.named_children:
                    if part.type != "import_specifier":
                        continue
                    inner, alias = part.child_by_field_name("name"), part.child_by_field_name("alias")
                    if inner is None:
                        continue
                    local = alias or inner
                    if _text(inner) == "default" and _both_defaults(wanted, whole):
                        why = _dual(_text(local), whole, dual, unit)
                        if why is not None:
                            return why
                    elif _text(inner) in wanted:
                        locals_.add(_text(local))
                    elif _text(inner) == "default" and _DEFAULT_IS_MODULE in whole:
                        namespaces[_text(local)] = whole  # `{ default as d }`: the whole module
                    else:
                        continue
                    binders.add(local.id)
                    binders.add(inner.id)
    return None


def _unknown_module(
    node: Node, unit: _Unit, spec: str, every_name: set[str], returns: dict[int, str],
    namespaces: dict[str, set[str]], loaded: dict[str, str], locals_: set[str], binders: set[int],
    dual: dict[str, set[str]] | None = None,
) -> str | None:
    """Bind what a load of ``spec``, which nothing resolves and nothing proves
    external, hands over, read as a load of any module carrying the table, or
    say why that cannot be followed. ``every_name`` is every name a module
    carries the table under.

    A replacement (``vi.mock(spec, …)``) loads nothing; its factory's loads
    are yielded apart. A re-export holds when it may hand the table on: all of
    the module (``export *``), a name the table is carried under, or a default
    that may be the whole module; and so does one naming an export by a string
    or with an escape, which no name can be compared with. The fixpoint never
    carried it on, so no importer of this file is read for it."""
    if _mock_api(node) == "mock":
        return None
    if node.type == "call_expression":
        return _load_result(node, unit, every_name, None, returns, namespaces, loaded, locals_, binders, dual)
    if node.type == "import_statement":
        return _bind_import(node, unit, every_name, None, namespaces, locals_, binders, dual)
    escaped = _escaped_name_in(node)
    if escaped is not None:
        return f"a re-export of `{spec}` in {unit.path}, which cannot be resolved, names `{_text(escaped)}` with an escape"
    if _string_names(node):
        return f"a re-export of `{spec}` in {unit.path}, which cannot be resolved, names an export by a string"
    form = _export_form(node)
    whole = _namespace_names(every_name, None)
    if form is None or any(
        imported == "*" or imported in every_name or (imported == "default" and _DEFAULT_IS_MODULE in whole)
        for imported, _ in form[1]
    ):
        return f"`{spec}` in {unit.path} cannot be resolved and is not provably an external package"
    return None


def _table_use(keys):
    """The default test of a use of a table: a literal read, or one by a key ``keys`` proves."""

    def use(unit: _Unit, outer: Node, holder: Node) -> bool:
        constants = ts_table_reads.string_constants(unit.root)
        if _literal_use(outer, holder, constants):
            # A read of the removed flag's own entry is no read this run folds.
            return keys is None or keys.spelled(_literal_key(outer, holder, constants)) is None
        if keys is None or holder.type != "subscript_expression" or holder.child_by_field_name("object") != outer:
            return False
        return keys.key(unit.path, unit.root, holder.child_by_field_name("index"), unit.whole) is None

    return use


def _unit_reason(
    unit: _Unit, repo_dir: str, resolve, carrying: dict[str, set[str]], stems: set[str], declaring: str, use=None,
    aliases: tuple | None = None, built: "_BuiltPaths | None" = None,
) -> str | None:
    """Why this unit's use of the table is not provably literal, else ``None``."""
    locals_: set[str] = set()
    namespaces: dict[str, set[str]] = {}
    #: The module each namespace name was loaded from.
    loaded: dict[str, str] = {}
    binders: set[int] = set()
    #: The objects a mock factory of a carrying module returns, by node id:
    #: the module that mock replaces.
    returns: dict[int, str] = {}
    #: Defaults of a module nothing resolves that may be the table or the
    #: whole module: each use must pass both readings.
    dual: dict[str, set[str]] = {}
    makers = _require_makers(unit.root)
    #: Every name a module carries the table under: what a load of a module
    #: this cannot read may hand over.
    every_name = set().union(*carrying.values()) if carrying else set()
    for node, spec in _specs(unit):
        if spec is UNREADABLE:
            if not _load_call(node, makers):
                return f"{_UNREADABLE_REASON} in {unit.path}"
            if built is not None and built.elsewhere(_anchored_path(node, unit)):
                continue  # a path built from the file's own directory, to no module of the table
            # Any module, the table's from another package too: read its
            # result as each carrying module's namespace.
            why = _load_result(node, unit, every_name, None, returns, namespaces, loaded, locals_, binders, dual)
            if why is not None:
                return why
            continue
        module = resolve(unit.path, spec)
        if module is None and aliases is not None and aliases[0] is not None and not spec.startswith((".", "/")):
            # A runner or bundler alias (`'@': resolve(__dirname, './src')`)
            # maps the name to files: the load is of those. One that is a
            # module carrying the table makes this an importer; several of
            # which one carries cannot be told apart.
            files = _alias_files(spec, aliases, carrying, built)
            mapped = files or []
            unknown = files is None
            if mapped and not unknown:
                hits = {m for m in mapped if m in carrying}
                if not hits:
                    continue  # loads files that do not carry the table
                if len(set(mapped)) != 1 or node.type == "export_statement":
                    # Several files, or a re-export the fixpoint (which follows
                    # the resolver only) never carried on.
                    return f"`{spec}` in {unit.path} is aliased to a module carrying the table in a way this does not follow"
                module = mapped[0]
        if module is None:
            # A specifier nothing resolves, wherever it stands: Node, a hoisted
            # install, an alias or a `paths` entry of a config this cannot read
            # may still send it to the table.
            if _provably_elsewhere(unit.path, spec, repo_dir, carrying, aliases=aliases, built=built):
                continue
            # So it is read as a load of every module carrying the table, as a
            # load this cannot read is: what it binds is followed, and holds
            # unless it is no name the table is carried under or is read by
            # literals.
            why = _unknown_module(node, unit, spec, every_name, returns, namespaces, loaded, locals_, binders, dual)
            if why is not None:
                return why
            continue
        if module not in carrying:
            continue
        wanted = carrying[module]
        if _mock_api(node) == "mock":
            # The replacement's consumers import the module by name and are
            # read as importers; its factory's own loads are yielded apart.
            factory = _factory(node)
            for returned in _returned_objects(factory) if factory is not None else ():
                returns[returned.id] = module
            continue
        if node.type == "call_expression":
            why = _load_result(node, unit, wanted, module, returns, namespaces, loaded, locals_, binders)
            if why is not None:
                return why
            continue
        if node.type != "import_statement":
            continue  # a re-export: followed by the fixpoint
        why = _bind_import(node, unit, wanted, module, namespaces, locals_, binders)
        if why is not None:
            return why
    if not locals_ and not namespaces and not dual:
        return None
    escaped = _escaped_name_in(unit.root)
    if escaped is not None:
        # `\u0066lags` is `flags`: no comparison of names below can follow it.
        return f"`{_text(escaped)}` in {unit.path} is a name spelled with an escape"
    for node in ts_syntax._walk(unit.root):
        if node.type == "with_statement":
            return f"`with` in {unit.path}"
        if node.type == "identifier" and node.child_count == 0 and _text(node) in ("eval", "Function"):
            return f"`eval` or `Function` in {unit.path}"
    every = locals_ | set(namespaces) | set(dual)
    pattern = re.compile("(?<![\\w$])(?:" + "|".join(re.escape(n) for n in sorted(every, key=len, reverse=True)) + ")(?![\\w$])")
    source = unit.text
    matches = {len(source[: m.start()].encode("utf-8")) for m in pattern.finditer(source)}
    handed_on = carrying.get(_real(unit.path), set())

    def reading(locals_here: set[str], namespaces_here: dict[str, set[str]]) -> set[int]:
        found = _explained(unit, locals_here, namespaces_here, binders, handed_on, loaded, returns, use or _table_use(None))
        return found | _rendered(unit, pattern, set(namespaces_here) - locals_here)

    # A default that may be the table or the whole module: a mention of it is
    # explained only when it is under both readings.
    explained = reading(locals_ | set(dual), namespaces)
    if dual:
        explained &= reading(locals_, {**namespaces, **dual})
    from flag_cleanup import ts_table_keys

    # Comments and string text: no binding is referenced from either (`eval`
    # is refused above); a lookup by a string goes through an identifier.
    # Not in a block that may be JSX read as TypeScript, nor in MDX ESM that
    # may run on into prose: there that text may be markup.
    if _jsx_unread(unit):
        ranges = []
    elif unit.doubtful:
        ranges = _specifier_ranges(unit)
    else:
        ranges = (
            _specifier_ranges(unit) + ts_table_reads.comment_ranges(unit.root, unit.shift)
            + ts_table_keys.string_ranges(unit.root, unit.shift)
        )
    if {m for m in matches - explained if not any(a <= m < b for a, b in ranges)}:
        return f"the table is read in {unit.path} in a way that cannot be followed"
    return None


def _rendered(unit: _Unit, pattern: re.Pattern, names: set[str]) -> set[int]:
    """Byte offsets of a component's markup tags naming a namespace
    (``<Default {...props}>``, ``</Default>``): a render, which calls the
    module itself and reads none of its members (see :func:`_explained`).

    Only at a real tag position (:func:`_markup_tags`): in the markup, outside
    every script block of the file (a sibling block shares the scope and is
    code), outside an expression (``{…}``) and a quoted attribute. And, as a
    rule that holds whatever the scan got wrong, the name must be followed by
    ``>``, ``/>``, or whitespace and then an attribute name, ``{``, ``/>`` or
    ``>``: in an expression none of these reads a member (``/`` alone could
    open a comment, so it never counts)."""
    if unit.whole or not names:
        return set()
    source = unit.text
    regions = _code_regions(unit.path, source)
    if regions is None:
        return set()
    tags = _markup_tags(source, [(tag, end) for tag, _start, end in regions])
    found: set[int] = set()
    for match in pattern.finditer(source):
        if match.group(0) not in names:
            continue
        at = match.start()
        opener = at - 1 if source[at - 1 : at] == "<" else at - 2 if source[at - 2 : at] == "</" else None
        if opener is None or opener not in tags:
            continue
        rest = source[match.end() :]
        if not (rest[:1].isspace() or rest.startswith((">", "/>"))):
            continue
        after = rest.lstrip()
        if not (after.startswith(("/>", ">", "{")) or after[:1] in ("_", ":", "@", "#") or after[:1].isalpha()):
            continue
        found.add(len(source[:at].encode("utf-8")))
    return found


def _markup_tags(source: str, code: list[tuple[int, int]]) -> set[int]:
    """Offsets (characters) of each ``<`` that opens a tag in a component's
    markup: outside the code spans, comments, expressions (``{…}``, strings
    in them skipped) and the inside of another tag (quoted attributes and
    ``{…}`` there skipped; HTML quotes have no escapes), and the content of a
    ``<style>``. A ``<`` in an expression is never one, and the scan stops at
    a backtick or a ``/`` in one (a template, comment or regex may hold any
    of these), so nothing after either is a tag."""
    tags: set[int] = set()
    spans = sorted(code)
    i, n = 0, len(source)

    def skip_code(i: int) -> int:
        for begin, end in spans:
            if begin <= i < end:
                return end
        return i

    def skip_string(i: int, escapes: bool = True) -> int:
        quote = source[i]
        i += 1
        while i < n and source[i] != quote:
            i += 2 if escapes and source[i] == "\\" else 1
        return i + 1

    def skip_braces(i: int) -> int | None:
        depth = 0
        while i < n:
            ch = source[i]
            if ch in "`/":
                return None  # a template, comment or regex: anything may follow
            if ch in "'\"":
                i = skip_string(i)
                continue
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    return i + 1
            i += 1
        return None

    while i < n:
        j = skip_code(i)
        if j != i:
            i = j
            continue
        ch = source[i]
        if source.startswith("<!--", i):
            close = source.find("-->", i + 4)
            if close < 0:
                break
            i = close + 3
            continue
        if ch == "{":
            after = skip_braces(i)
            if after is None:
                break
            i = after
            continue
        if ch == "<" and i + 1 < n and (source[i + 1].isalpha() or source[i + 1] == "/"):
            tags.add(i)
            style = source[i + 1 : i + 6].lower() == "style" and not (source[i + 6 : i + 7].isalnum() or source[i + 6 : i + 7] == "-")
            i += 1
            while i < n and source[i] != ">":
                if skip_code(i) != i:
                    break
                if source[i] in "'\"":
                    i = skip_string(i, escapes=False)
                elif source[i] == "{":
                    after = skip_braces(i)
                    if after is None:
                        return tags
                    i = after
                else:
                    i += 1
            if style:
                # CSS is no markup: its quotes and braces mean nothing here.
                close = source.lower().find("</style", i)
                if close < 0:
                    break
                i = close
            continue
        i += 1
    return tags


class _BuiltPaths:
    """Whether an absolute path a load builds (:func:`_anchored_path`) can be
    a module carrying the table: a script the units hold is one only when it
    carries; anything else there (build output, a file nothing lists, nothing
    at all) only inside the package of a carrying module, whose build may
    hold it."""

    def __init__(self, carrying: dict[str, set[str]], packages, units: frozenset[str]) -> None:
        self.carrying, self.packages, self.units = carrying, packages, units
        self._homes: list[Path | None] | None = None

    def elsewhere(self, path: str | None) -> bool:
        if path is None:
            return False
        base = Path(path)
        candidates = [base, *(Path(str(base) + x) for x in _SCRIPT_SUFFIXES), *(base / f"index{x}" for x in _SCRIPT_SUFFIXES)]
        for candidate in candidates:
            try:
                if not candidate.is_file():
                    continue
            except OSError:
                return False
            real = _real(str(candidate))
            if real in self.units:
                return real not in self.carrying
            break  # not a unit: read as what a build put there
        if self._homes is None:
            self._homes = [self.packages.owner(m) for m in self.carrying]
        resolved = Path(os.path.realpath(path))
        return all(home is not None and not resolved.is_relative_to(home) for home in self._homes)


#: Path functions by module, for :func:`_anchored_path`.
_PATH_MODULES = {"path": ("resolve", "join"), "node:path": ("resolve", "join"), "url": ("pathToFileURL",), "node:url": ("pathToFileURL",)}


def _path_imports(root: Node) -> tuple[dict[str, str], set[str]]:
    """``({local name: path function}, {names of a whole path module})`` a
    script imports from ``path``/``url`` (named imports by their own name,
    a default or namespace import of ``path``)."""
    named: dict[str, str] = {}
    modules: set[str] = set()
    for node in root.named_children:
        if node.type != "import_statement":
            continue
        source = _string_value(node.child_by_field_name("source"))
        if source not in _PATH_MODULES:
            continue
        for part in ts_syntax._walk(node):
            if part.type == "import_specifier":
                name, alias = part.child_by_field_name("name"), part.child_by_field_name("alias")
                if name is not None and alias is None and _text(name) in _PATH_MODULES[source]:
                    named[_text(name)] = _text(name)
            elif part.type in ("import_clause", "namespace_import") and source in ("path", "node:path"):
                ident = next((c for c in part.named_children if c.type == "identifier"), None)
                if ident is not None:
                    modules.add(_text(ident))
    bound = [_text(b) for b in ts_syntax.binding_nodes(root)]
    return {k: v for k, v in named.items() if bound.count(k) == 1}, {m for m in modules if bound.count(m) == 1}


def _anchored_path(call: Node, unit: _Unit) -> str | None:
    """The absolute path a load call's computed specifier builds from the
    file's own directory, or ``None``: ``path.resolve``/``join`` of
    ``__dirname``, ``import.meta.dirname``, strings and top-level ``const``
    names bound to those, optionally through ``pathToFileURL(…).href``. A
    path relative to the working directory (``resolve('x')``) is ``None``, as
    is one built from a ``__dirname`` or ``import.meta.dirname`` that may not
    be the file's own (:func:`_own_directory`)."""
    arguments = call.child_by_field_name("arguments")
    first = next((a for a in (arguments.named_children if arguments is not None else []) if a.type != "comment"), None)
    if first is None or unit.shift or not unit.whole:
        return None
    named, modules = _path_imports(unit.root)
    here = os.path.dirname(os.path.abspath(unit.path))
    own = _own_directory(unit.root)

    def value(node: Node | None, depth: int) -> str | None:
        if node is None or depth > 8:
            return None
        while node.type in _TRANSPARENT and node.named_children:
            node = node.named_children[0]
        literal = _string_value(node)
        if literal is not None:
            return literal
        text = _text(node)
        if text in ("__dirname", "import.meta.dirname"):
            return here if text in own else None
        if node.type == "identifier":
            from flag_cleanup.ts_driven_clients import _top_const

            bound = _top_const(node)
            return value(bound, depth + 1) if bound is not None else None
        if node.type == "member_expression":
            prop = node.child_by_field_name("property")
            inner = node.child_by_field_name("object")
            if prop is None or _text(prop) != "href" or inner is None or inner.type != "call_expression":
                return None
            callee = inner.child_by_field_name("function")
            if callee is None or named.get(_text(callee)) != "pathToFileURL":
                return None
            args = [a for a in inner.child_by_field_name("arguments").named_children if a.type != "comment"]
            return value(args[0], depth + 1) if len(args) == 1 else None
        if node.type != "call_expression":
            return None
        callee = node.child_by_field_name("function")
        if callee is None:
            return None
        if callee.type == "identifier":
            kind = named.get(_text(callee))
        elif callee.type == "member_expression":
            owner, prop = callee.child_by_field_name("object"), callee.child_by_field_name("property")
            kind = _text(prop) if owner is not None and prop is not None and _text(owner) in modules and _text(prop) in ("resolve", "join") else None
        else:
            kind = None
        if kind not in ("resolve", "join"):
            return None
        parts = [value(a, depth + 1) for a in node.child_by_field_name("arguments").named_children if a.type != "comment"]
        if not parts or None in parts:
            return None
        if kind == "join":
            joined = os.path.normpath("/".join(parts))
            return joined if os.path.isabs(joined) else None
        current: str | None = None
        for part in parts:
            if os.path.isabs(part):
                current = part
            elif current is None:
                return None  # against the working directory, which is anywhere
            else:
                current = os.path.join(current, part)
        return os.path.normpath(current) if current is not None else None

    found = value(first, 0)
    return found if found is not None and os.path.isabs(found) else None


#: Node types through which a write reaches its target: destructuring
#: patterns, and the parentheses around an assignment's left side.
_WRITE_PATHS = frozenset(
    {"array_pattern", "object_pattern", "object_assignment_pattern", "assignment_pattern", "pair_pattern", "rest_pattern", "parenthesized_expression"}
)


def _written(node: Node) -> bool:
    """Whether ``node`` is (inside a destructuring pattern of) the target of
    an assignment, an update, a ``delete`` or a ``for … in/of`` head."""
    child, parent = node, node.parent
    while parent is not None and parent.type in _WRITE_PATHS:
        child, parent = parent, parent.parent
    if parent is None:
        return False
    if parent.type in ("assignment_expression", "augmented_assignment_expression", "for_in_statement"):
        return parent.child_by_field_name("left") == child
    if parent.type == "update_expression":
        return True
    return parent.type == "unary_expression" and _text(parent).startswith("delete")


def _own_directory(root: Node) -> frozenset[str]:
    """Which of ``__dirname`` and ``import.meta.dirname`` name the file's own
    directory here: ``__dirname`` only when the file binds no such name
    anywhere (a declaration, a parameter, an import, an ESM
    ``const __dirname = …``) and never writes it; ``import.meta.dirname``
    only when nothing writes it. Neither in a file with ``with`` or ``eval``,
    which can rebind any name."""
    names = {"__dirname", "import.meta.dirname"}
    if any(_text(b) == "__dirname" for b in ts_syntax.binding_nodes(root)):
        names.discard("__dirname")
    for node in ts_syntax._walk(root):
        if node.type == "with_statement" or node.type == "identifier" and _text(node) == "eval":
            return frozenset()
        if node.type in ("identifier", "shorthand_property_identifier_pattern") and _text(node) == "__dirname":
            parent = node.parent
            if node.type != "identifier" or _written(node) or parent is not None and parent.type in (
                "import_clause", "namespace_import", "import_specifier", "import_require_clause",
            ):
                names.discard("__dirname")
        elif node.type == "member_expression" and _text(node).replace(" ", "") == "import.meta.dirname" and _written(node):
            names.discard("import.meta.dirname")
    return frozenset(names)


def _then_parameter(holder: Node | None, promise: Node) -> Node | None:
    """The identifier a ``promise.then(cb)`` ARROW callback written in place
    binds the module to (``import(x).then((m) => m.other)``), else ``None``.
    A ``function`` callback can read the module as ``arguments[0]``."""
    if holder is None or holder.type != "member_expression" or holder.child_by_field_name("object") != promise:
        return None
    prop = holder.child_by_field_name("property")
    call = holder.parent
    if prop is None or _text(prop) != "then" or call is None or call.type != "call_expression" or call.child_by_field_name("function") != holder:
        return None
    args = [a for a in call.child_by_field_name("arguments").named_children if a.type != "comment"]
    callback = args[0] if args else None
    if callback is None or callback.type != "arrow_function":
        return None  # a `function` callback also reads its module through `arguments`
    single = callback.child_by_field_name("parameter")
    if single is not None:
        return single if single.type == "identifier" else None
    parameters = callback.child_by_field_name("parameters")
    first = next((p for p in (parameters.named_children if parameters is not None else []) if p.type != "comment"), None)
    pattern = first.child_by_field_name("pattern") if first is not None and first.type == "required_parameter" else None
    return pattern if pattern is not None and pattern.type == "identifier" else None


#: In a namespace's set of carried names: the module may be CommonJS, so its
#: ``.default`` (``import()``'s and an interop default import's
#: ``module.exports``) is the whole module. Never a name a member can spell.
_DEFAULT_IS_MODULE = "\0default"


def _escaped(node: Node | None) -> bool:
    """A name or key spelled with an escape (``\\u0066lags``, ``"\\x66lags"``):
    not the text it shows, so no comparison of names can follow it."""
    return node is not None and "\\" in _text(node)


_NAMED = frozenset({
    "identifier", "property_identifier", "shorthand_property_identifier",
    "shorthand_property_identifier_pattern", "private_property_identifier",
})


def _escaped_name_in(root: Node) -> Node | None:
    """The first name in ``root`` spelled with an escape, else ``None``."""
    if b"\\" not in root.text:  # root-text-ok: a containment test, no offsets
        return None
    return next((n for n in ts_syntax._walk(root) if n.type in _NAMED and _escaped(n)), None)


def _esm_module(path: str) -> bool:
    """Whether ``path`` is provably an ES module, whose ``.default`` is its
    default export: a ``.mts``/``.mjs`` file, or one whose nearest
    ``package.json`` says ``"type": "module"`` (syntax alone proves nothing:
    tsc under ``module: node16`` in a CommonJS package emits ``export const``
    as CommonJS), and with an ``import``/``export`` statement, no ``export =``
    or ``import x = require`` and no ``module``/``exports`` use. Anything else
    may be CommonJS, where ``import()`` and an interop default import answer
    ``module.exports`` as ``.default``."""
    if path.endswith((".cjs", ".cts")):
        return False
    if not path.endswith((".mts", ".mjs")) and _package_type(Path(path).parent) != "module":
        return False
    try:
        data = Path(path).read_bytes()
    except OSError:
        return False
    stamp = (path, len(data), hash(data))
    if stamp not in _ESM_SEEN:
        text = data.decode("utf-8", "replace")
        from flag_cleanup import ts_scope

        root = ts_syntax._parse(text, ts_scope.grammar(path))
        statements = [c for c in root.named_children if c.type in ("import_statement", "export_statement")]
        cjs = re.search(r"(?<![\w$.])(?:module|exports)(?![\w$])", text) is not None
        interop = any(
            any(c.type == "=" for c in st.children) or any(c.type == "import_require_clause" for c in st.named_children)
            for st in statements
        )
        _ESM_SEEN[stamp] = bool(statements) and not cjs and not interop and not root.has_error
    return _ESM_SEEN[stamp]


_ESM_SEEN: dict[tuple[str, int, int], bool] = {}


def _package_type(directory: Path) -> object:
    """The ``type`` of the nearest ``package.json`` at or above ``directory``
    (``None`` for none, or one that cannot be read)."""
    import json

    for folder in (directory, *directory.parents):
        manifest = folder / "package.json"
        try:
            if not manifest.is_file():
                continue
            data = json.loads(manifest.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, ValueError):
            return None
        return data.get("type") if isinstance(data, dict) else None
    return None


def _string_names(node: Node) -> bool:
    """Whether an import or export statement names an export by a string
    (``import { 'flags' as f }``, ``export { x as 'y' }``, ES2022)."""
    return any(
        child.type == "string"
        for part in ts_syntax._walk(node) if part.type in ("import_specifier", "export_specifier")
        for child in part.named_children
    )


def _namespace_names(wanted: set[str], module: str | None) -> set[str]:
    """What a namespace of ``module`` (``None``: any module) carries: the
    table's names, and the whole module under ``.default`` unless the module
    is provably ESM or exports a ``default`` of its own the table is carried
    under. Of any module, always both: one module may carry the table as its
    ``default`` while another, carrying it by name, is CommonJS."""
    if module is not None and ("default" in wanted or _esm_module(module)):
        return set(wanted)
    return set(wanted) | {_DEFAULT_IS_MODULE}


def _both_defaults(wanted: set[str], whole: set[str]) -> bool:
    """Whether a ``default`` may be the table AND may be the whole module: a
    binding of it must pass both readings (:func:`_dual`)."""
    return "default" in wanted and _DEFAULT_IS_MODULE in whole


def _dual(
    name: str, whole: set[str], dual: dict[str, set[str]] | None, unit: "_Unit"
) -> str | None:
    """Bind ``name`` as a default that is the table or the whole module, or
    say why it cannot be (no caller reads both)."""
    if dual is None:
        return f"a default in {unit.path} may be the table or the whole module"
    dual[name] = whole
    return None


def _root_of(node: Node) -> Node:
    while node.parent is not None:
        node = node.parent
    return node


def _load_result(
    node: Node, unit: _Unit, wanted: set[str], module: str | None, returns: dict[int, str],
    namespaces: dict[str, set[str]], loaded: dict[str, str], locals_: set[str], binders: set[int],
    dual: dict[str, set[str]] | None = None,
) -> str | None:
    """Bind what a load call (``node``) of a carrying module (``module``;
    ``None``: any module) hands over, or say why that cannot be followed.

    Followed: a result bound to a name (the module's namespace) or
    destructured into names; a discarded one (``await import(x);``); a member
    read straight off it naming no export the table is carried under
    (``(await import(x)).default``). A promise a load answers
    (``import()``, ``importActual``) is followed only through its ``await``:
    ``.then`` hands the module to a callback, and a name bound to the promise
    is no namespace."""
    holder = node.parent
    top = node
    function = node.child_by_field_name("function")
    # `await orig<T>()` parses as a call whose FUNCTION is `await orig`.
    awaited = function is not None and function.type == "await_expression"
    while holder is not None and holder.type in ("await_expression", *_TRANSPARENT):
        awaited = awaited or holder.type == "await_expression"
        top, holder = holder, holder.parent
    if awaited or not _synchronous(node, _require_makers(_root_of(node))):
        carried = _CARRIED_EXPORTS.get()
        if carried is None or "then" in carried:
            # A promise of a module, or the module itself awaited
            # (`await require(x)`), calls a `then` it has with the module as
            # `this`, awaited or not.
            return f"the module loaded by `{ts_new.plain(_text(node))[:40]}` in {unit.path} may be a thenable: resolving the load calls its `then` with the module"
    if holder is not None and holder.type == "expression_statement":
        return None  # loaded for its effects: nothing reads the result
    if holder is not None and holder.type == "unary_expression" and _text(holder).startswith("void"):
        return None
    if module is not None and holder is not None and holder.type == "spread_element" and holder.parent is not None and returns.get(holder.parent.id) == module:
        return None  # `{ ...(await importOriginal()) }`: the replacement hands the real module on whole
    unbound = f"the module is loaded by `{ts_new.plain(_text(node))[:40]}` in {unit.path}, whose result is not bound to a name"
    whole = _namespace_names(wanted, module)
    if not awaited and not _synchronous(node, _require_makers(_root_of(node))):
        param = _then_parameter(holder, top)
        if param is None or _escaped(param):
            return unbound  # a promise of the module, handed on
        namespaces[_text(param)] = whole  # `.then((m) => …)`: the callback's parameter is the module
        if module is not None:
            loaded[_text(param)] = module
        binders.add(param.id)
        return None
    # `(await import(x)).default` of a module that may be CommonJS is the
    # module itself: read on from there.
    while (
        _DEFAULT_IS_MODULE in whole and "default" not in wanted and holder is not None and holder.type == "member_expression"
        and holder.child_by_field_name("object") == top
        and (prop := holder.child_by_field_name("property")) is not None and _text(prop) == "default"
    ):
        top, holder = holder, holder.parent
        while holder is not None and holder.type in _TRANSPARENT:
            top, holder = holder, holder.parent
    if holder is not None and holder.type == "member_expression" and holder.child_by_field_name("object") == top:
        prop = holder.child_by_field_name("property")
        if (
            prop is not None and prop.type == "property_identifier" and not _escaped(prop)
            and _text(prop) not in wanted and _text(prop) not in _OBJECT_MEMBERS and _text(prop) != "default"
        ) or (prop is not None and _text(prop) == "default" and _DEFAULT_IS_MODULE not in whole and "default" not in wanted):
            if _called(holder) and not _foreign(prop):
                return f"a member of the module loaded by `{ts_new.plain(_text(node))[:40]}` in {unit.path} is called on it: the call hands it the module as `this`"
            return None  # another export of whatever it loads
        return unbound
    target = holder.child_by_field_name("name") if holder is not None and holder.type == "variable_declarator" else None
    if target is None:
        return unbound
    declaration = holder.parent
    if declaration is not None and declaration.parent is not None and declaration.parent.type == "export_statement":
        # `export const r = require(…)`: another module reads the result by a
        # name this does not follow.
        return f"the module is loaded by `{ts_new.plain(_text(node))[:40]}` in {unit.path} and its result exported"
    if target.type == "identifier":
        if _escaped(target):
            return f"a name spelled with an escape in {unit.path}"
        namespaces[_text(target)] = whole
        if module is not None:
            loaded[_text(target)] = module
        binders.add(target.id)
    elif target.type == "object_pattern":
        for part in target.named_children:
            if _escaped(part.child_by_field_name("key") if part.type == "pair_pattern" else part):
                return f"a destructuring of the module in {unit.path} names a key with an escape"
            if part.type == "shorthand_property_identifier_pattern" and _text(part) in wanted:
                locals_.add(_text(part))
                binders.add(part.id)
            elif part.type == "pair_pattern":
                key, value = part.child_by_field_name("key"), part.child_by_field_name("value")
                if key is None or key.type not in ("property_identifier", "string"):
                    return f"a destructuring of the module in {unit.path} cannot be followed"
                name = _text(key).strip("'\"")
                if name in wanted or (name == "default" and _DEFAULT_IS_MODULE in whole):
                    if value is None or value.type != "identifier" or _escaped(value):
                        return f"a destructuring of the module in {unit.path} cannot be followed"
                    if name == "default" and _both_defaults(wanted, whole):
                        why = _dual(_text(value), whole, dual, unit)
                        if why is not None:
                            return why
                    elif name in wanted:
                        locals_.add(_text(value))
                    else:
                        namespaces[_text(value)] = whole  # `{ default: d }`: the whole module
                    binders.add(value.id)
            elif part.type in ("rest_pattern", "object_assignment_pattern"):
                return f"the module is destructured with a rest in {unit.path}"
    else:
        return f"a destructuring of the module in {unit.path} cannot be followed"
    return None


def _explained(
    unit: _Unit,
    locals_: set[str],
    namespaces: dict[str, set[str]],
    binders: set[int],
    handed_on: set[str],
    loaded: dict[str, str] | None = None,
    returns: dict[int, str] | None = None,
    use=None,
) -> set[int]:
    loaded = loaded or {}
    returns = returns or {}
    use = use or _table_use(None)
    explained: set[int] = set()
    constants = ts_table_reads.string_constants(unit.root)
    for node in ts_syntax._walk(unit.root):
        if node.type not in ("identifier", "property_identifier") or node.child_count != 0:
            continue
        name = _text(node)
        if name not in locals_ and name not in namespaces:
            continue
        start = node.start_byte + unit.shift
        if node.type == "property_identifier":
            explained.add(start)  # `x.NAME`, `{ NAME: … }`: a property, not the local
            continue
        if node.id in binders:
            explained.add(start)
            continue
        parent = node.parent
        if parent is not None and parent.type == "export_specifier" and parent.child_by_field_name("name") == node:
            alias = parent.child_by_field_name("alias")
            exported = _text(alias) if alias is not None else name
            if name in locals_ and exported in handed_on:
                explained.add(start)  # a re-export the fixpoint followed
            continue
        if parent is not None and parent.type == "import_specifier":
            explained.add(start)
            continue
        if ts_table_reads.type_only(node):
            explained.add(start)  # `keyof typeof NAME`: erased
            continue
        outer = _outer(node)
        holder = outer.parent
        if holder is None:
            continue
        if name in locals_:
            if use(unit, outer, holder):
                explained.add(start)
            continue
        wanted = namespaces[name]
        if _replacement_spread(holder, loaded.get(name), returns):
            explained.add(start)  # `{ ...actual }` returned by the module's own mock factory
            continue
        walked = False
        while (
            _DEFAULT_IS_MODULE in wanted and "default" not in wanted and holder.type == "member_expression"
            and holder.child_by_field_name("object") == outer
            and (prop := holder.child_by_field_name("property")) is not None and _text(prop) == "default"
        ):
            # `m.default` of a module that may be CommonJS is `m` itself.
            walked = True
            outer = _outer(holder)
            holder = outer.parent
            if holder is None:
                break
        if holder is None:
            continue
        if not walked and (
            (holder.type == "call_expression" and holder.child_by_field_name("function") == outer)
            or (holder.type == "new_expression" and holder.child_by_field_name("constructor") == outer)
        ):
            # `ns()`, `new ns()`: a call of the module itself, never the
            # table's reader here. What the callee does with the table is
            # its own module's reads, each proven as a unit; a module that
            # carries the table is no function (`export =` excludes the named
            # export a table is). Never `ns.default(k)`: a method call, whose
            # `this` is the module, which its default may read whole.
            explained.add(start)
            continue
        if holder.type == "member_expression" and holder.child_by_field_name("object") == outer:
            prop = holder.child_by_field_name("property")
            if prop is None or prop.type != "property_identifier":
                continue
            if _called(holder) and not _foreign(prop):
                # `ns.m(…)`: the call hands `m` the module as `this`, which
                # it may read whole, unless no carrying module has an `m`.
                continue
            member = _text(prop)
            if member == "default" and _DEFAULT_IS_MODULE in wanted:
                # The whole module (CommonJS) and, when the table is carried
                # as a default too, maybe the table: either way not followed.
                continue
            if member in _OBJECT_MEMBERS:
                continue
            if member not in wanted:
                explained.add(start)
                continue
            top = _outer(holder)
            above = top.parent
            if above is not None and use(unit, top, above):
                explained.add(start)
            elif above is not None and _copy_into_itself(above, member, loaded.get(name), returns):
                explained.add(start)
    return explained


def _replacement_spread(holder: Node, module: str | None, returns: dict[int, str]) -> bool:
    """``...NS`` straight in an object a mock factory of NS's own module returns:
    the replacement hands the real module on whole, to the importers of that
    module, which are read as importers by name."""
    return (
        module is not None
        and holder.type == "spread_element"
        and holder.parent is not None
        and returns.get(holder.parent.id) == module
    )


def _copy_into_itself(spread: Node, member: str, module: str | None, returns: dict[int, str]) -> bool:
    """``NAME: { ...NS.NAME, … }`` in an object a mock factory of NS's own module
    returns: the replacement's table is a copy of the real one under the same
    name, read through the same importers, and an entry deleted from the real
    table is gone from the copy too."""
    if module is None or spread.type != "spread_element":
        return False
    copy = spread.parent
    pair = copy.parent if copy is not None and copy.type == "object" else None
    if pair is None or pair.type != "pair" or pair.child_by_field_name("value") != copy:
        return False
    key = pair.child_by_field_name("key")
    spelled = _text(key) if key is not None and key.type == "property_identifier" else _string_value(key) if key is not None else None
    return spelled == member and pair.parent is not None and returns.get(pair.parent.id) == module


def _literal_use(outer: Node, holder: Node, constants: dict[str, str]) -> bool:
    """``outer`` is read as ``outer.lit`` / ``outer['lit']`` / ``outer[CONST]`` by ``holder``."""
    key = _literal_key(outer, holder, constants)
    return key is not None and key not in _OBJECT_MEMBERS


def _literal_key(outer: Node, holder: Node, constants: dict[str, str]) -> str | None:
    """The key ``holder`` reads off ``outer`` by a literal: ``outer.lit``,
    ``outer['lit']`` or ``outer[CONST]``; ``None`` for any other use."""
    if holder.type == "member_expression" and holder.child_by_field_name("object") == outer:
        prop = holder.child_by_field_name("property")
        return _text(prop) if prop is not None and prop.type == "property_identifier" else None
    if holder.type == "subscript_expression" and holder.child_by_field_name("object") == outer:
        index = holder.child_by_field_name("index")
        key = _string_value(index)
        if key is None and index is not None and index.type == "identifier":
            key = constants.get(_text(index))
        return key
    return None


def _specifier_ranges(unit: _Unit) -> list[tuple[int, int]]:
    """Byte ranges of the unit's module specifier strings: a path, not a
    mention. None in a parse with an error, where a string may be code the
    parse went wrong on (see ``ts_table_reads.comment_ranges``)."""
    ranges: list[tuple[int, int]] = []
    if unit.root.has_error:
        return ranges
    for node, _spec in _specs(unit):
        for part in ts_syntax._walk(node):
            if part.type == "string" and (part.parent == node or (part.parent is not None and part.parent.type in ("import_require_clause", "arguments"))):
                ranges.append((part.start_byte + unit.shift, part.end_byte + unit.shift))
    return ranges


#: A module load in text this does not parse: component markup outside its
#: script blocks, and other text files. Inside a script these are tokens
#: (:func:`_dynamic_hazard`); here they are spellings.
_LOAD_CALL = re.compile(
    r"import\s*\(|require\s*\(|import\.meta"
    r"|\bcreateRequire\b|\b__non_webpack_require__\b"
    r"|\brequire\s*\.\s*context\b|\bmodule\s*\.\s*require\b|\bSystem\s*\.\s*import\b"
)


def _manifest_remaps(text: str, stems: set[str], manifest: Path | None = None, modules: frozenset[str] | None = None) -> str | None:
    """Whether a ``package.json`` can redirect a module: an object-valued
    ``browser`` or ``react-native`` field, any ``imports`` field, or an
    ``exports`` field with a value naming one of the table module's files.

    A manifest of a package that holds none of ``modules`` (the table's and
    the files carrying it) redirects its own name and files: its ``exports``
    can then only reach one of them by a path that resolves there (a
    ``../`` path out of the package), not by a file name alike."""
    if manifest is not None and modules:
        home = str(manifest.parent.resolve()).rstrip(os.sep) + os.sep
        if not any(m.startswith(home) for m in modules):
            # Its `browser`, `react-native` and `imports` maps act on its own
            # files' loads too, so a value there can only reach the table's
            # modules by a path that resolves to one.
            try:
                import json

                data = json.loads(text)
            except ValueError:
                return "cannot be parsed"
            if not isinstance(data, dict):
                return None
            for field in ("exports", "browser", "react-native", "imports"):
                for value in _strings(data.get(field)):
                    target = os.path.realpath(manifest.parent / value) if value.startswith(".") else None
                    if target is not None and any(
                        Path(m).with_suffix("") == Path(target).with_suffix("") or m.startswith(target.rstrip(os.sep) + os.sep)
                        for m in modules
                    ):
                        return f"maps `{field}` to a file of the module"
            return None
    import json

    try:
        data = json.loads(text)
    except ValueError:
        return "cannot be parsed"
    if not isinstance(data, dict):
        return None
    if isinstance(data.get("browser"), dict) or isinstance(data.get("react-native"), dict):
        return "remaps modules (`browser` or `react-native`)"
    if "imports" in data:
        return "declares `imports`"

    def values(node):
        if isinstance(node, dict):
            for v in node.values():
                yield from values(v)
        elif isinstance(node, list):
            for v in node:
                yield from values(v)
        elif isinstance(node, str):
            yield node

    for value in values(data.get("exports")):
        leaf = value.rstrip("/").rsplit("/", 1)[-1]
        if Path(leaf).stem in stems:
            return "exports a file of the module"
    return None


def _strings(node) -> list[str]:
    if isinstance(node, dict):
        return [s for v in node.values() for s in _strings(v)]
    if isinstance(node, list):
        return [s for v in node for s in _strings(v)]
    return [node] if isinstance(node, str) else []


_INERT_NAMES = frozenset({"CHANGELOG", "LICENSE", "LICENCE", "COPYING"})
#: Go modules: `require (` there lists Go modules.
_GO_FILES = frozenset({"go.mod", "go.sum", "go.work", "go.work.sum"})
_MANIFESTS = frozenset({"package.json", "package-lock.json", "npm-shrinkwrap.json", "yarn.lock", "pnpm-lock.yaml", "pnpm-workspace.yaml"})


#: ``require('lit')`` / ``import('lit')``: one plain string, nothing computed.
_LITERAL_LOAD = re.compile(r"""(?:require|import)\s*\(\s*(['"])([^'"`$\\\n]+)\1\s*\)""")


def _text_loads_module(text: str, stems: set[str], folders: dict[str, set[str]], computed: bool = True) -> bool:
    """Whether a text file the parser does not read may load the table's
    module: any loader spelling (:data:`_LOAD_CALL`) other than a
    ``require``/``import()`` of one plain string that cannot name it
    (``node -e "require('net')"`` in a workflow). A string can name it by
    its file's stem, or by the folder of an ``index`` module among them."""
    for found in _LOAD_CALL.finditer(text):
        literal = _LITERAL_LOAD.match(text, found.start())
        if literal is None:
            if computed:
                return True
            continue
        named = Path(literal.group(2).split("?", 1)[0])
        if literal.group(2).rstrip("/") in (".", "..") or named.stem in stems or named.name in folders.get("index", set()):
            return True
    return False


#: A file name that reads as a tool's configuration, where a bare quoted
#: name (``"flags.ts"``, ``"flags"``) can be a path the tool resolves.
_CONFIGISH = re.compile(r"config|rc\b|rc\.|^\.|jest|babel|webpack|rollup|vite|esbuild|tsup|swc|workspace|project|angular|nx\.json|turbo")


def _names_module(text: str, stem: str, folders: set[str] | None, *, bare: bool = True) -> bool:
    """Whether ``text`` spells a path that can be a module named ``stem``.

    A path written with the folder before the name (``dist/index.mjs``) names
    a file of a folder of that name, so it can only be the module when that is
    one of the module's own folders, or ``.``/``..`` (relative, so anywhere).
    A bare quoted name (``"flags"``) can be a path to the tools a config is
    for; ``bare=False`` (a file that is no tool's config, an OpenAPI document
    whose property is ``"flags"``) sets it aside, unless it carries an
    extension, as a file name does."""
    needle = re.compile(r"""(?:['"`/])%s(?:\.\w+)?(?:['"`?#]|$|\s)""" % re.escape(stem))
    for found in needle.finditer(text):
        written = found.group(0)[1:].rstrip("'\"`?# \t\r\n")
        suffix = Path(written).suffix.lower()
        if suffix and suffix not in _SCRIPT_SUFFIXES:
            continue  # `index.html`: a file of another kind, not the module
        if text[found.start()] != "/":
            if bare or suffix:
                return True
            continue
        if folders is None:
            return True
        end = found.start()
        begin = end
        while begin > 0 and text[begin - 1] not in "/\\'\"` \t\r\n()[]{}<>,;=:|&":
            begin -= 1
        folder = text[begin:end]
        if folder in (".", "..") or folder in folders:
            return True
        if folder == "" and bare:
            # Rooted (`/flags`) or after a placeholder (`{project}/flags`):
            # any folder, in a tool's config. Elsewhere (an API document's
            # `/v1/{key}/flags`) a URL, not a path a tool loads.
            return True
    return False


def _other_files(
    repo_dir: str, declaring: str, stems: set[str], folders: dict[str, set[str]] | None = None,
    modules: frozenset[str] | None = None, packages=None,
) -> str | None:
    """A text file the parser did not read that names the module's path or package.

    Every file git lists (tracked or not ignored) is read, whatever its
    extension, except binary files, prose (``.md``, ``.rst``) and the usual
    CHANGELOG/LICENSE files. Code in the TS/JS family and component script
    blocks was judged as code.
    """
    root = Path(source_index.checkout_root(repo_dir)).resolve()
    declared = Path(declaring).resolve()
    package = _package_name(declared, root)
    needles = [re.compile(r"""(?:['"`/])(?:%s)(?:\.\w+)?(?:['"`?#]|$|\s)""" % "|".join(re.escape(s) for s in sorted(stems)))]
    named = re.compile("['\"`]" + re.escape(package) + "(?:/[^'\"`]*)?['\"`]") if package else None
    scripts = set(_SCRIPT_SUFFIXES) | set(source_index.COMPONENT_SUFFIXES)
    for name in ts_flag_maps.listing(str(root)):
        location = Path(name)
        suffix = location.suffix.lower()
        if suffix in scripts or suffix in _INERT or suffix in _OTHER_LANGUAGES or location.stem.upper() in _INERT_NAMES:
            continue
        try:
            data = location.read_bytes()
        except OSError:
            return f"{location} cannot be read"
        if b"\0" in data[:8192]:
            continue  # binary
        text = data.decode("utf-8", "replace")
        if location.name == "package.json":
            why = _manifest_remaps(text, stems, location, modules)
            if why is not None:
                return f"{location} {why}"
            continue
        if location.name in _MANIFESTS or location.name in _STATIC_TOOL_CONFIGS or location.name in _GO_FILES:
            continue  # lockfiles and workspace lists; a static analyser's config
        # A file inside a package that cannot load the declaring one (see
        # `_dynamic_hazard`'s scoping) is that package's tooling: it reaches
        # the module only by spelling a path to it, not by a computed load
        # or a bare name its own tools resolve.
        reaches = packages is None or packages.may_load(str(location), declaring)
        if _text_loads_module(text, stems, folders or {}, computed=reaches):
            return f"{location}, a file the parser does not read, loads modules (`import(`, `require(`, `import.meta` or another loader)"
        configish = reaches and _CONFIGISH.search(location.name.lower()) is not None
        if any(n.search(text) for n in needles) and any(
            _names_module(text, stem, (folders or {}).get(stem), bare=configish) for stem in stems
        ):
            return f"{location}, a file the parser does not read, names the module"
        if named is not None and named.search(text):
            return f"{location}, a file the parser does not read, names the package"
    return None


def _package_name(path: Path, root: Path) -> str | None:
    import json

    directory = path.parent
    while True:
        manifest = directory / "package.json"
        if manifest.is_file():
            try:
                data = json.loads(manifest.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, ValueError):
                return None
            return data.get("name") if isinstance(data, dict) and isinstance(data.get("name"), str) else None
        if directory == root or directory.parent == directory:
            return None
        directory = directory.parent
