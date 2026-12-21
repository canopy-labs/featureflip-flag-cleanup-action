"""Computed-key pins of the flag in TEST files: ``featureToggles: { [KEY]: true }``.

A test's ``{ 'key': true }`` is a pin, and the entry rules strip it
(``rules/ts_entries.toml``). With the key in a constant, ``{ [KEY]: true }``,
no rule may delete it on the name alone, and under ``flag-maps`` an object
holding the key refuses the flag (:func:`ts_flag_maps.refusals`). In a test
file, such an object is a pin when it is handed to a known store or mock
setup, which reads it as a flag map, and nothing else:

* the value of a property named like a listed map (``featureToggles: {…}``),
  or the whole value assigned to or declaring such a name;
* the sole argument of an imported creator that only wraps it, whose result
  is the sole argument of ``<store>.dispatch(…)`` as a statement, run only by
  the test runner (:func:`ts_defaults_tables._dispatch_allowed`);
* a test ``const`` whose every use in its own scope is one of those, or a row
  (or a row's element) of ``test.each``/``it.each``/``describe.each``;
* the value of a property ``p`` of the object handed as the only argument to a
  same-file function whose first parameter destructures ``p`` (with or without
  a default), and whose every other use of ``p`` is a spread into an object of
  one of the first two kinds.

A file that may store snapshots (:func:`ts_defaults_tables._snapshot_test`),
or that exports anything, has no pins: a snapshot would still show the entry,
and app code could run the setup. Every member of the pin's
object must be a spread or a plain pair, the entry's value ``true`` or
``false``, and its key the flag's by binding (:func:`ts_forced_off._is_flag_key`).

A proven pin is an :class:`~ts_defaults_tables.Entry` of kind ``"pin"``: it
joins the run's proven entries, so its key constant counts as removed, the map
refusals leave it alone, and a clone of the template's pin block deletes it in
its file. The test rules (``ts_tests``, ``ts_branch_tests``) see it as the
literal pin it stands for (:func:`pin_key`).
"""

from __future__ import annotations

from collections.abc import Iterable

from tree_sitter import Node

from flag_cleanup import ts_flag_maps, ts_syntax, ts_table_reads
from flag_cleanup import ts_defaults_tables
from flag_cleanup.ts_defaults_tables import (
    Entry,
    _bindings,
    _dispatch_allowed,
    _each_row,
    _exports_nothing,
    _map_value,
    _outer,
    _single_test_const,
    _snapshot_test,
)
from flag_cleanup.ts_flag_maps import _text, decoded
from flag_cleanup.ts_forced_off import _PLAIN_MEMBERS, _is_flag_key, _key_consts

_FUNCTIONS = frozenset({"function_declaration", "generator_function_declaration"})
_SCOPES = frozenset({"statement_block", "program"})


def _scope(node: Node) -> Node | None:
    up = node.parent
    while up is not None and up.type not in _SCOPES:
        up = up.parent
    return up


def _leaves(scope: Node) -> list[Node]:
    return [n for n in ts_syntax._walk(scope) if n.child_count == 0]


def _setup(obj: Node, path: str, root: Node) -> bool:
    """A known store or mock setup reads ``obj`` as a flag map."""
    return _map_property(obj) or _dispatch_allowed(obj, path, root)


def _map_property(obj: Node) -> bool:
    """``obj`` is a listed map's value as a property's (``featureToggles: obj``)
    or a member's assigned (``state.featureToggles = obj``). A plain name
    declared or assigned like a map is no setup by its spelling: the object
    goes wherever the name does, so it passes only through its uses
    (:func:`_const_uses_allowed`)."""
    if not _map_value(obj):
        return False
    up = _outer(obj).parent
    if up.type == "variable_declarator":
        return False
    return not (up.type == "assignment_expression" and up.child_by_field_name("left").type == "identifier")


def _const_uses_allowed(obj: Node, path: str, root: Node) -> bool:
    """``obj`` is a test ``const``'s value, every use of which in its scope is
    a setup or an ``.each`` row."""
    outer = _outer(obj)
    declarator = outer.parent
    if declarator is None or declarator.type != "variable_declarator" or declarator.child_by_field_name("value") != outer:
        return False
    name = declarator.child_by_field_name("name")
    if name is None or name.type != "identifier" or not _single_test_const(declarator):
        return False
    scope = _scope(declarator)
    if scope is None:
        return False
    spelled = _text(name)
    bindings = [b for b in _bindings(root, spelled) if _contains(scope, b)]
    if [b.id for b in bindings] != [name.id]:
        return False
    listed = ts_flag_maps.names()
    for use in _leaves(scope):
        if use.id == name.id or decoded(_text(use)) != spelled:
            continue
        if use.type == "shorthand_property_identifier" and spelled in listed:
            continue  # `{ featureToggles }`: the map's own property
        if use.type != "identifier" or _text(use) != spelled:
            return False
        if not (_setup(use, path, root) or _each_row(use, path, root)):
            return False
    return True


def _contains(outer: Node, inner: Node) -> bool:
    return outer.start_byte <= inner.start_byte and inner.end_byte <= outer.end_byte


def _helper_property(obj: Node, path: str, root: Node) -> bool:
    """``obj`` is ``p: obj`` in the sole argument of a same-file function that
    destructures ``p`` and only spreads it into a setup."""
    outer = _outer(obj)
    pair = outer.parent
    if pair is None or pair.type != "pair" or pair.child_by_field_name("value") != outer:
        return False
    key = pair.child_by_field_name("key")
    if key is None or key.type != "property_identifier":
        return False
    prop = _text(key)
    argument = pair.parent
    args = argument.parent if argument is not None else None
    call = args.parent if args is not None else None
    if (
        argument is None
        or argument.type != "object"
        or args is None
        or args.type != "arguments"
        or [c for c in args.named_children if c.type != "comment"] != [argument]
        or call is None
        or call.type != "call_expression"
        or any(c.type in ("optional_chain", "?.") for c in call.children)
    ):
        return False
    callee = call.child_by_field_name("function")
    if callee is None or callee.type != "identifier":
        return False
    bindings = _bindings(root, _text(callee))
    if len(bindings) != 1 or bindings[0].parent is None or bindings[0].parent.type not in _FUNCTIONS:
        return False
    function = bindings[0].parent
    if function.parent is None or function.parent.type != "program":
        return False
    params = function.child_by_field_name("parameters")
    first = params.named_children[0] if params is not None and params.named_children else None
    if first is not None and first.type in ("required_parameter", "optional_parameter"):
        # TypeScript's grammar (the engine parses `.js` with TSX) wraps it.
        first = first.child_by_field_name("pattern")
    elif first is not None and first.type == "assignment_pattern":
        first = first.child_by_field_name("left")
    if first is None or first.type != "object_pattern":
        return False
    bound: Node | None = None
    for member in first.named_children:
        if member.type == "shorthand_property_identifier_pattern" and _text(member) == prop:
            bound = member
        elif member.type == "object_assignment_pattern":
            left = member.child_by_field_name("left")
            if left is not None and left.type == "shorthand_property_identifier_pattern" and _text(left) == prop:
                bound = left
        elif member.type == "pair_pattern":
            k = member.child_by_field_name("key")
            if k is not None and _text(k) == prop:
                return False  # renamed: keep the rule simple
    if bound is None:
        return False
    if [b.id for b in _bindings(function, prop)] != [bound.id]:
        return False
    body = function.child_by_field_name("body")
    uses = [n for n in ts_syntax._walk(body) if n.child_count == 0 and decoded(_text(n)) == prop] if body else []
    if not uses:
        return False
    for use in uses:
        if use.type != "identifier" or _text(use) != prop:
            return False
        spread = use.parent
        holder = spread.parent if spread is not None else None
        if spread is None or spread.type != "spread_element" or holder is None or holder.type != "object":
            return False
        if not _setup(holder, path, root):
            return False
    return True


def _allowed(obj: Node, path: str, root: Node) -> bool:
    return _setup(obj, path, root) or _const_uses_allowed(obj, path, root) or _helper_property(obj, path, root)


def entries(repo_dir: str, flag_key: str) -> list[Entry]:
    """Every proven computed-key pin of ``flag_key`` in the checkout's test files."""
    if not ts_flag_maps.names():
        return []
    code: dict[str, str] = {}
    for path in ts_flag_maps.listing(repo_dir):
        if path.endswith(ts_flag_maps.CODE_SUFFIXES):
            text = ts_flag_maps._read(path)
            if text is not None:
                code[path] = text
    parsed: dict[str, Node] = {}

    def parse(path: str) -> Node:
        if path not in parsed:
            parsed[path] = ts_syntax._parse(code[path], ts_flag_maps._language(path))
        return parsed[path]

    consts: dict[str, dict[str, str]] | None = None
    found: list[Entry] = []
    ts_defaults_tables.judging(repo_dir, code, flag_key)
    for path, text in code.items():
        if "[" not in text or not ts_table_reads.is_test_path(path, text, repo_dir) or _snapshot_test(path, text):
            continue
        root = parse(path)
        if not _exports_nothing(root):
            continue  # it could hand what it sets up to app code
        for pair in ts_syntax._walk(root):
            if pair.type != "pair":
                continue
            key = pair.child_by_field_name("key")
            value = pair.child_by_field_name("value")
            if key is None or key.type != "computed_property_name" or value is None or value.type not in ("true", "false"):
                continue
            obj = pair.parent
            if obj is None or obj.type != "object" or any(m.type not in _PLAIN_MEMBERS for m in obj.named_children):
                continue
            if consts is None:
                consts = _key_consts({p: t for p, t in code.items() if flag_key in t}, parse)
            spelled = _is_flag_key(key, path, root, flag_key, consts)
            if spelled is None or not _allowed(obj, path, root):
                continue
            found.append(
                Entry(path, "", spelled, True, pair.start_point[0] + 1, pair.start_byte, pair.end_byte, "pin")
            )
    return found


#: ``{name: {(len, hash) of a file's bytes}}`` of the pins this run proved, so
#: the test rules read ``[name]`` as the flag's key in those files only.
_pins: dict[str, frozenset[tuple[int, int]]] = {}
_pin_flag: str = ""


def proving(found: Iterable[Entry], flag_key: str) -> None:
    """Make ``found`` the pins the test rules see this run; ``[]`` clears them."""
    global _pins, _pin_flag
    by_name: dict[str, set[tuple[int, int]]] = {}
    for entry in found:
        try:
            with open(entry.path, "rb") as handle:
                data = handle.read()
        except OSError:
            continue
        by_name.setdefault(entry.key, set()).add((len(data), hash(data)))
    _pins = {name: frozenset(files) for name, files in by_name.items()}
    _pin_flag = flag_key if _pins else ""


def pin_key(key: Node, data: bytes) -> str | None:
    """The flag's key, when ``key`` is ``[NAME]`` of a pin this run proved in
    the file whose bytes are ``data``; ``None`` otherwise."""
    if not _pins or key.type != "computed_property_name":
        return None
    named = [c for c in key.named_children if c.type != "comment"]
    if len(named) != 1 or named[0].type != "identifier":
        return None
    files = _pins.get(_text(named[0]))
    if files is None or (len(data), hash(data)) not in files:
        return None
    return _pin_flag
