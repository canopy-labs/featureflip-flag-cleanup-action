"""Defaults tables beside a ``flag-maps`` map: ``const DEFAULTS = { [SWAP]: false, … }``.

Under ``flag-maps`` a flag-keyed entry of an object literal refuses the flag
(:func:`ts_flag_maps.refusals`): an object holding the key may be written into
the map. One kind of table is let through, and its entry is deleted with the
flag: a table that holds ``false`` for the flag, the value a missing entry
reads as, and that no code can tell apart from the same table without that
entry. :func:`proven` finds those entries; the flag-maps accounting exempts
them, and ``delete_flag_keyed_defaults_entry`` (cloned per table by
:func:`rule_text`) deletes the computed-key ones, while the literal-key ones are
deleted by the boolean-pair rule of ``ts_entries.toml``. Being flag-keyed
entries, each is listed in the pull request and held back by the same
live-reference check as every other entry.

The table is a ``const`` (exported or not) at the top of its file, bound to an
object literal of plain pairs whose values are literals (no spread, method,
accessor or nested object), every key a string, a plain name or number, or
``[K]`` for ``K`` a top-level ``const`` of the same file, bound nowhere else in
it, holding a string; the flag's entry is ``[K]: false`` or ``'key': false``.
Every spelling of the table's name in every file of the checkout (escapes
written out; an escaped spelling refuses) must then be one of:

* the declaration itself, or an import or export specifier of exactly that
  name (not renamed) whose module is the table's file;
* ``{ ...T }`` as the value of a listed flag map (a property, a declarator or
  an assignment target named like one): the copy is the map, which the
  ``flag-maps`` contract covers. In a test file (``ts_table_reads.is_test_path``)
  that stores no snapshot, also the sole argument of a call handed straight to
  ``<store>.dispatch(...)``, or a test ``const`` used only in those places or
  as ``test.each``/``it.each``/``describe.each`` rows;
* ``T[x] || false`` or ``T[x] ?? false``, or ``T[x]`` where a boolean condition
  takes it (:func:`ts_flag_maps.whitelisted`): ``false`` and a missing entry
  answer the same;
* ``T[k]`` for ``k`` another key of the table: a string literal, or a name
  whose one binding in the file is the table file's top-level ``const`` holding
  another string, or an unrenamed import of it;
* ``JSON.stringify(T)`` through an unshadowed ``JSON``, with no replacer, a
  ``null`` one or an array of strings without the flag's key;
* a TypeScript type position.

The table's module must not be handed on whole either
(:func:`cross_file_ts.constant_module_escapes`: a namespace or ``require`` read
by anything but fixed names, a dynamic ``import()``, a namespace re-export).
Anything else (an argument, an assignment, a member read, ``Object.keys``, a
rename, a namespace import, a ``require``, a string spelling the name, a use
in a ``with``, a file the run does not parse that spells the name) keeps the
entry, and the flag is refused as before.
"""

from __future__ import annotations

import functools
import hashlib
import os
import re
from dataclasses import dataclass
from pathlib import Path

from tree_sitter import Node

from flag_cleanup import source_bytes, ts_flag_maps, ts_syntax, ts_table_reads
from flag_cleanup.ts_flag_maps import _descendants, _string_value, _text, decoded

#: Values a table's entries may hold: plain literals, which run no code.
_LITERALS = frozenset({"true", "false", "number", "string", "null", "undefined"})

#: Extensions a relative import of the table's file may leave off.
_RESOLVE = ("", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts")


#: The entries proven for the flag being removed: set by the run
#: (:func:`proving`), and cleared by it whenever the entries will not be
#: deleted, so the key-constant accounting can count ``[K]`` in such an entry as
#: removed with it (:func:`is_proven_entry_key`). Each is ``(digest of the
#: file's text, the pair's byte span, the key constant's name)``: the very
#: entry, in the very file, that was proven.
_proven_entries: frozenset[tuple[str, int, int, str]] = frozenset()
#: The flag they were proven for.
_proven_flag: str = ""
#: ``(real path, table name)`` of every proven table, literal keys included:
#: :func:`ts_table_reads.holds` lets their entry go (:func:`is_proven_table`).
_proven_hosts: frozenset[tuple[str, str]] = frozenset()
#: The ``_proven_entries`` whose key constant is imported, not declared in the
#: file (a forced-off entry's, :mod:`ts_forced_off`).
_imported_keys: frozenset[tuple[str, int, int, str]] = frozenset()


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def proving(entries: "list[Entry]", flag_key: str) -> None:
    """Make ``entries`` this run's proven entries for ``flag_key``; ``[]`` clears them."""
    global _proven_entries, _proven_flag, _proven_hosts, _imported_keys
    found = set()
    imported = set()
    for e in entries:
        if not e.computed:
            continue
        try:
            text = Path(e.path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        # Digested as the tree sees it (`source_bytes.of`): the bytes before
        # the root node, a byte-order mark or leading blanks, read as spaces.
        root = ts_syntax._parse(text, ts_flag_maps._language(e.path))
        digest = _digest(source_bytes.of(root))
        found.add((digest, e.start, e.end, e.key))
        if e.kind in ("assignment", "pin") or _top_string_consts(root).get(e.key) is None:
            imported.add((digest, e.start, e.end, e.key))
    _proven_entries = frozenset(found)
    _imported_keys = frozenset(imported)
    _proven_flag = flag_key if entries else ""
    _proven_hosts = frozenset((os.path.realpath(e.path), e.table) for e in entries)


def is_proven_table(path: str, name: str) -> bool:
    """Whether the table ``name`` of ``path`` is a proven defaults table of this run."""
    return (os.path.realpath(path), name) in _proven_hosts


def is_proven_entry_key(identifier: Node) -> bool:
    """Whether ``identifier`` is the ``K`` of a ``[K]: false`` entry this run
    proved: the same pair of the same file text, ``K`` still a top-level
    ``const`` of that file holding the flag's key."""
    if not _proven_entries:
        return False
    computed = identifier.parent
    pair = computed.parent if computed is not None else None
    if computed is None or computed.type != "computed_property_name" or pair is None or pair.type != "pair":
        return False
    root = identifier
    while root.parent is not None:
        root = root.parent
    proof = (_digest(source_bytes.of(root)), pair.start_byte, pair.end_byte, _text(identifier))
    if proof not in _proven_entries:
        return False
    if proof in _imported_keys:
        # A forced-off entry keyed by an imported constant, proven on this
        # same file text (:mod:`ts_forced_off`).
        return True
    return _top_string_consts(root).get(_text(identifier)) == _proven_flag


@dataclass(frozen=True)
class Entry:
    """A flag entry of a proven defaults table."""

    path: str
    table: str
    #: The constant naming the key (``SWAP``), or the key itself for a literal key.
    key: str
    computed: bool
    line: int
    start: int
    end: int
    #: ``"table"`` for an entry of a declared object (a defaults table, or a
    #: map declared forcing the flag off), ``"assignment"`` for one of an object
    #: assigned to a listed map (:mod:`ts_forced_off`).
    kind: str = "table"


def _top_const(declarator: Node) -> bool:
    declaration = declarator.parent
    if declaration is None or declaration.type != "lexical_declaration":
        return False
    if not any(c.type == "const" for c in declaration.children):
        return False
    up = declaration.parent
    if up is not None and up.type == "export_statement":
        up = up.parent
    return up is not None and up.type == "program"


def _bindings(root: Node, name: str) -> list[Node]:
    """Every node binding ``name`` anywhere in the file (imports, parameters,
    patterns, catch and loop heads, functions and classes included), its
    escapes written out."""
    return [n for n in ts_syntax.all_binding_nodes(root) if decoded(_text(n)) == name]


def _top_string_consts(root: Node) -> dict[str, str]:
    """``{name: value}`` of the file's top-level ``const`` declarators holding a
    plain string, for names the file binds nowhere else."""
    from flag_cleanup import key_const  # lazy: key_const imports this module

    found: dict[str, str] = {}
    for statement in root.named_children:
        declaration = statement.child_by_field_name("declaration") if statement.type == "export_statement" else statement
        if declaration is None or declaration.type != "lexical_declaration":
            continue
        for declarator in declaration.named_children:
            if declarator.type != "variable_declarator" or not _top_const(declarator):
                continue
            name = declarator.child_by_field_name("name")
            value = key_const.ts_key_literal(declarator.child_by_field_name("value"))
            if name is None or name.type != "identifier" or value is None:
                continue
            if _text(name) != decoded(_text(name)) or [b.id for b in _bindings(root, _text(name))] != [name.id]:
                continue
            found[_text(name)] = _string_value(value)
    return found


def _tables(root: Node, flag_key: str, consts: dict[str, str]) -> list[tuple[str, Node, Node, bool]]:
    """``(name, object, entry, computed)`` per table of the file holding the flag's
    entry as ``false``. Every key of the table must be a string, a plain name
    or number, or ``[K]`` for ``K`` a top-level ``const`` of the file holding a
    string (``consts``): a key computed any other way may be the flag's."""
    found = []
    for node in _descendants(root):
        if node.type != "variable_declarator" or not _top_const(node):
            continue
        name, value = node.child_by_field_name("name"), node.child_by_field_name("value")
        if name is None or name.type != "identifier" or value is None or value.type != "object":
            continue
        entry: Node | None = None
        computed = False
        plain = True
        for member in value.named_children:
            if member.type == "comment":
                continue
            if member.type != "pair":
                plain = False
                break
            key, held = member.child_by_field_name("key"), member.child_by_field_name("value")
            if held is None or held.type not in _LITERALS:
                plain = False
                break
            if key is not None and key.type == "computed_property_name":
                inner = [c for c in key.named_children if c.type != "comment"]
                if len(inner) != 1 or inner[0].type not in ("identifier", "string"):
                    plain = False
                    break
                spelled = inner[0]
                if spelled.type == "identifier" and _text(spelled) not in consts:
                    plain = False  # not a string constant of this file: it may be the flag's key
                    break
                is_key = consts[_text(spelled)] == flag_key if spelled.type == "identifier" else _string_value(spelled) == flag_key
                is_computed = spelled.type == "identifier"
            elif key is not None and key.type == "string":
                is_key, is_computed = _string_value(key) == flag_key, False
            elif key is not None and key.type in ("property_identifier", "number"):
                is_key, is_computed = _text(key) == flag_key, False
            else:
                plain = False
                break
            if is_key:
                if held.type != "false" or entry is not None:
                    plain = False
                    break
                entry, computed = member, is_computed
        if plain and entry is not None:
            found.append((_text(name), value, entry, computed))
    return found


def _resolves_to(spec: str, importer: str, target: str) -> bool:
    if not spec.startswith("."):
        return False
    base = os.path.normpath(os.path.join(os.path.dirname(importer), spec))
    candidates = [base + ext for ext in _RESOLVE] + [os.path.join(base, "index" + ext) for ext in _RESOLVE[1:]]
    existing = [c for c in candidates if os.path.isfile(c)]
    return bool(existing) and os.path.samefile(existing[0], target)


def _statement_source(node: Node) -> str | None:
    while node is not None and node.type not in ("import_statement", "export_statement"):
        node = node.parent
    source = node.child_by_field_name("source") if node is not None else None
    return _string_value(source) if source is not None and source.type == "string" else None


def _other_key(index: Node, path: str, table_path: str, table_consts: dict[str, str], flag_key: str, root: Node) -> bool:
    """Whether ``index`` names another key of the table, never the flag's: a
    string, or a name whose one binding in the file is the table file's
    top-level ``const`` holding another string, or an unrenamed import of it."""
    if index.type == "string":
        return _string_value(index) != flag_key
    if index.type != "identifier":
        return False
    name = decoded(_text(index))
    if table_consts.get(name, flag_key) == flag_key:
        return False
    bindings = _bindings(root, name)
    if len(bindings) != 1:
        return False
    binding = bindings[0]
    holder = binding.parent
    if path == table_path:
        return holder is not None and holder.type == "variable_declarator" and _top_const(holder)
    if holder is None or holder.type != "import_specifier" or holder.child_by_field_name("alias") is not None:
        return False
    source = _statement_source(holder)
    return source is not None and _resolves_to(source, path, table_path)


def _false(node: Node | None) -> bool:
    return node is not None and node.type == "false"


def _use_allowed(node: Node, path: str, table_path: str, table_consts: dict[str, str], flag_key: str, root: Node) -> bool:
    """Whether this spelling of the table's name is one :mod:`ts_defaults_tables` allows."""
    parent = node.parent
    if parent is None:
        return False
    if node.type == "type_identifier":
        return True
    if node.type != "identifier":
        return False
    if any(a.type == "with_statement" for a in _ancestors(node)):
        return False
    if any(a.type == "type_query" for a in _ancestors(node)):
        return True
    if parent.type == "variable_declarator" and parent.child_by_field_name("name") == node:
        return path == table_path and _top_const(parent)
    if parent.type in ("import_specifier", "export_specifier"):
        name, alias = parent.child_by_field_name("name"), parent.child_by_field_name("alias")
        if alias is not None and _text(alias) != _text(name):
            return False
        source = _statement_source(parent)
        if source is None:
            # `export { T }` of the table's own binding.
            return parent.type == "export_specifier" and path == table_path
        return _resolves_to(source, path, table_path)
    if parent.type == "spread_element":
        holder = parent.parent
        return holder is not None and holder.type == "object" and _spread_target_allowed(holder, path, root)
    if parent.type == "arguments":
        return _stringified(node, parent, flag_key, root)
    if parent.type == "subscript_expression" and parent.child_by_field_name("object") == node:
        index = parent.child_by_field_name("index")
        if index is None or any(c.type in ("optional_chain", "?.") for c in parent.children):
            return False
        if _other_key(index, path, table_path, table_consts, flag_key, root):
            return _value_read(parent)
        if ts_flag_maps.whitelisted(parent, values=False):
            return True
        up = parent
        while up.parent is not None and up.parent.type == "parenthesized_expression":
            up = up.parent
        operation = up.parent
        if operation is None or operation.type != "binary_expression" or operation.child_by_field_name("left") != up:
            return False
        operator = operation.child_by_field_name("operator")
        return operator is not None and _text(operator) in ("||", "??") and _false(operation.child_by_field_name("right"))
    return False


def _outer(node: Node) -> Node:
    while node.parent is not None and node.parent.type == "parenthesized_expression":
        node = node.parent
    return node


def _named(node: Node | None) -> str | None:
    """A property key's or a target's name: ``featureToggles``, ``'featureToggles'``, ``x.featureToggles``."""
    if node is None:
        return None
    if node.type in ("property_identifier", "identifier", "shorthand_property_identifier_pattern"):
        return _text(node)
    if node.type == "string":
        return _string_value(node)
    if node.type == "member_expression" and not any(c.type in ("optional_chain", "?.") for c in node.children):
        return _named(node.child_by_field_name("property"))
    return None


def _map_value(value: Node) -> bool:
    """Whether ``value`` is a listed flag map's value: a property's named like
    one, or the whole initial or assigned value of a name like one."""
    value = _outer(value)
    up = value.parent
    if up is None:
        return False
    listed = ts_flag_maps.names()
    if up.type == "pair" and up.child_by_field_name("value") == value:
        return _named(up.child_by_field_name("key")) in listed
    if up.type == "variable_declarator" and up.child_by_field_name("value") == value:
        return _named(up.child_by_field_name("name")) in listed
    if up.type == "assignment_expression" and up.child_by_field_name("right") == value:
        return _named(up.child_by_field_name("left")) in listed
    return False


def _dispatched(value: Node) -> bool:
    """Whether ``value`` is the sole argument of a bare-named call
    (``creator({…})``) whose result goes straight to ``<store>.dispatch(...)``
    as its sole argument, that dispatch a statement whose result is dropped."""
    value = _outer(value)
    args = value.parent
    if args is None or args.type != "arguments" or _plain_arguments(args) != [value]:
        return False
    creator = args.parent
    if creator is None or creator.type != "call_expression":
        return False
    callee = creator.child_by_field_name("function")
    if callee is None or callee.type != "identifier":
        return False  # `creator({…})`, a bare name: not `Object.keys({…})`
    outer_args = _outer(creator).parent
    if outer_args is None or outer_args.type != "arguments" or _plain_arguments(outer_args) != [_outer(creator)]:
        return False
    dispatch = outer_args.parent
    fn = dispatch.child_by_field_name("function") if dispatch is not None and dispatch.type == "call_expression" else None
    statement = _outer(dispatch).parent if dispatch is not None else None
    if statement is not None and statement.type == "await_expression":
        statement = _outer(statement).parent
    return (
        fn is not None
        and fn.type == "member_expression"
        and not any(c.type in ("optional_chain", "?.") for c in fn.children)
        and _text(fn.child_by_field_name("property")) == "dispatch"
        # A statement whose result is dropped: nothing reads what it returns.
        and statement is not None
        and statement.type == "expression_statement"
    )


def _plain_arguments(args: Node) -> list[Node]:
    return [c for c in args.named_children if c.type != "comment"]


def _dispatch_allowed(value: Node, path: str, root: Node) -> bool:
    """:func:`_dispatched`, inside a test runner's callback (so importing the
    file runs none of it), through a creator that only wraps its argument
    (:func:`_creator_module`), which nothing may replace (:func:`_creator_replaceable`)."""
    if not _dispatched(value) or not _in_runner_callback(value, root):
        return False
    creator = _outer(value).parent.parent
    found = _creator_module(creator.child_by_field_name("function"), path, root)
    return found is not None and not _creator_replaceable(path, root, *found)


#: The runner calls whose callbacks only the runner runs.
_RUNNERS = frozenset({"it", "test", "describe", "beforeEach", "beforeAll"})
#: The modules a runner's functions may be imported from, by their own names.
_RUNNER_MODULES = frozenset({"vitest", "@jest/globals", "bun:test"})


def _runner_name(name: str, root: Node) -> bool:
    """Whether ``name`` in the file is the runner's own: a global, or an
    unrenamed import of it from the runner's module."""
    binds = _bindings(root, name)
    if not binds:
        return True
    if len(binds) != 1:
        return False
    spec = binds[0].parent
    return (
        spec is not None
        and spec.type == "import_specifier"
        and spec.child_by_field_name("alias") is None
        and _statement_source(spec) in _RUNNER_MODULES
    )


def _runner_owner(fn: Node | None, root: Node, owners=_RUNNERS) -> bool:
    """Whether ``fn`` is ``test``, ``it.only``, ``describe.skip``…: a member
    chain on a runner name (:func:`_runner_name`)."""
    while fn is not None and fn.type == "member_expression":
        if any(c.type in ("optional_chain", "?.") for c in fn.children):
            return False
        fn = fn.child_by_field_name("object")
    return fn is not None and fn.type == "identifier" and _text(fn) in owners and _runner_name(_text(fn), root)


def _runner_call(call: Node, root: Node) -> bool:
    """``test(title, cb)``, ``describe.only(title, cb)``, ``beforeEach(cb)``
    or ``test.each(rows)(title, cb)``."""
    fn = call.child_by_field_name("function")
    if fn is not None and fn.type == "call_expression":
        inner = fn.child_by_field_name("function")
        if inner is None or inner.type != "member_expression" or _text(inner.child_by_field_name("property")) != "each":
            return False
        return _runner_owner(inner.child_by_field_name("object"), root)
    return _runner_owner(fn, root)


def _in_runner_callback(node: Node, root: Node, seen: frozenset[str] = frozenset()) -> bool:
    """Whether ``node`` runs only when the runner runs a test: it sits inside
    a function handed to a runner call, or inside a top-level function of the
    file (``function f() {}``, ``const f = () => …``) named only there, or as
    a runner call's argument."""
    for up in _ancestors(node):
        if up.type in _CALLBACKS:
            args = _outer(up).parent
            call = args.parent if args is not None and args.type == "arguments" else None
            if call is not None and call.type == "call_expression" and _runner_call(call, root):
                return True
        name = _top_function_name(up)
        if name is None:
            continue
        if name in seen:
            return False
        binds = _bindings(root, name)
        if len(binds) != 1:
            return False
        uses = [
            n
            for n in _descendants(root)
            if n.child_count == 0 and n.type != "property_identifier" and n.id != binds[0].id and decoded(_text(n)) == name
        ]
        return bool(uses) and all(
            n.type == "identifier"
            and _text(n) == name
            and (_runner_argument(n, root) or _in_runner_callback(n, root, seen | {name}))
            for n in uses
        )
    return False


def _top_function_name(node: Node) -> str | None:
    """The name of a top-level ``function`` declaration, or of a top-level
    ``const`` holding a function, that ``node`` is."""
    if node.type == "function_declaration" and node.parent is not None and node.parent.type == "program":
        name = node.child_by_field_name("name")
        return _text(name) if name is not None else None
    if node.type in ("arrow_function", "function_expression", "function"):
        holder = _outer(node).parent
        if holder is not None and holder.type == "variable_declarator" and holder.child_by_field_name("value") == _outer(node):
            name = holder.child_by_field_name("name")
            if name is not None and name.type == "identifier" and _top_const(holder):
                return _text(name)
    return None


def _runner_argument(node: Node, root: Node) -> bool:
    """``beforeEach(reset)``: the name handed whole to a runner call."""
    args = _outer(node).parent
    call = args.parent if args is not None and args.type == "arguments" else None
    return call is not None and call.type == "call_expression" and _runner_call(call, root)


def _exports_nothing(root: Node) -> bool:
    """No ``export`` of any kind, and no ``module``/``exports`` named at all:
    the file hands nothing to the code that imports it."""
    for node in _descendants(root):
        if node.type == "export_statement":
            return False
        if node.child_count == 0 and node.type == "identifier" and decoded(_text(node)) in ("module", "exports"):
            return False
    return True


def _resolve(importer: str, spec: str) -> str | None:
    """The checkout file a relative specifier names, resolved like the bundler would."""
    if not spec.startswith("."):
        return None
    base = os.path.normpath(os.path.join(os.path.dirname(importer), spec))
    for candidate in [base] + [base + ext for ext in _RESOLVE] + [os.path.join(base, "index" + ext) for ext in _RESOLVE[1:]]:
        if os.path.isfile(candidate):
            return candidate
    return None


def _creator_module(callee: Node | None, path: str, root: Node) -> tuple[str, Node] | None:
    """``(the module's path, the import's source string)`` when ``callee``, a
    bare name, is bound only by an import from a relative module whose export
    of that name is ``(p) => ({ <plain props>, <key>: p })`` (or a function
    returning that object): ``p`` once, as a property's value, so the creator
    cannot look inside the object it is handed."""
    if callee is None or callee.type != "identifier":
        return None
    binds = _bindings(root, _text(callee))
    if len(binds) != 1:
        return None
    spec = binds[0].parent
    if spec is None or spec.type != "import_specifier":
        return None
    statement = spec
    while statement is not None and statement.type != "import_statement":
        statement = statement.parent
    if statement is None or any(c.type == "type" for c in statement.children):
        return None
    source = statement.child_by_field_name("source")
    target = _resolve(path, _statement_source(spec) or "")
    text = ts_flag_maps._read(target) if target is not None and target.endswith(ts_flag_maps.CODE_SUFFIXES) else None
    if text is None or source is None:
        return None
    imported = spec.child_by_field_name("name")
    name = _string_value(imported) if imported is not None and imported.type == "string" else _text(imported)
    if not _wrapping_export(ts_syntax._parse(text, ts_flag_maps._language(target)), name):
        return None
    return target, source


#: A creator's other property values: plain literals and names, which run no code.
_PLAIN_VALUES = frozenset({"true", "false", "number", "string", "null", "undefined", "identifier"})


def _wrapping_export(root: Node, name: str) -> bool:
    binds = _bindings(root, name)
    if len(binds) != 1:
        return False
    holder = binds[0].parent
    if holder is None:
        return False
    if holder.type == "variable_declarator" and holder.child_by_field_name("name") == binds[0]:
        if not _top_const(holder):
            return False
        fn = holder.child_by_field_name("value")
        fn = _outer(fn) if fn is not None else None
        declaration = holder.parent
    elif holder.type == "function_declaration" and holder.child_by_field_name("name") == binds[0]:
        fn = declaration = holder
        for node in _descendants(root):
            if node.type == "identifier" and node.id != binds[0].id and _text(node) == name:
                return False  # a function declaration may be reassigned
    else:
        return False
    up = declaration.parent if declaration is not None else None
    exported = up is not None and up.type == "export_statement" and up.parent is not None and up.parent.type == "program"
    if not exported:
        exported = up is not None and up.type == "program" and any(
            n.type == "export_specifier"
            and _text(n.child_by_field_name("name")) == name
            and n.child_by_field_name("alias") is None
            and n.parent is not None
            and n.parent.parent is not None
            and n.parent.parent.child_by_field_name("source") is None
            for n in _descendants(root)
        )
    if not exported or fn is None or fn.type not in ("arrow_function", "function_expression", "function", "function_declaration"):
        return False
    if any(c.type == "async" or c.type == "*" for c in fn.children):
        return False
    single = fn.child_by_field_name("parameter")
    params = [single] if single is not None else _plain_arguments(fn.child_by_field_name("parameters") or fn)
    if len(params) != 1:
        return False
    param = params[0]
    if param.type in ("required_parameter", "optional_parameter"):
        if param.child_by_field_name("value") is not None:
            return False
        param = param.child_by_field_name("pattern")
    if param is None or param.type != "identifier":
        return False
    body = fn.child_by_field_name("body")
    if body is not None and body.type == "statement_block":
        statements = [c for c in body.named_children if c.type != "comment"]
        if len(statements) != 1 or statements[0].type != "return_statement":
            return False
        returned = [c for c in statements[0].named_children if c.type != "comment"]
        body = returned[0] if len(returned) == 1 else None
    elif fn.type != "arrow_function":
        return False
    while body is not None and body.type == "parenthesized_expression":
        inner = [c for c in body.named_children if c.type != "comment"]
        body = inner[0] if len(inner) == 1 else None
    if body is None or body.type != "object":
        return False
    p = _text(param)
    seen = 0
    for prop in body.named_children:
        if prop.type == "comment":
            continue
        if prop.type == "shorthand_property_identifier":
            if decoded(_text(prop)) == "__proto__":
                return False
            seen += _text(prop) == p
            continue
        if prop.type != "pair":
            return False
        key = prop.child_by_field_name("key")
        value = prop.child_by_field_name("value")
        if key is None or key.type not in ("property_identifier", "string", "number") or value is None:
            return False
        if (_string_value(key) if key.type == "string" else decoded(_text(key))) == "__proto__":
            return False  # `__proto__: p` makes ``p`` the prototype, not a property
        if value.type == "identifier" and _text(value) == p:
            seen += 1
        elif not _plain_value(value):
            return False
    if seen != 1:
        return False
    return sum(
        1
        for n in _descendants(fn)
        if n.child_count == 0 and n.type != "property_identifier" and decoded(_text(n)) == p and n.id != param.id
    ) == 1


def _plain_value(value: Node) -> bool:
    """A literal, a name, or ``a.b.c`` on names: nothing that runs code of its own."""
    if value.type == "member_expression":
        if any(c.type in ("optional_chain", "?.") for c in value.children):
            return False
        prop = value.child_by_field_name("property")
        return prop is not None and prop.type == "property_identifier" and _plain_value(value.child_by_field_name("object"))
    return value.type in _PLAIN_VALUES


_EACH_OWNERS = frozenset({"test", "it", "describe"})


def _each_row(use: Node, path: str, root: Node) -> bool:
    """Whether ``use`` is an element of a row (or the row) of the table handed
    to ``test.each``/``it.each``/``describe.each``."""
    up = _outer(use).parent
    if up is not None and up.type == "array" and up.parent is not None and up.parent.type == "array":
        up = up.parent
    if up is None or up.type != "array":
        return False
    args = up.parent
    if args is None or args.type != "arguments" or _plain_arguments(args)[:1] != [up]:
        return False
    call = args.parent
    fn = call.child_by_field_name("function") if call is not None and call.type == "call_expression" else None
    if fn is None or fn.type != "member_expression" or _text(fn.child_by_field_name("property")) != "each":
        return False
    if not _runner_owner(fn.child_by_field_name("object"), root, _EACH_OWNERS):
        return False  # `describe.only.each`, on the runner's own name
    # The row reaches the test through the callback's parameter at its
    # position, which must be used only where a map is set up.
    row = _outer(use).parent
    index = _plain_arguments_of(row).index(_outer(use)) if row is not None and row.type == "array" and row != up else 0
    return _row_parameter_allowed(call, index, path, root)


def _plain_arguments_of(array: Node) -> list[Node]:
    return [c for c in array.named_children if c.type != "comment"]


_CALLBACKS = frozenset({"arrow_function", "function_expression", "function"})


def _row_parameter_allowed(each: Node, index: int, path: str, root: Node) -> bool:
    """``each(rows)(title, cb)``: ``cb``'s parameter at ``index`` is a plain
    name whose every use is a listed map's value or a dispatched creator's
    argument."""
    applied = _outer(each).parent
    if applied is None or applied.type != "call_expression" or applied.child_by_field_name("function") != _outer(each):
        return False
    args = applied.child_by_field_name("arguments")
    plain = _plain_arguments(args) if args is not None else []
    callback = plain[1] if len(plain) >= 2 else None
    if callback is None or callback.type not in _CALLBACKS:
        return False
    if callback.type != "arrow_function" and any(
        n.child_count == 0 and decoded(_text(n)) == "arguments" for n in _descendants(callback)
    ):
        return False  # `arguments[i]` reaches every row element
    single = callback.child_by_field_name("parameter")
    params = [single] if single is not None else _plain_arguments(callback.child_by_field_name("parameters") or callback)
    if index >= len(params):
        return True  # the row's element reaches no parameter
    param = params[index]
    if param.type in ("required_parameter", "optional_parameter"):
        if param.child_by_field_name("value") is not None:
            return False
        param = param.child_by_field_name("pattern")
    if param is None or param.type != "identifier":
        return False
    name = _text(param)
    if [b.id for b in _bindings(callback, name)] != [param.id]:
        return False
    body = callback.child_by_field_name("body")
    for leaf in _descendants(body) if body is not None else []:
        if leaf.child_count or leaf.type == "property_identifier" or decoded(_text(leaf)) != name:
            continue  # a property's name is not the parameter
        if _text(leaf) != name:
            return False
        if leaf.type == "shorthand_property_identifier" and name in ts_flag_maps.names():
            continue  # `{ featureToggles }`: a listed map's value
        if leaf.type != "identifier" or not (_map_value(leaf) or _dispatch_allowed(leaf, path, root)):
            return False
    return True


#: Every jest and vitest matcher that stores what it is given.
_SNAPSHOTS = (
    "toMatchSnapshot",
    "toMatchInlineSnapshot",
    "toMatchFileSnapshot",
    "toThrowErrorMatchingSnapshot",
    "toThrowErrorMatchingInlineSnapshot",
)
#: A relative module specifier in an import, a re-export, a `require` or an `import()`.
_SPECIFIER = re.compile(r"""(?:\bfrom\s*|\brequire\s*\(\s*|\bimport\s*\(\s*|\bimport\s+)(['"`])(\.{1,2}/[^'"`]*)\1""")


def _relative_imports(path: str, source: str) -> list[str]:
    """The checkout files ``source`` imports, re-exports or requires by a
    relative specifier, resolved like the bundler would."""
    found = []
    for match in _SPECIFIER.finditer(source):
        target = _resolve(path, match.group(2))
        if target is not None:
            found.append(target)
    return found


def _snapshot_test(path: str, source: str) -> bool:
    """Whether the test file may store what it renders: a snapshot matcher in
    it or in any other code file of the checkout (a setup file, a helper),
    a setup file this cannot read, or a stored snapshot beside it, would
    still spell the deleted entry."""
    if _setup_snapshots or any(matcher in source for matcher in _SNAPSHOTS):
        return True
    if _snapshot_files - {path}:
        return True  # a setup file or a helper, however it is reached
    for helper in _relative_imports(path, source):
        text = ts_flag_maps._read(helper) or ""
        if any(matcher in text for matcher in _SNAPSHOTS):
            return True
    return os.path.exists(os.path.join(os.path.dirname(path), "__snapshots__", os.path.basename(path) + ".snap"))


#: The run's checkout, set by :func:`proven`.
_repo_dir: str | None = None
#: Whether a setup file of the runner may store snapshots, set by :func:`proven`.
_setup_snapshots = False
#: The checkout's code files mentioning a snapshot matcher, set by :func:`proven`.
_snapshot_files: frozenset[str] = frozenset()
#: Whether a config may send an import elsewhere, set by :func:`judging`.
_remapped = False
#: The setup files the runner config names, by path, set by :func:`judging`.
_setup_code: dict[str, str] = {}
#: The checkout's mock-family calls and its spying files' whole-module
#: imports (:func:`_stand_ins`), set by :func:`judging`.
_mocks: list[tuple[str, str | None]] = []
_whole_imports: list[tuple[str, str | None]] = []
#: The checkout's code by path, set by :func:`judging`.
_code: dict[str, str] = {}
#: The packages the checkout installs and does not provide itself, set by :func:`judging`.
_listed: frozenset[str] = frozenset()
#: The checkout's ``compilerOptions.paths`` keys, a trailing ``*`` kept, set by :func:`judging`.
_path_aliases: tuple[str, ...] = ()

#: Node's built-in modules, by their first path segment.
_NODE_BUILTINS = frozenset(
    "assert async_hooks buffer child_process cluster console constants crypto dgram diagnostics_channel dns "
    "domain events fs http http2 https inspector module net os path perf_hooks process punycode querystring "
    "readline repl stream string_decoder sys timers tls trace_events tty url util v8 vm wasi worker_threads "
    "zlib".split()
)
_DEPENDENCY_KEYS = ("dependencies", "devDependencies", "peerDependencies", "optionalDependencies")


#: A yarn.lock entry's first package name: ``"@s/a@^1", @s/a@^2:`` or ``a@^1:``.
_YARN_ENTRY = re.compile(r'^"?((?:@[^@/\s"]+/)?[^@/\s"]+)@', re.M)
#: A yarn.lock descriptor (any of an entry's) for a package the checkout provides.
_YARN_LOCAL = re.compile(r'(?:^|[\s,"])((?:@[^@/\s",]+/)?[^@/\s",]+)@(?:npm:)?(?:workspace|file|link|portal):', re.M)
#: A dependency spec for a package the checkout provides.
_LOCAL_SPEC = ("workspace:", "file:", "link:", "portal:")


def _listed_packages(repo_dir: str) -> frozenset[str]:
    """Every package the checkout installs: one a ``package.json`` lists as a
    dependency of any kind, or one an npm or yarn lockfile installs (a
    hoisted transitive package resolves by name too), but none the checkout
    provides itself: a ``package.json``'s own name, a linked or workspace
    lock entry, a ``workspace:``, ``file:``, ``link:`` or ``portal:`` spec."""
    import json

    from flag_cleanup import wrapper_ts
    from flag_cleanup.piranha_runner import _SKIP_DIRS, checkout_root, source_files

    names: set[str] = set()
    own: set[str] = set()
    for lock in source_files(Path(checkout_root(repo_dir)), (".json", ".lock"), _SKIP_DIRS):
        text = ts_flag_maps._read(str(lock)) if lock.name in ("package-lock.json", "npm-shrinkwrap.json", "yarn.lock") else None
        if text is None:
            continue
        if lock.name == "yarn.lock":
            names.update(_YARN_ENTRY.findall(text))
            own.update(_YARN_LOCAL.findall(text))
            continue
        try:
            locked = json.loads(text)
        except ValueError:
            continue
        if not isinstance(locked, dict):
            continue
        packages = locked.get("packages")
        if isinstance(packages, dict):
            for key, entry in packages.items():
                if isinstance(key, str) and key.startswith("node_modules/") and "/node_modules/" not in key:
                    name = key[len("node_modules/"):]
                    names.add(name)
                    if isinstance(entry, dict) and (
                        entry.get("link") is True or str(entry.get("resolved", "")).startswith(_LOCAL_SPEC)
                        or str(entry.get("version", "")).startswith(_LOCAL_SPEC)
                    ):
                        own.add(name)
                elif isinstance(entry, dict) and isinstance(entry.get("name"), str):
                    own.add(entry["name"])  # a workspace package of the checkout
        dependencies = locked.get("dependencies")
        if isinstance(dependencies, dict):
            names.update(n for n in dependencies if isinstance(n, str))
    for config in wrapper_ts.config_files(repo_dir):
        if config.name != "package.json":
            continue
        try:
            manifest = json.loads(ts_flag_maps._read(str(config)) or "")
        except ValueError:
            continue  # an unreadable manifest refuses through the config check
        if not isinstance(manifest, dict):
            continue
        if isinstance(manifest.get("name"), str):
            own.add(manifest["name"])
        for key in _DEPENDENCY_KEYS:
            listed = manifest.get(key)
            if isinstance(listed, dict):
                for name, spec in listed.items():
                    if isinstance(name, str):
                        names.add(name)
                        if isinstance(spec, str) and spec.startswith(_LOCAL_SPEC):
                            own.add(name)
    return frozenset(names - own)


#: A tsconfig or jsconfig file name.
_TSCONFIG = re.compile(r"^[tj]sconfig(\.[^/]*)?\.json$")


def _jsonc(text: str) -> object:
    """Parse JSON with comments and trailing commas, as tsconfig allows."""
    import json

    out: list[str] = []
    i, n = 0, len(text)
    while i < n:
        c = text[i]
        if c == '"':
            j = i + 1
            while j < n and text[j] != '"':
                j += 2 if text[j] == "\\" else 1
            out.append(text[i : j + 1])
            i = j + 1
        elif text.startswith("//", i):
            j = text.find("\n", i)
            i = n if j < 0 else j
        elif text.startswith("/*", i):
            j = text.find("*/", i + 2)
            i = n if j < 0 else j + 2
        else:
            out.append(c)
            i += 1
    return json.loads(re.sub(r",(\s*[}\]])", r"\1", "".join(out)))


def _tsconfig_paths(repo_dir: str) -> tuple[str, ...] | None:
    """Every ``compilerOptions.paths`` key of the checkout's tsconfig and
    jsconfig files, through ``extends``; None when one of them, or a file it
    extends within the checkout, cannot be read. A base extended from a
    package the checkout does not hold is not read."""
    from flag_cleanup.piranha_runner import _SKIP_DIRS, checkout_root, source_files

    root = Path(checkout_root(repo_dir))
    keys: set[str] = set()
    seen: set[str] = set()

    def read(path: Path) -> bool:
        if str(path) in seen:
            return True
        seen.add(str(path))
        text = ts_flag_maps._read(str(path))
        if text is None:
            return False
        try:
            config = _jsonc(text)
        except ValueError:
            return False
        if not isinstance(config, dict):
            return False
        options = config.get("compilerOptions")
        paths = options.get("paths") if isinstance(options, dict) else None
        if isinstance(paths, dict):
            keys.update(k for k in paths if isinstance(k, str))
        bases = config.get("extends")
        for base in [bases] if isinstance(bases, str) else bases if isinstance(bases, list) else []:
            if not isinstance(base, str):
                return False
            if base.startswith("."):
                found = (path.parent / base).resolve()
                if not found.name.endswith(".json") and not found.exists():
                    found = found.with_name(found.name + ".json")
                if not read(found):
                    return False
            else:
                found = path.parent / "node_modules" / base
                if found.exists() and not read(found):
                    return False
        return True

    for config in source_files(root, (".json",), _SKIP_DIRS):
        if _TSCONFIG.match(config.name) and not read(config):
            return None
    return tuple(sorted(keys))


def _unlisted(spec: str) -> bool:
    """Whether a non-relative specifier may name a module of the checkout: it
    is neither a Node built-in nor a listed package (or a path inside one),
    so a package ``imports`` map, a ``paths`` alias or a resolver may send it
    anywhere, the creator's module included."""
    if spec.startswith("."):
        return False
    for key in _path_aliases:
        if spec == key or (key.endswith("*") and spec.startswith(key[:-1])):
            return True  # a `paths` alias goes before any package of that name
    if spec.startswith("node:"):
        return False
    parts = spec.split("/")
    package = "/".join(parts[:2]) if spec.startswith("@") else parts[0]
    if not spec.startswith("@") and package in _NODE_BUILTINS:
        return False
    return package not in _listed


def _setup_stores_snapshots(repo_dir: str, code: dict[str, str]) -> bool:
    """Whether a snapshot may be stored from code other than the test file
    itself: any other file of the checkout's code mentions a snapshot matcher
    (a setup file, or a helper reached by any spelling of an import), or a
    setup file the runner config names cannot be read (an option this cannot
    read, or a file outside the checkout's code, such as a package's)."""
    from flag_cleanup import wrapper_ts
    from flag_cleanup.piranha_runner import checkout_root

    tails = wrapper_ts.setup_files(repo_dir, skip_comments=True)
    if tails is None:
        return True
    for tail in tails:
        if not any(wrapper_ts._setup_file(p, frozenset({tail})) for p in code):
            if ts_flag_maps._read(os.path.join(checkout_root(repo_dir), tail)) is None:
                return True
    return False


def judging(repo_dir: str, code: dict[str, str], flag_key: str) -> None:
    """Set the checkout-wide facts the test-file judgements read: the
    checkout, where snapshots may be stored from, whether a config may send
    an import elsewhere, and the setup files' text."""
    global _repo_dir, _setup_snapshots, _snapshot_files, _remapped, _setup_code, _mocks, _whole_imports, _code
    global _listed, _path_aliases
    _repo_dir = repo_dir
    _setup_snapshots = False
    _snapshot_files = _matcher_files(code)
    _remapped = False
    _setup_code = {}
    _mocks, _whole_imports = [], []
    _code = code
    _listed = frozenset()
    _path_aliases = ()
    _named_only.cache_clear()
    if any(flag_key in text for text in code.values()):
        _setup_snapshots = _setup_stores_snapshots(repo_dir, code)
        _remapped = _remapping_config(repo_dir)
        _setup_code = _setup_sources(repo_dir, code)
        _mocks, _whole_imports = _stand_ins(code)
        _listed = _listed_packages(repo_dir)
        aliases = _tsconfig_paths(repo_dir)
        if aliases is None:
            _remapped = True
        else:
            _path_aliases = aliases


#: Runner and compiler config keys that may send an import, the creator's
#: included, to another module: Jest's `moduleNameMapper`, `resolver`,
#: `automock`, `moduleDirectories`, `modulePaths` and `roots`, a Vite/Vitest
#: or Babel `alias`.
_REMAPS = re.compile(r"\b(moduleNameMapper|alias|resolver|automock|moduleDirectories|modulePaths|roots)\b")
#: Babel's config files, whose `module-resolver` plugin takes an `alias`.
_BABEL_CONFIG = re.compile(r"^(babel\.config\.[cm]?[jt]s(on)?|\.babelrc(\.[cm]?[jt]s(on)?)?)$")


def _remapping_config(repo_dir: str) -> bool:
    """Whether a Jest, Vite, Vitest or Babel config of the checkout names a
    key that may remap an import, or one cannot be read."""
    import json

    from flag_cleanup import wrapper_ts
    from flag_cleanup.piranha_runner import _SKIP_DIRS, checkout_root, source_files

    configs = set(wrapper_ts.config_files(repo_dir))
    configs |= {
        p
        for p in source_files(Path(checkout_root(repo_dir)), (*wrapper_ts._CONFIG_SUFFIXES, ""), _SKIP_DIRS)
        if _BABEL_CONFIG.match(p.name)
    }
    for config in configs:
        text = ts_flag_maps._read(str(config))
        if text is None:
            return True
        if config.name == "package.json":
            try:
                manifest = json.loads(text)
            except ValueError:
                return True
            if not isinstance(manifest, dict):
                return True
            text = json.dumps([manifest.get("jest"), manifest.get("babel")])
        if _REMAPS.search(text):
            return True
    return False


def _setup_sources(repo_dir: str, code: dict[str, str]) -> dict[str, str]:
    """The text of every setup file the runner config names, among the checkout's code."""
    from flag_cleanup import wrapper_ts

    tails = wrapper_ts.setup_files(repo_dir, skip_comments=True) or frozenset()
    return {p: t for p, t in code.items() if wrapper_ts._setup_file(p, tails)}


#: The runners' calls that put a stand-in for a module in its place.
_MOCK_CALLS = frozenset(
    {"mock", "doMock", "unstable_mockModule", "setMock", "createMockFromModule", "enableAutomock"}
)
#: Text a file must hold to be scanned for a mock or a module held whole.
_MODULE_WORDS = re.compile(r"mock|Mock|spyOn|replaceProperty|\bjest\b|\bvi\b|\brequire\b|\bimport\b")


def _mock_call_name(call: Node) -> str | None:
    """``mock`` for ``jest.mock(…)``, ``vi.mock(…)``, ``jest['mock'](…)``, or
    the same call on any other owner (``j.mock`` after ``const j = jest``,
    ``globalThis.jest.mock``, a renamed import): a mock-family name, or None."""
    fn = call.child_by_field_name("function")
    if fn is None:
        return None
    if fn.type == "member_expression":
        name = _text(fn.child_by_field_name("property"))
    elif fn.type == "subscript_expression":
        index = fn.child_by_field_name("index")
        name = _string_value(index) if index is not None and index.type == "string" else None
    else:
        return None
    return name if name in _MOCK_CALLS else None


def _first_string(call: Node) -> str | None:
    """A call's first argument when it is a plain string, else None."""
    args = call.child_by_field_name("arguments")
    given = _plain_arguments(args) if args is not None else []
    return _string_value(given[0]) if given and given[0].type == "string" else None


def _loader_handed_on(require: Node) -> bool:
    """Whether ``require`` stands as a value, not as a call's callee or a
    member's owner: whoever gets it may load any module by any name."""
    up = require.parent
    if up is None:
        return False
    callee = up.child_by_field_name("function") if up.type == "call_expression" else None
    if callee is not None and callee.id == require.id:
        return False
    owner = up.child_by_field_name("object") if up.type == "member_expression" else None
    if owner is not None and owner.id == require.id:
        return False
    return up.type not in ("unary_expression",)  # `typeof require`


def _module_reference(call: Node) -> bool:
    """Whether a call takes a module by name and hands back the module whole
    or its path: ``require(…)``, ``import(…)`` or ``require.resolve(…)``."""
    fn = call.child_by_field_name("function")
    if fn is None:
        return False
    if fn.type == "import" or (fn.type == "identifier" and _text(fn) == "require"):
        return True
    return fn.type == "member_expression" and _text(fn) == "require.resolve"


def _stand_ins(code: dict[str, str]) -> tuple[list[tuple[str, str | None]], list[tuple[str, str | None]]]:
    """Across the checkout's code: every mock-family call, on any owner, as
    ``(file, its plain-string first argument or None)``, and every module a
    file takes whole or by path (a namespace or default import, ``require``,
    ``import()``, ``require.resolve``), as ``(file, specifier or None)``,
    whatever else the file calls: a module held whole can be patched."""
    mocks: list[tuple[str, str | None]] = []
    whole: list[tuple[str, str | None]] = []
    for path, text in code.items():
        if not _MODULE_WORDS.search(text):
            continue
        root = ts_syntax._parse(text, ts_flag_maps._language(path))
        for node in _descendants(root):
            if node.type == "identifier" and _text(node) == "require" and _loader_handed_on(node):
                whole.append((path, None))
            elif node.type == "call_expression":
                if _mock_call_name(node) is not None:
                    mocks.append((path, _first_string(node)))
                elif _module_reference(node):
                    whole.append((path, _first_string(node)))
            elif node.type == "import_statement":
                clause = next((c for c in node.named_children if c.type == "import_clause"), None)
                source = node.child_by_field_name("source")
                if clause is not None and source is not None and any(
                    c.type in ("namespace_import", "identifier") for c in clause.named_children
                ):
                    whole.append((path, _string_value(source)))
    return mocks, whole


@functools.lru_cache(maxsize=None)
def _named_only(target: str) -> bool:
    """Whether every string of the checkout's code that may name ``target``
    is the source of an import of named specifiers only, or of an
    ``export { … } from`` re-export, so nothing holds the module whole.
    Where a module is named (a loader's argument, an import's source), any
    specifier may name it but a relative one resolving elsewhere, a Node
    built-in or a listed package; elsewhere, a relative string resolving to
    it or a bare path ending so."""
    stem = os.path.splitext(os.path.basename(target))[0]
    word = os.path.basename(os.path.dirname(target)) if stem == "index" else stem
    for file, text in _code.items():
        if word not in text and not _MODULE_WORDS.search(text):
            continue
        root = ts_syntax._parse(text, ts_flag_maps._language(file))
        for node in _descendants(root):
            if node.type not in ("string", "template_string"):
                continue
            if node.type == "template_string":
                if any(c.type == "template_substitution" for c in node.named_children):
                    continue  # computed: a loader taking it refuses on its own
                value = _text(node)[1:-1]
            else:
                value = _string_value(node)
            if not value or _named_source(node):
                continue
            if _module_position(node):
                if _unlisted(value) or _names_module(value, file, target):
                    return False
            elif word in value and (value.startswith(".") or "/" in value.strip("/")):
                if _names_module(value, file, target):
                    return False
    return True


def _named_source(string: Node) -> bool:
    """Whether a string is the source of ``import { a, b as c } from …`` or
    ``export { a } from …``: named specifiers only, none of them ``default``."""
    up = string.parent
    if up is None or up.type not in ("import_statement", "export_statement"):
        return False
    if up.child_by_field_name("source") is None or up.child_by_field_name("source").id != string.id:
        return False
    if up.type == "import_statement":
        clause = next((c for c in up.named_children if c.type == "import_clause"), None)
        if clause is None or [c.type for c in clause.named_children] != ["named_imports"]:
            return False
        specs = [c for c in clause.named_children[0].named_children if c.type == "import_specifier"]
    else:
        clause = next((c for c in up.named_children if c.type == "export_clause"), None)
        if clause is None or any(c.type == "*" for c in up.children):
            return False
        specs = [c for c in clause.named_children if c.type == "export_specifier"]
    for spec in specs:
        name = spec.child_by_field_name("name")
        if name is None or (_string_value(name) if name.type == "string" else _text(name)) == "default":
            return False
    return True


def _names_module(spec: str, importer: str, target: str) -> bool:
    """Whether ``spec``, written in ``importer``, may name ``target``: a
    relative specifier resolving to it, or a bare one its path ends with
    (a root directory, `modulePaths` or `baseUrl` may resolve one so)."""
    if spec.startswith("."):
        found = _resolve(importer, spec)
        return found is not None and os.path.samefile(found, target)
    bare = spec.strip("/")
    if not bare:
        return False
    stem = os.path.splitext(target)[0]
    tails = {stem, target}
    if os.path.basename(stem) == "index":
        tails.add(os.path.dirname(stem))
    return any(t == bare or t.endswith("/" + bare) for t in tails)


def _creator_replaceable(path: str, root: Node, target: str, own_source: Node) -> bool:
    """Whether anything may put a stand-in for the creator's module in place:
    anywhere in the checkout's code, a mock-family call naming it (or naming a
    module by anything but a plain string), or the module taken whole or by
    path (or a module so taken by anything but a plain string); in the test
    file or a setup file, any
    other mention of it; a manual mock beside it; or a config that may remap
    the import."""
    if _remapped or not _named_only(target):
        return True
    for file, spec in _mocks:
        if spec is None or _names_module(spec, file, target) or _unlisted(spec):
            return True
    for file, spec in _whole_imports:
        if spec is None or (spec and (_names_module(spec, file, target) or _unlisted(spec))):
            return True
    stem = os.path.splitext(os.path.basename(target))[0]
    beside = os.path.join(os.path.dirname(target), "__mocks__")
    if os.path.isdir(beside) and any(os.path.splitext(n)[0] == stem for n in os.listdir(beside)):
        return True
    sources = [(path, root, own_source)]
    for setup, text in _setup_code.items():
        sources.append((setup, ts_syntax._parse(text, ts_flag_maps._language(setup)), None))
    for file, tree, skip in sources:
        for node in _descendants(tree):
            if node.type == "call_expression":
                fn = node.child_by_field_name("function")
                if (
                    fn is not None
                    and fn.type == "member_expression"
                    and _text(fn.child_by_field_name("object")) in ("jest", "vi")
                    and _text(fn.child_by_field_name("property")) in _MOCK_CALLS
                ):
                    args = node.child_by_field_name("arguments")
                    given = _plain_arguments(args) if args is not None else []
                    if not given or given[0].type != "string":
                        return True  # a module named by anything but a plain string
            if node.type == "string" and (skip is None or node.id != skip.id):
                value = _string_value(node)
                if value and (value.startswith(".") or _module_position(node)) and _names_module(value, file, target):
                    return True
    return False


def _module_position(string: Node) -> bool:
    """Whether a string names a module where it stands: an import's or an
    export's source, or the first argument of ``require``, ``import()`` or a
    ``jest.``/``vi.`` call. A bare test title naming nothing is not one."""
    up = string.parent
    if up is not None and up.type in ("import_statement", "export_statement", "import_require_clause"):
        return True
    if up is None or up.type != "arguments" or _plain_arguments(up)[:1] != [string]:
        return False
    call = up.parent
    fn = call.child_by_field_name("function") if call is not None and call.type == "call_expression" else None
    if fn is None:
        return False
    if fn.type in ("identifier", "import"):
        return _text(fn) in ("require", "import")
    if fn.type == "member_expression" and (
        _text(fn.child_by_field_name("property")) == "require" or _text(fn) == "require.resolve"
    ):
        return True
    return _mock_call_name(call) is not None or (
        fn.type == "member_expression" and _text(fn.child_by_field_name("object")) in ("jest", "vi", "require")
    )


def _matcher_files(code: dict[str, str]) -> frozenset[str]:
    """The code files that mention a snapshot matcher."""
    return frozenset(p for p, text in code.items() if any(m in text for m in _SNAPSHOTS))


def _spread_target_allowed(holder: Node, path: str, root: Node) -> bool:
    """Whether ``{ ...T, … }`` (``holder``) is a copy that is the flag map
    itself, which the ``flag-maps`` contract covers: a listed map's value.
    In a test file (the tool's test-file classifier), also fixture data handed
    to the store inside a runner's callback: the sole argument of an imported
    action creator that only wraps it, passed straight to ``dispatch``, or a
    test ``const`` used only in those positions or as ``.each`` rows; never in
    a file that stores snapshots or exports anything."""
    if _map_value(holder):
        return True
    source = root.text.decode("utf-8", errors="replace")  # root-text-ok: substring tests only
    if not ts_table_reads.is_test_path(path, source, _repo_dir) or _snapshot_test(path, source):
        return False
    if not _exports_nothing(root):
        return False  # it could hand a function holding the spread to app code
    if _dispatch_allowed(holder, path, root):
        return True
    declarator = _outer(holder).parent
    if declarator is None or declarator.type != "variable_declarator" or declarator.child_by_field_name("value") != _outer(holder):
        return False
    name = declarator.child_by_field_name("name")
    if name is None or name.type != "identifier" or not _single_test_const(declarator):
        return False
    if [b.id for b in _bindings(root, _text(name))] != [name.id]:
        return False
    for use in _descendants(root):
        if use.child_count or use.id == name.id or decoded(_text(use)) != _text(name):
            continue
        if use.type != "identifier" or not (
            _map_value(use) or _dispatch_allowed(use, path, root) or _each_row(use, path, root)
        ):
            return False
    return True


def _single_test_const(declarator: Node) -> bool:
    """A ``const`` of one declarator, not exported."""
    declaration = declarator.parent
    return (
        declaration is not None
        and declaration.type == "lexical_declaration"
        and any(c.type == "const" for c in declaration.children)
        and len([c for c in declaration.named_children if c.type == "variable_declarator"]) == 1
        and (declaration.parent is None or declaration.parent.type != "export_statement")
    )


def _stringified(node: Node, args: Node, flag_key: str, root: Node) -> bool:
    """``JSON.stringify(T)``, ``JSON.stringify(T, null[, space])`` or
    ``JSON.stringify(T, ['a', …][, space])`` with no string the flag's key,
    through the global ``JSON``: it prints nothing a reader could tell from
    the table without the entry."""
    call = args.parent
    fn = call.child_by_field_name("function") if call is not None and call.type == "call_expression" else None
    if fn is None or fn.type != "member_expression" or any(c.type in ("optional_chain", "?.") for c in fn.children):
        return False
    if any(c.type == "?." for c in call.children):
        return False
    owner, prop = fn.child_by_field_name("object"), fn.child_by_field_name("property")
    if owner is None or owner.type != "identifier" or _text(owner) != "JSON" or _text(prop) != "stringify":
        return False
    if _bindings(root, "JSON"):
        return False
    given = _plain_arguments(args)
    if not given or given[0] != node or len(given) > 3:
        return False
    if len(given) >= 2:
        replacer = given[1]
        if replacer.type == "array":
            for element in replacer.named_children:
                if element.type == "comment":
                    continue
                if element.type != "string" or _string_value(element) == flag_key:
                    return False
        elif replacer.type != "null":
            return False
    return len(given) < 3 or given[2].type in ("number", "string")


def _value_read(read: Node) -> bool:
    """Whether a subscript read is used as a value, not written, deleted or called."""
    climbed = ts_flag_maps._climb(read)
    return ts_flag_maps._use(climbed) is None


def _ancestors(node: Node):
    up = node.parent
    while up is not None:
        yield up
        up = up.parent


def proven(repo_dir: str, flag_key: str) -> list[Entry]:
    """Every flag entry of a defaults table the checkout cannot tell from its absence."""

    code: dict[str, str] = {}
    unparsed: list[str] = []
    for path in ts_flag_maps.listing(repo_dir):
        if path.endswith(ts_flag_maps.CODE_SUFFIXES):
            text = ts_flag_maps._read(path)
            if text is not None:
                code[path] = text
        elif path.endswith(ts_flag_maps.UNPARSED_SUFFIXES):
            unparsed.append(path)
    parsed: dict[str, Node] = {}

    def parse(path: str) -> Node:
        if path not in parsed:
            parsed[path] = ts_syntax._parse(code[path], ts_flag_maps._language(path))
        return parsed[path]

    judging(repo_dir, code, flag_key)
    found: list[Entry] = []
    for table_path, source in code.items():
        if flag_key not in source:
            continue
        root = parse(table_path)
        table_consts = _top_string_consts(root)
        tables = _tables(root, flag_key, table_consts)
        if not tables:
            continue
        module_escapes: list | None = None
        for name, _obj, entry, computed in tables:
            if any(name in decoded(ts_flag_maps._read(p) or name) for p in unparsed):
                continue
            ok = True
            for path, text in code.items():
                if name not in decoded(text):
                    continue
                tree = parse(path)
                for node in _descendants(tree):
                    if node.type in ("comment", "html_comment"):
                        continue
                    if node.type in ts_flag_maps._STRINGS and name in decoded(_text(node)):
                        if not ts_flag_maps._is_module_source(node, whole=node):
                            ok = False
                            break
                        continue
                    if node.child_count or decoded(_text(node)) != name:
                        continue
                    if _text(node) != name:
                        ok = False  # an escaped spelling of the name
                        break
                    if not _use_allowed(node, path, table_path, table_consts, flag_key, tree):
                        ok = False
                        break
                if not ok:
                    break
            if ok:
                # The table's module handed on whole (a namespace, a `require`,
                # a dynamic `import()`, a re-export) may reach the table by a
                # computed name, without spelling it.
                if module_escapes is None:
                    from flag_cleanup import cross_file_ts

                    module_escapes = cross_file_ts.constant_module_escapes(table_path, repo_dir)
                if module_escapes:
                    continue
                key_node = entry.child_by_field_name("key")
                spelled = _text(key_node.named_children[0]) if computed else flag_key
                found.append(
                    Entry(table_path, name, spelled, computed, entry.start_point[0] + 1, entry.start_byte, entry.end_byte)
                )
    return found


def rule_text(template: str, entries: list[Entry]) -> str:
    """One clone of the computed-key delete rule per proven entry, naming its
    table and its key constant. No filter asks for the constant's declaration:
    the key-constant rules run first and may already have deleted it, and the
    proof has already tied the name to the key."""
    blocks = ["[[rules]]" + part.rstrip("\n") for part in template.split("[[rules]]")[1:]]
    bodies = {
        kind: next(b for b in blocks if f'name = "{name}"' in b)
        for kind, name in (
            ("table", "delete_flag_keyed_defaults_entry"),
            ("assignment", "delete_flag_keyed_forced_entry"),
            ("pin", "delete_flag_keyed_pin_entry"),
        )
    }
    names = {
        "table": "delete_flag_keyed_defaults_entry",
        "assignment": "delete_flag_keyed_forced_entry",
        "pin": "delete_flag_keyed_pin_entry",
    }
    clones = []
    for index, entry in enumerate(sorted({(e.kind, e.table, e.key) for e in entries if e.computed})):
        kind, table, key = entry
        body = bodies[kind]
        name = names[kind]
        clone = body.replace("__DEFAULTS_TABLE__", table).replace("__DEFAULTS_KEY__", key).replace(
            f'name = "{name}"', f'name = "{name}__{index}"', 1
        )
        clones.append(clone + "\n")
    return "\n".join(clones)
