"""Accessors that return an object, written with the member holding the flag's value.

A hook such as ``useBooleanFlag('k')`` may return ``{ isReady, value }``. Its
result is an object, so the fold of a boolean read cannot touch it, and nothing
in the code says which member is the flag (``isReady`` and ``value`` are both
booleans). The ``accessors`` input says it: ``useBooleanFlag.value`` declares
that ``useBooleanFlag(KEY, …).value`` is the flag's value.

Such a name is never a boolean accessor: no generated rule folds a call of it.
This pass runs BEFORE every other judgement of the reads, on the customer's
bytes, and writes the run's literal marker (``<marker>(true)``, folded by
``replace_inlined_binding_marker_with_boolean_literal`` inside the cascade, and
refused by Gate 1 if one survives) in place of three shapes only:

1. ``H(KEY, …).member``, read (not written, called, deleted or chained);
2. ``{ member: x } = H(KEY, …)`` or ``{ member } = H(KEY, …)`` as a variable
   declarator, the member the pattern's only property, with no default and no
   type annotation: the same as ``x = H(KEY, …).member``;
3. ``const h = H(KEY, …)`` in a block (never exported or at the top of a
   file, where another file or a script's global could read ``h``) where
   every other spelling of ``h`` in the file is a read of ``h.member`` (as in
   1) inside that block, after the declaration: ``h`` then only ever stands
   for the member.

``KEY`` is the flag key as a plain string literal, the first argument. The
callee is a name or a chain of names (``this.flags.H``), and every other
argument is a literal or a name, since the whole call is dropped. Any other
call of ``H`` with the key (another member such as ``isReady``, the object
passed on, ``?.``, a test's ``renderHook``), or with a first argument that may
hold the key, in a file that spells the key, refuses the flag; so does a file
with ``with`` or ``eval``. Elsewhere in the checkout, a call whose key may be
held under a name another file declares (:func:`unread_keys`) refuses it too:
that read would stay while the others go. So does a test double answering
``H`` by key (:mod:`flag_cleanup.ts_key_stubs`) or a test driving its module.
"""

from __future__ import annotations

import os
from pathlib import Path
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field

from tree_sitter import Node

from flag_cleanup import mock_stubs, ts_new, ts_syntax

_declared: tuple[tuple[str, str], ...] = ()
_ready: tuple[tuple[str, str], ...] = ()


@contextmanager
def declaring(pairs: Iterable[tuple[str, str]], ready: Iterable[tuple[str, str]] = ()) -> Iterator[None]:
    """The ``(accessor, member)`` pairs of this run, and the ``(accessor,
    ready member)`` pairs of the ``ready-members`` input, for the scope."""
    global _declared, _ready
    previous = _declared, _ready
    _declared = tuple(pairs)
    names = {name for name, _member in _declared}
    _ready = tuple(pair for pair in ready if pair[0] in names)
    try:
        yield
    finally:
        _declared, _ready = previous


def declared() -> tuple[tuple[str, str], ...]:
    return _declared


def declared_ready() -> tuple[tuple[str, str], ...]:
    return _ready


_SUFFIXES = (".ts", ".mts", ".cts", ".tsx", ".js", ".jsx", ".mjs", ".cjs")
#: Arguments a dropped call may hold besides the key: nothing that runs code.
_INERT_ARGUMENTS = frozenset({"string", "number", "true", "false", "null", "undefined", "identifier"})
_JSX_NAMES = frozenset({"jsx_opening_element", "jsx_closing_element", "jsx_self_closing_element"})
#: Parents that make a member a destructuring TARGET (``({ a: h.value } = o)``,
#: ``[h.value] = xs``): a write, not a read.
_PATTERNS = frozenset(
    {"pair_pattern", "object_pattern", "array_pattern", "assignment_pattern", "rest_pattern", "array", "object", "pair", "spread_element"}
)
#: A first argument that cannot be the key: no key is a number or a keyword.
_NOT_A_KEY = frozenset({"number", "true", "false", "null", "undefined"})


def _text(node: Node) -> str:
    return node.text.decode("utf-8", "replace")


def _walk(node: Node) -> Iterator[Node]:
    stack = [node]
    while stack:
        current = stack.pop()
        yield current
        stack.extend(reversed(current.children))


def _language(path: str) -> str:
    if path.endswith(".tsx"):
        return "tsx"
    if path.endswith((".ts", ".mts", ".cts")):
        return "ts"
    return "js"


def _string_value(node: Node) -> str | None:
    """The value of a plain string literal (or a template with no substitution)."""
    if node.type == "string":
        if any(c.type == "escape_sequence" for c in node.named_children):
            return None
        return "".join(_text(c) for c in node.named_children if c.type == "string_fragment")
    if node.type == "template_string":
        if any(c.type != "string_fragment" for c in node.named_children):
            return None
        return "".join(_text(c) for c in node.named_children)
    return None


def _names_chain(node: Node) -> bool:
    """``a``, ``this``, ``a.b.c``: a callee whose evaluation does nothing."""
    while node.type == "member_expression":
        if any(c.type in ("optional_chain", "?.") for c in node.children):
            return False
        prop = node.child_by_field_name("property")
        if prop is None or prop.type != "property_identifier":
            return False
        node = node.child_by_field_name("object")
        if node is None:
            return False
    return node.type in ("identifier", "this")


def _callee_name(call: Node) -> str | None:
    fn = call.child_by_field_name("function")
    if fn is None:
        return None
    if fn.type == "identifier":
        return _text(fn)
    if fn.type == "member_expression":
        prop = fn.child_by_field_name("property")
        return _text(prop) if prop is not None else None
    return None


def _arguments(call: Node) -> list[Node]:
    args = call.child_by_field_name("arguments")
    return [a for a in (args.named_children if args is not None else []) if a.type != "comment"]


def _is_optional(member: Node) -> bool:
    return any(c.type in ("optional_chain", "?.") for c in member.children)


#: Wrappers that leave the value as it is: a read's position is judged above them.
_WRAPPERS = frozenset(
    {"parenthesized_expression", "as_expression", "satisfies_expression", "type_assertion", "non_null_expression"}
)
#: A node under one of these is a type, not a value (``typeof h.value``).
_TYPE_CONTEXTS = frozenset(
    {"type_query", "type_annotation", "type_arguments", "type_alias_declaration", "type_parameters", "implements_clause"}
)


def _in_type(node: Node) -> bool:
    current = node.parent
    while current is not None:
        if current.type in _TYPE_CONTEXTS:
            return True
        if current.type.endswith(("_statement", "_declaration")) or current.type == "program":
            return False
        current = current.parent
    return False


def _member_read(member: Node, wanted: str) -> bool:
    """Whether ``member`` is a plain read of ``<object>.<wanted>``: not optional,
    not written, deleted, called, chained further, a JSX tag name or a type,
    judged above any parentheses, casts and ``!`` around it."""
    if member.type != "member_expression" or _is_optional(member):
        return False
    prop = member.child_by_field_name("property")
    if prop is None or prop.type != "property_identifier" or _text(prop) != wanted:
        return False
    if _in_type(member):
        return False
    node = member
    while node.parent is not None and node.parent.type in _WRAPPERS:
        node = node.parent
    parent = node.parent
    if parent is None:
        return False
    kind = parent.type
    if kind in ("assignment_expression", "augmented_assignment_expression"):
        return parent.child_by_field_name("left") != node
    if kind == "update_expression" or kind in _JSX_NAMES:
        return False
    if kind in _PATTERNS and _in_assignment_target(node):
        return False
    if kind == "unary_expression":
        op = parent.child_by_field_name("operator")
        return op is not None and _text(op) != "delete"
    if kind == "call_expression":
        return parent.child_by_field_name("function") != node
    if kind in ("member_expression", "subscript_expression"):
        return parent.child_by_field_name("object") != node
    if kind == "for_in_statement":
        return parent.child_by_field_name("left") != node
    return True


def _in_assignment_target(node: Node) -> bool:
    """Whether ``node`` sits in the left side of an assignment or a ``for``
    head, through patterns, arrays and objects (which the grammar may use for
    an assignment target)."""
    current = node
    while current.parent is not None and current.parent.type in _PATTERNS:
        current = current.parent
    parent = current.parent
    if parent is None:
        return False
    if parent.type in ("assignment_expression", "augmented_assignment_expression", "for_in_statement"):
        return parent.child_by_field_name("left") == current
    return parent.type in ("variable_declarator", "required_parameter", "optional_parameter") and parent.child_by_field_name(
        "name" if parent.type == "variable_declarator" else "pattern"
    ) == current


@dataclass
class Plan:
    """What one file's reads come to: the edits, the reads rewritten, and why
    the flag must be refused (empty when it need not)."""

    edits: list[tuple[int, int, str]] = field(default_factory=list)
    rewritten: list[str] = field(default_factory=list)
    refusals: list[str] = field(default_factory=list)


def _line(node: Node) -> int:
    return node.start_point[0] + 1


def _shown(node: Node) -> str:
    text = ts_new.plain(" ".join(_text(node).split()))
    return text if len(text) <= 80 else text[:77] + "..."


def _bound_name_edits(
    call: Node, declarator: Node, member: str, values: dict[str, str], root: Node
) -> list[tuple[int, int, str]] | None:
    """Shape 3: ``const h = H(KEY)`` whose every other spelling is ``h.member``
    (or ``h.<ready member>``, when one is declared)."""
    name = declarator.child_by_field_name("name")
    holder = declarator.parent
    if (
        name is None
        or name.type != "identifier"
        or declarator.child_by_field_name("type") is not None
        or holder is None
        or holder.type != "lexical_declaration"
        or _text(holder.children[0]) != "const"
    ):
        return None
    scope = holder.parent
    # Only a binding local to a block: an exported or top-level `const` can be
    # read from another file (or, in a script, as a global), which this pass
    # never sees, so `h` must not become a boolean there.
    if scope is None or scope.type != "statement_block":
        return None
    spelled = _text(name)
    edits = [(call.start_byte, call.end_byte, values[member])]
    for node in _walk(root):
        if node.id == name.id or _text(node) != spelled:
            continue
        if node.type not in ("identifier", "shorthand_property_identifier", "shorthand_property_identifier_pattern", "type_identifier"):
            continue
        if node.type != "identifier":
            return None
        if not (scope.start_byte <= node.start_byte and node.end_byte <= scope.end_byte):
            return None
        if node.start_byte < declarator.end_byte:
            return None
        parent = node.parent
        if parent is None or parent.type != "member_expression" or parent.child_by_field_name("object") != node:
            return None
        read = next((m for m in values if _member_read(parent, m)), None)
        if read is None:
            return None
        edits.append((parent.start_byte, parent.end_byte, spelled if read == member else values[read]))
    return edits


def _destructured_edits(
    declarator: Node, values: dict[str, str], data: bytes
) -> list[tuple[int, int, str]] | None:
    """Shape 2: ``{ member: x } = H(KEY)`` or ``{ member } = H(KEY)``, and,
    with a ready member declared, ``{ member: x, isReady: y } = H(KEY)`` in
    either order, which becomes one declaration per name (so each is a
    literal binding of its own, which the fold inlines)."""
    pattern = declarator.child_by_field_name("name")
    if pattern is None or pattern.type != "object_pattern" or declarator.child_by_field_name("type") is not None:
        return None
    if any(c.type == "comment" for c in pattern.named_children):
        return None
    parts = list(pattern.named_children)
    if not parts or len(parts) > len(values):
        return None
    bound: list[tuple[str, str]] = []
    for part in parts:
        if part.type == "shorthand_property_identifier_pattern" and _text(part) in values:
            bound.append((_text(part), values[_text(part)]))
            continue
        if part.type != "pair_pattern":
            return None
        key, target = part.child_by_field_name("key"), part.child_by_field_name("value")
        if key is None or key.type != "property_identifier" or _text(key) not in values:
            return None
        if target is None or target.type != "identifier":
            return None
        bound.append((_text(target), values[_text(key)]))
    members = [
        _text(p) if p.type == "shorthand_property_identifier_pattern" else _text(p.child_by_field_name("key"))
        for p in parts
    ]
    if len(set(members)) != len(members):
        return None
    if len(bound) == 1:
        target, value = bound[0]
        return [(declarator.start_byte, declarator.end_byte, f"{target} = {value}")]
    # Two names: the whole declaration is rewritten, so it must hold this
    # declarator alone and stand as a statement of its own.
    holder = declarator.parent
    if (
        holder is None
        or holder.type not in ("lexical_declaration", "variable_declaration")
        or holder.parent is None
        or holder.parent.type not in ("statement_block", "program")
        or len([c for c in holder.named_children if c.type == "variable_declarator"]) != 1
        or any(c.type == "comment" for c in holder.named_children)
    ):
        return None
    keyword = _text(holder.children[0])
    end = ";" if _text(holder).rstrip().endswith(";") else ""
    line_start = data.rfind(b"\n", 0, holder.start_byte) + 1
    lead = data[line_start : holder.start_byte].decode("utf-8", "replace")
    # Code before it on the line: the declarations share that line, and in
    # semicolon-free code they need one between them.
    joint = "\n" + lead if not lead.strip() else (" " if end else "; ")
    text = joint.join(f"{keyword} {target} = {value}{end}" for target, value in bound)
    return [(holder.start_byte, holder.end_byte, text)]


def plan(
    source: str,
    path: str,
    flag_key: str,
    members: Iterable[tuple[str, str]],
    value: str,
    ready: Iterable[tuple[str, str]] = (),
    ready_value: str = "",
) -> Plan:
    """The edits that turn ``path``'s reads of ``flag_key`` through a declared
    member accessor into ``value`` (the marker call), and the refusals.
    ``ready`` names, per accessor, the member read as ``ready_value`` (the
    marker of ``true``)."""
    result = Plan()
    by_name = dict(members)
    ready_by_name = dict(ready)
    if not by_name or not any(name in source for name in by_name):
        return result
    root = ts_syntax._parse(source, _language(path))
    data = source.encode("utf-8")
    spells_key = flag_key in source
    for call in _walk(root):
        if call.type != "call_expression":
            continue
        name = _callee_name(call)
        if name not in by_name:
            continue
        member = by_name[name]
        values = {member: value}
        if name in ready_by_name:
            values[ready_by_name[name]] = ready_value
        args = _arguments(call)
        first = args[0] if args else None
        key = _string_value(first) if first is not None else None
        if key is None:
            if spells_key and first is not None and first.type not in _NOT_A_KEY:
                result.refusals.append(
                    f"line {_line(call)}: `{_shown(call)}` may read the flag through a key the run cannot read"
                )
            continue
        if key != flag_key:
            continue
        why = None
        if any(c.type in ("optional_chain", "?.") for c in call.children):
            why = "it is an optional call, which may not run at all"
        elif not _names_chain(call.child_by_field_name("function")):
            why = "its callee does work, which dropping the call would drop"
        elif any(a.type not in _INERT_ARGUMENTS for a in args[1:]):
            why = "an argument does work, which dropping the call would drop"
        edits: list[tuple[int, int, str]] | None = None
        parent = call.parent
        if why is None and parent is not None:
            if parent.type == "member_expression" and parent.child_by_field_name("object") == call:
                read = next((m for m in values if _member_read(parent, m)), None)
                if read is not None:
                    edits = [(parent.start_byte, parent.end_byte, values[read])]
            elif parent.type == "variable_declarator" and parent.child_by_field_name("value") == call:
                edits = _destructured_edits(parent, values, data)
                if edits is None:
                    edits = _bound_name_edits(call, parent, member, values, root)
        if edits is None:
            spelled = " or ".join(f"`.{m}`" for m in values)
            result.refusals.append(
                f"line {_line(call)}: `{_shown(call)}` is used other than by reading its {spelled} "
                f"({why or 'the declared member is the only part of the result a removal can fold'})"
            )
            continue
        result.edits.extend(edits)
        result.rewritten.append(_shown(parent if parent is not None else call))
    if result.edits:
        dynamic = _dynamic_scope(root)
        if dynamic is not None:
            result.refusals.append(f"line {_line(dynamic)}: `{_shown(dynamic)}` may read a name the rewrite changes")
            result.edits.clear()
    return result


def _dynamic_scope(root: Node) -> Node | None:
    """A ``with`` statement or a direct ``eval``: either can read ``h.value``
    by a name the parse does not show."""
    for node in _walk(root):
        if node.type == "with_statement":
            return node
        if node.type == "call_expression":
            fn = node.child_by_field_name("function")
            if fn is not None and fn.type == "identifier" and _text(fn) == "eval":
                return node
    return None


#: Where a string standing for the key is held under a name another file can
#: hand to the accessor (``const K = 'k'``, ``{ k: 'k' }``, an enum member, a
#: class field, an assignment).
_HOLDERS = frozenset(
    {"variable_declarator", "pair", "enum_assignment", "public_field_definition", "field_definition", "assignment_expression"}
)


def _holds_key(root: Node, flag_key: str) -> tuple[bool, bool]:
    """``(named, listed)``: whether the file holds the key as a named value
    (:data:`_HOLDERS`), and as an element of an array."""
    named = listed = False
    for node in _walk(root):
        if node.type not in ("string", "template_string") or _string_value(node) != flag_key:
            continue
        parent = node.parent
        while parent is not None and parent.type in _WRAPPERS:
            parent = parent.parent
        if parent is None:
            continue
        # A property NAME counts too: `Object.keys(o)`, `for (k in o)` hand it
        # on as a value.
        if parent.type in _HOLDERS:
            named = True
        elif parent.type == "array":
            listed = True
    return named, listed


def unread_keys(repo_dir: str, flag_key: str, names: Iterable[str]) -> dict[str, str]:
    """``{path: reason}`` for each call of a declared accessor, anywhere in the
    checkout, that may read ``flag_key`` through something this pass does not
    rewrite: a string with an escape, or a name, member or index read while
    some file holds the key as a named value (or, for an index, in an array).
    A file that spells the key is judged by :func:`plan` instead."""
    from flag_cleanup import source_index

    wanted = tuple(names)
    found: dict[str, str] = {}
    sources: dict[str, Node] = {}
    spelled: dict[str, bool] = {}
    for listed in source_index.files(repo_dir, _SUFFIXES):
        location = listed.path if listed.path.is_absolute() else Path(repo_dir) / listed.path
        try:
            text = location.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if flag_key in text or any(n in text for n in wanted):
            root = ts_syntax._parse(text, _language(str(location)))
            if flag_key in text and accessor_test(root, text, str(location), flag_key, wanted, repo_dir) is not None:
                # Its calls hand the key to the accessor as test data, and
                # what holds the key there reaches nothing else.
                continue
            sources[str(location)] = root
            spelled[str(location)] = flag_key in text
    named = listed_key = False
    for root in sources.values():
        n, l = _holds_key(root, flag_key)
        named, listed_key = named or n, listed_key or l
    for path, root in sources.items():
        if spelled[path]:
            continue
        for call in _walk(root):
            if call.type != "call_expression" or _callee_name(call) not in wanted:
                continue
            args = _arguments(call)
            first = args[0] if args else None
            if first is None or first.type in _NOT_A_KEY:
                continue
            if first.type in ("string", "template_string") and _string_value(first) is not None:
                continue
            if first.type == "string":
                held = True  # a string with an escape may spell the key
            elif first.type in ("identifier", "member_expression"):
                held = named
            else:
                held = named or listed_key  # an index read, a call, a template, a spread
            if held:
                found[path] = (
                    f"line {_line(call)}: `{_shown(call)}` may read the flag through a key held elsewhere, "
                    "which the run does not rewrite"
                )
                break
    return found


def _is_field(parent: Node, field_name: str, node: Node) -> bool:
    child = parent.child_by_field_name(field_name)
    return child is not None and child.start_byte == node.start_byte and child.end_byte == node.end_byte


#: Packages whose module mock replaces the LaunchDarkly transport of an
#: accessor (``vi.mock('launchdarkly-react-client-sdk', …)``).
_LD_SDKS = frozenset(
    {
        "launchdarkly-react-client-sdk",
        "launchdarkly-js-client-sdk",
        "launchdarkly-node-server-sdk",
        "@launchdarkly/js-client-sdk",
        "@launchdarkly/react-universal-sdk",
        "@launchdarkly/node-server-sdk",
    }
)
_TEST_RUNNERS = frozenset({"vi", "jest"})
#: Objects whose ``fetch`` is the global one.
_GLOBALS = frozenset({"globalThis", "global", "window", "self"})
#: Hooks a file-wide stub may sit in, at the top of the file.
_SETUP_HOOKS = frozenset({"beforeEach", "beforeAll"})
#: Test-declaring callees, by their root name (``it``, ``it.each(…)``, ``test.only``).
_TEST_CALLEES = frozenset({"it", "test"})


def _qualified(fn: Node | None) -> tuple[str, str] | None:
    """``(object, property)`` of ``a.b`` with ``a`` a plain name."""
    if fn is None or fn.type != "member_expression" or _is_optional(fn):
        return None
    obj, prop = fn.child_by_field_name("object"), fn.child_by_field_name("property")
    if obj is None or prop is None or obj.type != "identifier" or prop.type != "property_identifier":
        return None
    return _text(obj), _text(prop)


def _statement_expression(stmt: Node) -> Node | None:
    if stmt.type != "expression_statement":
        return None
    named = [c for c in stmt.named_children if c.type != "comment"]
    return named[0] if len(named) == 1 else None


#: Mock methods that install an implementation (the others, `mockName`,
#: `mockClear`, `mockRestore`, leave the real `fetch` running).
_INSTALLS = frozenset(
    {
        "mockImplementation",
        "mockImplementationOnce",
        "mockResolvedValue",
        "mockResolvedValueOnce",
        "mockRejectedValue",
        "mockRejectedValueOnce",
        "mockReturnValue",
        "mockReturnValueOnce",
    }
)


def _mentions_fetch(node: Node) -> bool:
    """Whether ``node`` names ``fetch`` anywhere (``globalThis.fetch``, a bare
    ``fetch``): a fake that may hand the call to the real one."""
    return any(
        n.type in ("identifier", "property_identifier", "shorthand_property_identifier") and _text(n) == "fetch"
        for n in _walk(node)
    )


def _fetch_stub(stmt: Node) -> bool:
    """``vi.stubGlobal('fetch', <fake>)``, ``vi.spyOn(globalThis,
    'fetch').mockResolvedValue(…)`` (an implementation-installing method,
    :data:`_INSTALLS`; also ``jest.``, with ``global``/``window``/``self``),
    or ``globalThis.fetch = <fake>`` as a statement of its own; nothing in it
    may name ``fetch`` but the stubbed slot."""
    expr = _statement_expression(stmt)
    if expr is None:
        return False
    if expr.type == "assignment_expression":
        left = _qualified(expr.child_by_field_name("left"))
        return (
            left is not None
            and left[0] in _GLOBALS
            and left[1] == "fetch"
            and _fake_function(expr.child_by_field_name("right"))
        )
    node = expr
    installed = False
    while node is not None and node.type == "call_expression":
        fn = node.child_by_field_name("function")
        pair = _qualified(fn)
        args = _arguments(node)
        if pair is not None and pair[0] in _TEST_RUNNERS:
            if pair[1] == "stubGlobal" and len(args) == 2 and _string_value(args[0]) == "fetch":
                return _fake_function(args[1])
            if (
                pair[1] == "spyOn"
                and len(args) == 2
                and args[0].type == "identifier"
                and _text(args[0]) in _GLOBALS
                and _string_value(args[1]) == "fetch"
            ):
                return installed
        if fn is not None and fn.type == "member_expression":
            prop = fn.child_by_field_name("property")
            if prop is not None and _text(prop) in _INSTALLS:
                if any(_mentions_fetch(a) for a in args):
                    return False
                installed = True
            node = fn.child_by_field_name("object")
        else:
            node = None
    return False


def _fake_function(node: Node | None) -> bool:
    """A value standing in for ``fetch`` that never calls it: a function
    written in place, or ``vi.fn()``/``jest.fn()`` with no argument or one
    such function (with any ``.mock…`` chained), none of it naming ``fetch``;
    or a name every declaration of which is a ``const`` of one. A name kept
    aside (the real ``fetch``) is not one."""
    if node is None or _mentions_fetch(node):
        return False
    if node.type in ("arrow_function", "function_expression", "function"):
        return True
    if node.type == "identifier":
        # `const fetched = vi.fn()…; vi.stubGlobal('fetch', fetched)`: every
        # declaration of the name in the file is a `const` of a fake.
        root = node
        while root.parent is not None:
            root = root.parent
        spelled = _text(node)
        declarators = [
            d
            for d in _walk(root)
            if d.type == "variable_declarator"
            and (n := d.child_by_field_name("name")) is not None
            and n.type == "identifier"
            and _text(n) == spelled
        ]
        rebound = any(
            (d.type in ("required_parameter", "optional_parameter") and _text(d.child_by_field_name("pattern") or d) == spelled)
            or (d.type == "arrow_function" and (p := d.child_by_field_name("parameter")) is not None and _text(p) == spelled)
            or (d.type == "formal_parameters" and any(_text(c) == spelled for c in d.named_children))
            for d in _walk(root)
        )
        return (
            not rebound
            and bool(declarators)
            and all(d.parent is not None and d.parent.type == "lexical_declaration" and _text(d.parent.children[0]) == "const" for d in declarators)
            and all(
                (v := d.child_by_field_name("value")) is not None and v.type != "identifier" and _fake_function(v)
                for d in declarators
            )
        )
    while node is not None and node.type == "call_expression":
        fn = node.child_by_field_name("function")
        pair = _qualified(fn)
        if pair is not None and pair[0] in _TEST_RUNNERS and pair[1] == "fn":
            args = _arguments(node)
            return not args or (
                len(args) == 1 and args[0].type in ("arrow_function", "function_expression", "function")
            )
        node = fn.child_by_field_name("object") if fn is not None and fn.type == "member_expression" else None
    return False


def _sdk_mock(stmt: Node) -> bool:
    """``vi.mock('<LaunchDarkly SDK>', …)`` / ``jest.mock(…)`` as a statement."""
    expr = _statement_expression(stmt)
    if expr is None or expr.type != "call_expression":
        return False
    pair = _qualified(expr.child_by_field_name("function"))
    args = _arguments(expr)
    if not (pair is not None and pair[0] in _TEST_RUNNERS and pair[1] == "mock" and args):
        return False
    if _string_value(args[0]) not in _LD_SDKS:
        return False
    # A factory handed the original module (`async (importOriginal) => …`)
    # may hand back the real SDK, whole or in part.
    factory = args[1] if len(args) > 1 else None
    if factory is not None:
        if factory.type not in ("arrow_function", "function_expression", "function"):
            return False
        params = factory.child_by_field_name("parameters")
        if factory.child_by_field_name("parameter") is not None or (
            params is not None and any(c.type != "comment" for c in params.named_children)
        ):
            return False
    return True


#: Calls that take a module mock back (``vi.unmock(…)``): the SDK may run.
_UNMOCKS = frozenset({"unmock", "doUnmock", "dontMock", "deepUnmock"})


def _callback_statements(call: Node) -> list[Node]:
    """The top-level statements of a call's last callback argument (an
    expression body counts as one statement-like node)."""
    args = _arguments(call)
    if not args or args[-1].type not in ("arrow_function", "function_expression", "function"):
        return []
    body = args[-1].child_by_field_name("body")
    if body is None:
        return []
    if body.type == "statement_block":
        return [c for c in body.named_children if c.type != "comment"]
    return []


def _file_wide_transport(root: Node) -> bool:
    """A transport mock that holds for every test of the file: a LaunchDarkly
    SDK module mock or a ``fetch`` stub at the top of the file, or a ``fetch``
    stub in a top-level ``beforeEach``/``beforeAll``."""
    for stmt in root.named_children:
        if _sdk_mock(stmt) or _fetch_stub(stmt):
            return True
        expr = _statement_expression(stmt)
        if expr is not None and expr.type == "call_expression":
            fn = expr.child_by_field_name("function")
            if fn is not None and fn.type == "identifier" and _text(fn) in _SETUP_HOOKS:
                if any(_fetch_stub(inner) for inner in _callback_statements(expr)):
                    return True
    return False


def _test_root(call: Node) -> bool:
    """Whether ``call`` declares a test: its callee's root name is ``it`` or
    ``test`` (``it(…)``, ``it.only(…)``, ``it.each(…)(…)``)."""
    fn = call.child_by_field_name("function")
    while fn is not None:
        if fn.type == "identifier":
            return _text(fn) in _TEST_CALLEES
        if fn.type == "member_expression":
            fn = fn.child_by_field_name("object")
        elif fn.type == "call_expression":
            fn = fn.child_by_field_name("function")
        else:
            return False
    return False


def _stubbed_before(call: Node) -> bool:
    """A ``fetch`` stub earlier in the body of the test that runs ``call``."""
    node = call
    while node.parent is not None:
        parent = node.parent
        if parent.type == "statement_block" and parent.parent is not None:
            function = parent.parent
            holder = function.parent
            if (
                function.type in ("arrow_function", "function_expression", "function")
                and holder is not None
                and holder.type == "arguments"
                and holder.parent is not None
                and holder.parent.type == "call_expression"
                and _test_root(holder.parent)
            ):
                for stmt in parent.named_children:
                    if stmt.start_byte >= node.start_byte:
                        return False
                    if _fetch_stub(stmt):
                        return True
                return False
        node = parent
    return False


def _hook_return(call: Node) -> bool:
    """``renderHook(() => H(…), …)``: ``call`` is the expression body of the
    first argument of a ``renderHook`` call."""
    arrow = call.parent
    if arrow is None or arrow.type != "arrow_function" or not _is_field(arrow, "body", call):
        return False
    holder = arrow.parent
    if holder is None or holder.type != "arguments":
        return False
    named = [c for c in holder.named_children if c.type != "comment"]
    if not named or named[0].id != arrow.id:
        return False
    outer = holder.parent
    if outer is None or outer.type != "call_expression":
        return False
    fn = outer.child_by_field_name("function")
    return fn is not None and fn.type == "identifier" and _text(fn) == "renderHook"


#: Packages an accessor test may import besides the files it names
#: relatively: test runners, test libraries and React itself, none of which
#: can render a component of the checkout that reads the flag.
_TEST_PACKAGES = frozenset({"react", "react-dom", "vitest", "jest", "@jest/globals"})
#: Test-runner calls that load a module of the checkout (``vi.importActual('./P')``).
_RUNNER_LOADERS = frozenset({"importActual", "importMock", "requireActual", "requireMock"})
_TEST_SCOPES = ("@testing-library/", "@vitest/")


def _package_allowed(spec: str) -> bool:
    if spec in _LD_SDKS or spec in _TEST_PACKAGES or spec.startswith(_TEST_SCOPES):
        return True
    return spec.split("/", 1)[0] in _TEST_PACKAGES


def _relative_targets(path: str, spec: str) -> list[Path]:
    """The files a relative specifier may name, as the module resolvers try them."""
    base = Path(path).parent / spec
    found = [base] if base.is_file() else []
    stem = base
    if base.suffix in (".js", ".jsx", ".mjs", ".cjs"):
        stem = base.with_suffix("")
    for suffix in _SUFFIXES:
        candidate = stem.with_name(stem.name + suffix)
        if candidate.is_file():
            found.append(candidate)
    if base.is_dir():
        found.extend(c for c in (base / f"index{suffix}" for suffix in _SUFFIXES) if c.is_file())
    return found


def _imports_hold_no_key(root: Node, path: str, flag_key: str, repo_dir: str | None) -> bool:
    """Every module the test loads is a whitelisted test package that is a
    third-party dependency (:func:`_third_party`), or a file of the checkout
    whose closure (:func:`_closure_holds_no_key`) never spells the key, so the
    test drives no code whose read of the flag the run folds (a component
    asserting a branch the stub chose); a type-only import loads nothing.
    ``require``, ``import()``, the runner's own loaders and unmocking refuse."""
    for node in _walk(root):
        if node.type == "call_expression":
            fn = node.child_by_field_name("function")
            if fn is not None and (fn.type == "import" or (fn.type == "identifier" and _text(fn) == "require")):
                return False
            pair = _qualified(fn)
            if pair is not None and pair[0] in _TEST_RUNNERS and (pair[1] in _RUNNER_LOADERS or pair[1] in _UNMOCKS):
                return False
    for spec in _specifiers(root):
        if spec is None:
            return False
        if spec.startswith("."):
            if not _closure_holds_no_key(path, spec, flag_key, repo_dir):
                return False
        elif not (_package_allowed(spec) and _third_party(path, spec, repo_dir)):
            return False
    return True


#: How many files of the checkout a test's imports may reach before the walk
#: gives up (and the test is not left in place).
_CLOSURE_CAP = 200
#: Dependency versions that point into the checkout.
_LOCAL_VERSIONS = ("workspace:", "file:", "link:", "portal:")
_DEPENDENCY_FIELDS = ("dependencies", "devDependencies", "peerDependencies", "optionalDependencies")


def _package_name(spec: str) -> str | None:
    parts = spec.split("/")
    if spec.startswith("@"):
        return "/".join(parts[:2]) if len(parts) >= 2 and parts[0] != "@" and parts[1] else None
    return parts[0] or None


def _third_party(reader: str, spec: str, repo_dir: str | None) -> bool:
    """Whether bare ``spec`` can only be a third-party package for
    ``reader``: no ``tsconfig``/``jsconfig`` ``paths`` or ``baseUrl`` can read
    it as a file (:func:`cross_file_ts.names_package`), no ``package.json`` of
    the checkout is named like it (a workspace package), and the nearest
    ``package.json`` from the reader up that lists it, under any dependency
    field, gives it a version that is not ``workspace:``/``file:``/``link:``/
    ``portal:``. A ``node:`` built-in is one. Anything unreadable is not."""
    if spec.startswith("node:"):
        return True
    if repo_dir is None or spec.startswith(("#", "/")):
        return False
    name = _package_name(spec)
    if name is None:
        return False
    from flag_cleanup import cross_file_ts, ts_async_reads

    top = Path(repo_dir).resolve()
    try:
        if name in ts_async_reads._workspace_packages(top):
            return False
        if not cross_file_ts.names_package(reader, spec, repo_dir):
            return False
        folder = Path(reader).resolve().parent
        for directory in (folder, *folder.parents):
            manifest = directory / "package.json"
            if manifest.is_file():
                data = ts_async_reads._manifest(manifest) or {}
                versions = [
                    data[f][name] for f in _DEPENDENCY_FIELDS if isinstance(data.get(f), dict) and name in data[f]
                ]
                if versions:
                    return all(isinstance(v, str) and not v.startswith(_LOCAL_VERSIONS) for v in versions)
            if directory == top or directory.parent == directory:
                return False
    except (OSError, ValueError):
        return False
    return False


def _closure_holds_no_key(path: str, spec: str, flag_key: str, repo_dir: str | None) -> bool:
    """Every file ``spec`` reaches through value imports, re-exports,
    ``require`` and ``import()`` (followed transitively) exists and does not
    spell the key: none can read the flag through a constant it declares
    (which spells the key) or a literal. A bare specifier on the way must be
    a third-party dependency (:func:`_third_party`): a path alias, a
    workspace package or a computed specifier refuses, since the walk cannot
    see what it loads."""
    seen: set[Path] = set()
    pending = [(path, spec)]
    while pending:
        origin, wanted = pending.pop()
        targets = _relative_targets(origin, wanted)
        if not targets:
            return False
        for target in targets:
            resolved = target.resolve()
            if resolved in seen:
                continue
            seen.add(resolved)
            if len(seen) > _CLOSURE_CAP:
                return False
            try:
                text = target.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                return False
            if flag_key in text:
                return False
            if not target.name.endswith(_SUFFIXES):
                continue
            for nested in _specifiers(ts_syntax._parse(text, _language(str(target)))):
                if nested is None:
                    return False
                if nested.startswith("."):
                    pending.append((str(target), nested))
                elif not _third_party(str(target), nested, repo_dir):
                    return False
    return True


def _specifiers(root: Node) -> Iterator[str | None]:
    """The specifiers a module loads values from: imports (not ``import
    type``), re-exports, ``require`` and ``import()``; None for one that is
    not a plain string."""
    for node in _walk(root):
        spec_node: Node | None = None
        if node.type in ("import_statement", "export_statement"):
            if any(c.type == "type" for c in node.children):
                continue
            spec_node = node.child_by_field_name("source")
            if spec_node is None:
                continue
        elif node.type == "call_expression":
            fn = node.child_by_field_name("function")
            if fn is None or not (fn.type == "import" or (fn.type == "identifier" and _text(fn) == "require")):
                continue
            args = _arguments(node)
            if not args:
                yield None
                continue
            spec_node = args[0]
        else:
            continue
        yield _string_value(spec_node)


def accessor_test(
    root: Node, source: str, path: str, flag_key: str, names: Iterable[str], repo_dir: str | None = None
) -> str | None:
    """Why ``path`` is a test of a declared accessor ITSELF that passes the
    key as test data with the transport mocked, so it is left in place; None
    when it is not (user ruling 2026-12-04). Whitelisted, all of:

    - a test file (an ``it``/``test``/``describe`` with a title) with no
      ``export``, so nothing it declares is read elsewhere;
    - every call of a declared accessor is ``renderHook(() => H(…))``;
    - every string that is the key is the first argument of such a call, the
      value of a ``const`` declaring a name, or a property name
      (``{ 'k': true }``), and every use of such a name is the first argument
      of such a call or a computed property name (``{ [flag]: true }``);
    - the transport is mocked for each such call: a LaunchDarkly SDK module
      mock or a ``fetch`` stub for the whole file, or a ``fetch`` stub earlier
      in the test that runs it;
    - it loads only test packages that are third-party dependencies and files
      whose import closure never spells the key and reaches no path alias or
      workspace package (:func:`_imports_hold_no_key`), so it renders nothing
      the run folds; it never unmocks a module.
    """
    from flag_cleanup import ts_tests

    wanted = frozenset(names)
    language = _language(path)
    if not ts_tests.is_test_file(source, language):
        return None
    calls: list[Node] = []
    holders: dict[str, int] = {}
    keys: list[Node] = []
    for node in _walk(root):
        if node.type in ("export_statement", "with_statement"):
            return None
        if node.type == "call_expression" and _callee_name(node) in wanted:
            calls.append(node)
        elif node.type in ("string", "template_string") and _string_value(node) == flag_key:
            keys.append(node)
    if not calls:
        return None
    hook_args: set[int] = set()
    for call in calls:
        if not _hook_return(call):
            return None
        args = _arguments(call)
        if args:
            hook_args.add(args[0].id)
    for key in keys:
        parent = key.parent
        if key.id in hook_args:
            continue
        if parent is not None and parent.type == "pair" and _is_field(parent, "key", key):
            continue
        if (
            parent is not None
            and parent.type == "variable_declarator"
            and _is_field(parent, "value", key)
            and parent.parent is not None
            and parent.parent.type == "lexical_declaration"
            and _text(parent.parent.children[0]) == "const"
            and (name := parent.child_by_field_name("name")) is not None
            and name.type == "identifier"
        ):
            holders[_text(name)] = name.id
            continue
        return None
    for node in _walk(root):
        if node.type not in ("identifier", "shorthand_property_identifier", "shorthand_property_identifier_pattern"):
            continue
        spelled = _text(node)
        if spelled not in holders or node.id == holders[spelled]:
            continue
        if node.type != "identifier":
            return None
        if node.id in hook_args:
            continue
        if node.parent is not None and node.parent.type == "computed_property_name":
            continue
        return None
    if not _file_wide_transport(root) and not all(_stubbed_before(call) for call in calls):
        return None
    if not _imports_hold_no_key(root, path, flag_key, repo_dir):
        return None
    accessor = _callee_name(calls[0])
    return (
        f"a test of `{accessor}` itself, which hands it the key as test data with its transport mocked; "
        "its calls were left in place, and the key stays in this file"
    )


def apply_edits(source: str, edits: list[tuple[int, int, str]]) -> str:
    data = source.encode("utf-8")
    ordered = sorted(edits, key=lambda e: (e[0], e[1]), reverse=True)
    for (start, _end), (_s, previous_end) in zip(
        [(s, e) for s, e, _ in ordered], [(s, e) for s, e, _ in ordered[1:]]
    ):
        if previous_end > start:
            raise ValueError("two member reads overlap")
    for start, end, text in ordered:
        data = data[:start] + text.encode("utf-8") + data[end:]
    return data.decode("utf-8")


@dataclass
class Prepass(mock_stubs.Prepass):
    """Rewrites each declared member read before anything judges the reads, and
    owns the undo. ``refused`` is ``{path: reason}``: the run refuses the flag."""

    members: tuple[tuple[str, str], ...] = ()
    #: ``(accessor, ready member)`` pairs of the ``ready-members`` input.
    ready: tuple[tuple[str, str], ...] = ()
    marker: str = ""
    refused: dict[str, str] = field(default_factory=dict)
    removed_a_read: bool = False
    #: path -> why the file was left in place (:func:`accessor_test`).
    left: dict[str, str] = field(default_factory=dict)

    def apply(self, paths: list[str]) -> None:
        from flag_cleanup import ts_key_stubs

        value = f"{self.marker}({'true' if self.treatment else 'false'})"
        ready_value = f"{self.marker}(true)"
        names = tuple(name for name, _member in self.members)
        planned: dict[str, tuple[str, str, Plan]] = {}
        for path in paths:
            if not path.endswith(_SUFFIXES):
                continue
            try:
                source = mock_stubs._read_exact(path)
            except (OSError, UnicodeDecodeError):
                continue
            stubs = ts_key_stubs.refusals(source, _language(path), self.flag_key, names, path) if self.flag_key in source else []
            if self.flag_key in source:
                why = accessor_test(
                    ts_syntax._parse(source, _language(path)), source, path, self.flag_key, names, self.repo_dir
                )
                if why is not None:
                    if stubs:
                        self.refused[path] = "; ".join(stubs)
                    else:
                        self.left[path] = why
                    continue
            if self.marker in source:
                self.refused[path] = f"the file already holds `{self.marker}`, which the removal writes"
                continue
            found = plan(source, path, self.flag_key, self.members, value, self.ready, ready_value)
            if found.refusals or stubs:
                self.refused[path] = "; ".join([*found.refusals, *stubs])
                continue
            if found.edits:
                planned[path] = (source, apply_edits(source, found.edits), found)
        if not self.refused and planned and self.repo_dir is not None:
            self.refused.update(unread_keys(self.repo_dir, self.flag_key, names))
        if self.refused:
            return
        for path, (source, rewritten, found) in planned.items():
            key = os.path.abspath(path)
            self.spelled[key] = path
            self.originals[key] = source
            self.removals[key] = [mock_stubs.Removal("member read", text) for text in found.rewritten]
            self.edited[key] = rewritten
            mock_stubs._write_exact(path, rewritten)
            self.removed_a_read = True

    def report(self, repo_dir: str) -> tuple[tuple[str, str, str], ...]:
        return ()

    def left_rows(self, repo_dir: str, listed: Iterable[str] = ()) -> tuple[tuple[str, str], ...]:
        """``(path, reason)`` for each accessor test left in place, for
        :attr:`~flag_cleanup.piranha_runner.TransformOutcome.kept`, except a
        path another pass already lists there (``listed``): one row a file."""
        already = set(listed)
        rows = ((os.path.relpath(path, repo_dir), why) for path, why in sorted(self.left.items()))
        return tuple(row for row in rows if row[0] not in already)
