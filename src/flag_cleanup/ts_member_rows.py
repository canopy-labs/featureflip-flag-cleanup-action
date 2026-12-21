"""A factory's members tested generically: ``describe.each([...names])``.

A wrapper's own tests are sometimes written once for every member::

    describe.each(["isA", "isB"])("%s", (method) => {
      it("forwards", async () => {
        const flags = buildFlags({ isEnabled: vi.fn().mockResolvedValue(true) });
        expect(await flags[method]("u")).toBe(true);
      });
    });

The computed member ``[method]`` is not a call this run can prove, and the
member names are strings, so every member named there used to stay. When the
statement is exactly the shape below, the row naming a removed member is cut
(the whole statement, when it was the last row) and the rows left are about
other members.

The rule is a WHITELIST of positions. Anything this module does not recognise
is not a row, and the name stays a mention that keeps the wrapper:

* a top-level ``describe.each(rows)(title, cb)`` (or ``it.each`` / ``test.each``)
  with no modifier, so no ``.only`` / ``.skip``;
* ``rows`` a literal array of plain strings, no comment, no spread, no
  repeats, so no table is read through a variable or a template;
* ``cb`` a function with ONE plain identifier parameter, no default, no
  destructuring;
* every use of that parameter in the callback is ``<object>[param](...)``, a
  plain call, with ``<object>`` either a call of one identifier (the
  factory), or a ``const`` of the callback that is bound once to such a
  call;
* every call in the callback is the factory's, one of those subscript calls,
  an ``expect(...)`` chain, a ``vi.fn()`` / ``jest.fn()`` chain of the
  stubbing members, or a nested ``it`` / ``test`` call, so nothing else
  could be about the member;
* the file keeps a test once the statement is gone (or is deleted whole).

The same holds for a table of objects, the shape a test of each member with
its flag key takes::

    describe.each([
      { method: "isA", key: "a" },
      { method: "isB", key: "b" },
    ] as const)("$method", ({ method, key }) => { … flags[method](u) … });

* ``rows`` a literal array (``as const`` allowed) of object literals with the
  same plain keys, each value a plain string, no spread, no computed key, no
  repeated member name;
* ``cb`` a function with ONE destructuring parameter of shorthand names, no
  default, no rest; exactly one of them (the member) is used, and only as
  ``<object>[member](...)``; the others (``key``) are row data, used anywhere;
* any call in the callback is allowed (a fixture factory, ``new
  Provider()``, a helper), since none can reach the row's member but through
  the subscript: the member name is not used elsewhere, and what is done
  with the object the member is read from is judged on its own where the
  wrapper's calls are. A nested ``it``/``test`` callback still declares no
  parameter.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from tree_sitter import Node

from flag_cleanup import cross_file_keys, source_bytes, ts_syntax

#: The receiver a proven row is recorded under in a wrapper's sibling pairs.
EACH = "[each]"
#: What a scope is prefixed with, so no ordinary test's title can equal one.
SCOPE = "each\x00"

_CALLEES = frozenset({"describe", "it", "test"})
_CALLBACKS = frozenset({"arrow_function", "function_expression", "function"})
#: The matchers an assertion about a forwarded value may use. A snapshot matcher
#: is not among them: cutting its test would orphan the stored snapshot.
_MATCHERS = frozenset(
    {
        "not", "resolves", "rejects", "toBe", "toEqual", "toStrictEqual", "toBeTruthy", "toBeFalsy",
        "toHaveBeenCalled", "toHaveBeenCalledTimes", "toHaveBeenCalledWith", "toHaveBeenLastCalledWith",
        "toHaveBeenNthCalledWith",
    }
)
_STUBBING = frozenset({"fn", "mockResolvedValue", "mockReturnValue", "mockResolvedValueOnce", "mockReturnValueOnce"})
#: A name in a binding position: the parameter may not be shadowed or reused.
_BINDERS = frozenset(
    {
        "variable_declarator", "required_parameter", "optional_parameter", "formal_parameters", "catch_clause",
        "array_pattern", "object_pattern", "assignment_pattern", "rest_pattern", "pair_pattern",
        "function_declaration", "class_declaration", "for_in_statement", "import_specifier", "namespace_import",
        "import_clause",
    }
)


@dataclass(frozen=True)
class Each:
    statement: Node
    #: :data:`SCOPE` and the title.
    scope: str
    #: ``(name, node)`` of each row.
    rows: tuple[tuple[str, Node], ...]
    #: The identifiers the factory is called by.
    factories: frozenset[str]
    #: ``(start, end)`` bytes of each ``<object>[param]`` of the callback.
    subscripts: frozenset[tuple[int, int]] = frozenset()
    #: ``(start, end)`` bytes of the string naming each row's member (the row
    #: itself for a table of strings, its member's value for a table of objects).
    literals: tuple[tuple[int, int], ...] = ()
    #: Whether a row may be cut: always for a table of strings (its callback
    #: passed :func:`_calls_allowed`); for a table of objects, only when its
    #: callback passes :func:`_strict` (it may still bound what a subscript
    #: reaches when it does not).
    cuttable: bool = True


def _text(node: Node | None) -> str:
    return "" if node is None else node.text.decode("utf-8", "replace")


def _plain_string(node: Node) -> str | None:
    """The value of a string with nothing but plain text in it."""
    if node.type != "string":
        return None
    parts = node.named_children
    if len(parts) != 1 or parts[0].type != "string_fragment":
        return None
    value = _text(parts[0])
    return value if "\\" not in value else None


def _title(node: Node) -> str | None:
    if node.type in ("string", "template_string") and all(c.type == "string_fragment" for c in node.named_children):
        return "".join(_text(c) for c in node.named_children)
    return None


def _root_name(call: Node) -> tuple[str | None, list[str]]:
    """The identifier a call's callee chain starts at, and the member names on the way."""
    members: list[str] = []
    node: Node | None = call.child_by_field_name("function")
    while node is not None:
        if node.type == "identifier":
            return _text(node), members[::-1]
        if node.type == "member_expression":
            members.append(_text(node.child_by_field_name("property")))
            node = node.child_by_field_name("object")
        elif node.type == "call_expression":
            node = node.child_by_field_name("function")
        else:
            return None, members
    return None, members


def _parameter(callback: Node) -> str | None:
    single = callback.child_by_field_name("parameter")
    if single is not None:
        return _text(single) if single.type == "identifier" else None
    params = callback.child_by_field_name("parameters")
    if params is None or params.type != "formal_parameters":
        return None
    named = [c for c in params.named_children if c.type != "comment"]
    if len(named) != 1 or named[0].type != "required_parameter":
        return None
    pattern = named[0].child_by_field_name("pattern")
    if pattern is None or pattern.type != "identifier" or named[0].child_by_field_name("value") is not None:
        return None
    return _text(pattern)


def _pattern_names(callback: Node) -> list[str] | None:
    """The names of a callback's one destructuring parameter
    (``({ method, key }) => …``): shorthand names only, no default, no rest."""
    params = callback.child_by_field_name("parameters")
    if params is None or params.type != "formal_parameters":
        return None
    named = [c for c in params.named_children if c.type != "comment"]
    if len(named) != 1 or named[0].type != "required_parameter" or named[0].child_by_field_name("value") is not None:
        return None
    pattern = named[0].child_by_field_name("pattern")
    if pattern is None or pattern.type != "object_pattern":
        return None
    names = []
    for child in pattern.named_children:
        if child.type == "comment":
            continue
        if child.type != "shorthand_property_identifier_pattern":
            return None
        names.append(_text(child))
    return names if names and len(set(names)) == len(names) else None


#: Row data that is not a string: a literal a field may hold (never the member's).
_DATA_LITERALS = frozenset({"true", "false", "null", "number", "undefined"})


def _object_row(node: Node) -> dict[str, str | None] | None:
    """``{key: value}`` of an object literal of plain keys whose values are
    plain strings, or other literals (``true``, ``0``, ``null``; ``None``
    here), which may only be row data, never the member."""
    if node.type != "object":
        return None
    found: dict[str, str | None] = {}
    for pair in node.named_children:
        if pair.type == "comment":
            return None
        if pair.type != "pair":
            return None
        key, value = pair.child_by_field_name("key"), pair.child_by_field_name("value")
        if key is None or value is None or key.type not in ("property_identifier", "string"):
            return None
        name = _text(key) if key.type == "property_identifier" else _plain_string(key)
        literal = _plain_string(value)
        if name is None or name in found or (literal is None and value.type not in _DATA_LITERALS):
            return None
        found[name] = literal
    return found or None


def _member_literal(row: Node, member: str) -> tuple[int, int]:
    """The span of the value string of an object row's member key."""
    for pair in row.named_children:
        key = pair.child_by_field_name("key") if pair.type == "pair" else None
        if key is not None and (_text(key) == member or _plain_string(key) == member):
            value = pair.child_by_field_name("value")
            return (value.start_byte, value.end_byte)
    return (row.start_byte, row.end_byte)


def _binds(name: str, body: Node) -> list[Node]:
    """The identifiers of ``body`` that bind ``name``."""
    found = []
    for n in cross_file_keys.walk(body):
        if n.type == "shorthand_property_identifier_pattern" and _text(n) == name:
            found.append(n)
            continue
        if n.type != "identifier" or _text(n) != name or n.parent is None or n.parent.type not in _BINDERS:
            continue
        if n.parent.type == "variable_declarator" and n.parent.child_by_field_name("name") != n:
            continue
        found.append(n)
    return found


def _subscript_calls(body: Node, param: str) -> list[Node] | None:
    """The subscripts ``<object>[param]`` of the callback, each the function of a
    plain call, or ``None`` when the parameter is used in any other position."""
    found: list[Node] = []
    for n in cross_file_keys.walk(body):
        if n.type == "shorthand_property_identifier" and _text(n) == param:
            return None
        if n.type != "identifier" or _text(n) != param:
            continue
        sub = n.parent
        if sub is None or sub.type != "subscript_expression" or sub.child_by_field_name("index") != n:
            return None
        if any(c.type == "?." for c in sub.children):
            return None
        call = sub.parent
        if call is None or call.type != "call_expression" or call.child_by_field_name("function") != sub:
            return None
        if any(c.type == "?." for c in call.children) or call.child_by_field_name("type_arguments") is not None:
            return None
        found.append(sub)
    return found or None


def _factory_of(obj: Node, body: Node) -> str | None:
    """The factory a subscript's object is: ``F(...)`` or a ``const x = F(...)``."""
    if obj.type == "call_expression":
        callee = obj.child_by_field_name("function")
        return _text(callee) if callee is not None and callee.type == "identifier" else None
    if obj.type != "identifier":
        return None
    bound = _binds(_text(obj), body)
    if len(bound) != 1 or bound[0].parent is None or bound[0].parent.type != "variable_declarator":
        return None
    declarator = bound[0].parent
    statement = declarator.parent
    if statement is None or statement.type != "lexical_declaration" or not any(c.type == "const" for c in statement.children):
        return None
    value = declarator.child_by_field_name("value")
    return _factory_of(value, body) if value is not None and value.type == "call_expression" else None


#: Matchers that compare against a stored snapshot. Cutting a row of a test
#: using one leaves that row's snapshot obsolete, which Vitest fails a CI run
#: on ("Obsolete snapshots found").
_SNAPSHOT = re.compile(r"Snapshot")


def _top_declarations(program: Node) -> dict[str, Node]:
    """The file's own top-level declarations by name: functions, classes,
    types, and ``const``/``let``/``var`` of one plain name."""
    found: dict[str, Node] = {}
    for node in program.named_children:
        if node.type in ("function_declaration", "generator_function_declaration", "class_declaration",
                         "abstract_class_declaration", "type_alias_declaration", "interface_declaration",
                         "enum_declaration"):
            name = node.child_by_field_name("name")
            if name is not None:
                found[_text(name)] = node
        elif node.type in ("lexical_declaration", "variable_declaration"):
            declarators = [c for c in node.named_children if c.type == "variable_declarator"]
            name = declarators[0].child_by_field_name("name") if len(declarators) == 1 else None
            if name is not None and name.type == "identifier":
                found[_text(name)] = node
    return found


def _named(node: Node) -> set[str]:
    return {
        _text(n) for n in cross_file_keys.walk(node)
        if n.type in ("identifier", "type_identifier", "shorthand_property_identifier")
    }


def _reaches_snapshot(body: Node, program: Node | None) -> bool:
    """Whether ``body``, or a declaration of the file it names (and so on),
    spells a snapshot matcher."""
    declarations = _top_declarations(program) if program is not None else {}
    pending, seen = [body], set()
    while pending:
        node = pending.pop()
        if _SNAPSHOT.search(_text(node)):
            return True
        for name in _named(node):
            if name in declarations and name not in seen:
                seen.add(name)
                pending.append(declarations[name])
    return False


#: The test framework's names a cut table's callback may call, and the
#: modules they may come from (or none: the runner's globals).
_FRAMEWORK = frozenset({"expect", "it", "test", "vi", "jest"})
_FRAMEWORK_MODULES = frozenset({"vitest", "@jest/globals"})
#: Values of a top-level ``const`` a cut table's callback may read.
_PRIMITIVES = frozenset({"string", "number", "true", "false", "null", "undefined"})


def _imports(program: Node) -> dict[str, str]:
    """``{local: module}`` of the file's top-level imports."""
    found: dict[str, str] = {}
    for node in program.named_children:
        if node.type != "import_statement":
            continue
        source = node.child_by_field_name("source")
        module = _plain_string(source) if source is not None else None
        for n in cross_file_keys.walk(node):
            if n.type == "identifier" and n.parent is not None and n.parent.type in (
                "import_specifier", "import_clause", "namespace_import"
            ):
                if n.parent.type == "import_specifier" and n.parent.child_by_field_name("alias") not in (None, n):
                    continue  # `import { a as b }`: `a` names the export, `b` the binding
                found[_text(n)] = module or ""
    return found


def _bound_inside(function: Node) -> set[str]:
    """Every name a parameter or declaration inside ``function`` binds."""
    found: set[str] = set()
    for n in cross_file_keys.walk(function):
        if n.type == "shorthand_property_identifier_pattern":
            found.add(_text(n))
        elif n.type == "identifier" and n.parent is not None:
            parent = n.parent
            if parent.type == "arrow_function" and parent.child_by_field_name("parameter") == n:
                found.add(_text(n))
            elif parent.type in _BINDERS and not (
                parent.type == "variable_declarator" and parent.child_by_field_name("name") != n
            ) and not (parent.type == "pair_pattern" and parent.child_by_field_name("key") == n):
                found.add(_text(n))
    return found


def _primitive_const(node: Node) -> bool:
    """``const NAME = <string | number | boolean | null>`` at the top level."""
    if node.type != "lexical_declaration" or not any(c.type == "const" for c in node.children):
        return False
    declarators = [c for c in node.named_children if c.type == "variable_declarator"]
    value = declarators[0].child_by_field_name("value") if len(declarators) == 1 else None
    return value is not None and (value.type in _PRIMITIVES or _plain_string(value) is not None)


def _helper_function(node: Node) -> Node | None:
    """The function a top-level helper declaration holds: ``function f() {}``
    or ``const f = (...) => ...``; else ``None``."""
    if node.type == "function_declaration":
        return node
    if node.type == "lexical_declaration" and any(c.type == "const" for c in node.children):
        declarators = [c for c in node.named_children if c.type == "variable_declarator"]
        value = declarators[0].child_by_field_name("value") if len(declarators) == 1 else None
        if value is not None and value.type in ("arrow_function", "function_expression"):
            return value
    return None


class _Strict:
    """Whether a table of objects' callback may lose a row: what it runs is
    the factory, the member through the subscript, ``expect`` with the
    non-snapshot matchers, ``vi.fn`` stubs, nested ``it``/``test``, and the
    file's own helpers that do only the same, and it writes nothing it did
    not declare. A cut row then takes nothing with it that another test, a
    hook or a snapshot file sees."""

    def __init__(self, program: Node, factories: frozenset[str], subscripts: set[int]) -> None:
        self.program, self.factories, self.subscripts = program, factories, subscripts
        self.declarations = _top_declarations(program)
        self.imports = _imports(program)
        self.judged: dict[str, bool] = {}

    def framework(self, name: str) -> bool:
        if name not in _FRAMEWORK:
            return False
        if name in self.imports:
            return self.imports[name] in _FRAMEWORK_MODULES
        return name not in self.declarations

    def helper(self, name: str) -> bool:
        node = self.declarations.get(name)
        function = _helper_function(node) if node is not None and name not in self.imports else None
        if function is None:
            return False
        if name not in self.judged:
            self.judged[name] = True  # a recursive call is judged by the outer one
            self.judged[name] = self.ok(function)
        return self.judged[name]

    def ok(self, function: Node) -> bool:
        inside = _bound_inside(function)
        for n in cross_file_keys.walk(function):
            if n.type in ("new_expression", "this", "super", "import"):
                return False
            if n.type == "unary_expression" and n.children and _text(n.children[0]) == "delete":
                return False
            if n.type in ("assignment_expression", "augmented_assignment_expression", "update_expression"):
                target = n.child_by_field_name("left") or n.child_by_field_name("argument")
                while target is not None and target.type in ("member_expression", "subscript_expression", "parenthesized_expression"):
                    target = target.child_by_field_name("object") or (target.named_children[0] if target.named_children else None)
                if target is None or target.type != "identifier" or _text(target) not in inside:
                    return False  # a write to what outlives the call
            if n.type == "call_expression" and not self.call_ok(n, inside):
                return False
            if n.type in ("identifier", "shorthand_property_identifier") and not self.name_ok(n, inside):
                return False
        return True

    def call_ok(self, call: Node, inside: set[str]) -> bool:
        function = call.child_by_field_name("function")
        if function is not None and function.type == "subscript_expression":
            return function.id in self.subscripts
        root, members = _root_name(call)
        if root is None:
            return False
        if root == "expect" and self.framework(root):
            return all(m in _MATCHERS for m in members)
        if root in ("it", "test") and self.framework(root):
            return not members and _takes_no_parameters(call)
        if root in ("vi", "jest") and self.framework(root):
            return bool(members) and members[0] == "fn" and all(m in _STUBBING for m in members)
        if root in inside:
            return True  # a value this call built
        if root in self.factories:
            return True
        return root not in self.imports and self.helper(root)

    def name_ok(self, node: Node, inside: set[str]) -> bool:
        name = _text(node)
        if name in inside or name == "undefined":
            return True
        parent = node.parent
        callee = parent is not None and parent.type in ("call_expression", "member_expression") and (
            parent.child_by_field_name("function") == node or parent.child_by_field_name("object") == node
        )
        if self.framework(name) or name in self.factories:
            return callee  # called (or a call chain's root), never handed on
        declaration = self.declarations.get(name)
        if declaration is not None and name not in self.imports:
            if _primitive_const(declaration):
                return True
            return callee and _helper_function(declaration) is not None
        return False


#: A matcher the file defines may be one the whitelist trusts (`toBe`).
EXTENDS = re.compile(r"\bexpect\s*\.\s*extend\b")
#: Any spelling that may reach ``expect.extend``: the bare word.
_EXTEND_WORD = re.compile(rb"\bextend\b")
#: The modules a test runner's globals are imported from.
_RUNNER_MODULES = frozenset({"vitest", "@jest/globals", "bun:test"})


def extends_trusted(source: str, language: str) -> bool:
    """Whether ``source`` may define a matcher the whitelist trusts. A closed
    whitelist: every occurrence of the word ``extend`` (code, string or
    comment) must be the property of a plain ``expect.extend({ ... })`` call,
    ``expect`` the runner's own (a global, or imported by that name from the
    runner, never bound in the file), whose one argument is an object literal
    of plain keys (``toBeUUID(received) {...}``, ``toBeIso: fn``,
    ``"toBeSha": fn``), none of them a trusted matcher. Any other spelling
    (``expect["extend"]``, a comment inside, an alias, ``.call``, a cast) counts."""
    data = source.encode("utf-8")
    words = [m.start() for m in _EXTEND_WORD.finditer(data)]
    if not words:
        return False
    program = ts_syntax._parse(source, language)
    if not _runner_expect(program):
        return True
    harmless: set[int] = set()
    for node in cross_file_keys.walk(program):
        if node.type != "call_expression":
            continue
        callee, arguments = node.child_by_field_name("function"), node.child_by_field_name("arguments")
        if callee is None or arguments is None or callee.type != "member_expression" or _text(callee) != "expect.extend":
            continue
        if arguments.type != "arguments" or any(c.type == "comment" for c in arguments.children):
            continue
        args = arguments.named_children
        if len(args) != 1 or args[0].type != "object" or not _plain_new_keys(args[0]):
            continue
        harmless.add(callee.child_by_field_name("property").start_byte)
    return any(word not in harmless for word in words)


def _plain_new_keys(literal: Node) -> bool:
    """Whether every entry of an object literal is a plain key (an identifier
    or a string of identifier characters) naming no trusted matcher, with no
    spread, computed key, getter or setter."""
    for entry in literal.named_children:
        if entry.type == "comment":
            continue
        if entry.type == "pair":
            key = entry.child_by_field_name("key")
        elif entry.type == "method_definition":
            key = entry.child_by_field_name("name")
            if any(c.type in ("get", "set", "*") for c in entry.children):
                return False
        elif entry.type == "shorthand_property_identifier":
            key = entry
        else:
            return False
        if key is None or key.type not in ("property_identifier", "shorthand_property_identifier", "string"):
            return False
        text = _text(key)
        if key.type == "string":
            text = text[1:-1]
        if not re.fullmatch(r"[A-Za-z_$][A-Za-z0-9_$]*", text) or text in _MATCHERS:
            return False
    return True


def _runner_expect(program: Node) -> bool:
    """Whether ``expect`` in the file is the runner's: imported from it by that
    name, or a global no declaration or other import binds."""
    for node in cross_file_keys.walk(program):
        if node.type in ("identifier", "shorthand_property_identifier_pattern") and _text(node) == "expect":
            parent = node.parent
            if parent is None:
                continue
            if parent.type == "import_specifier":
                statement = parent
                while statement is not None and statement.type != "import_statement":
                    statement = statement.parent
                source = statement.child_by_field_name("source") if statement is not None else None
                if source is None or _plain_string(source) not in _RUNNER_MODULES or parent.child_by_field_name("alias") is not None:
                    return False
                continue
            if parent.type in _BINDERS and not (
                parent.type == "variable_declarator" and parent.child_by_field_name("name") != node
            ) and not (parent.type == "pair_pattern" and parent.child_by_field_name("key") == node):
                return False
            if parent.type in ("import_clause", "namespace_import", "function_declaration", "class_declaration"):
                return False
    return True


#: Hooks that run once per test of the file: one that writes what outlives
#: it counts the file's tests, which a cut row changes.
_PER_TEST_HOOKS = frozenset({"afterEach", "beforeEach"})


#: Mock methods a per-test hook may call on a mock it made itself.
_MOCK_METHODS = frozenset({"mockReset", "mockClear", "mockRestore", "mockReturnValue", "mockResolvedValue", "mockImplementation"})


def _hooks_see_rows(program: Node) -> bool:
    """Whether a top-level hook of the file can see how many tests ran: any
    ``afterAll``, or an ``afterEach``/``beforeEach`` that writes a name it
    does not declare, constructs anything, or calls anything but the runner
    (``vi.restoreAllMocks()``, ``expect(...)``) and a mock method on a mock it
    made (``fresh.mockReset()``): a function of the file or an import may
    count."""
    framework = _Strict(program, frozenset(), set())
    for statement in program.named_children:
        call = statement.named_children[0] if statement.type == "expression_statement" and statement.named_children else None
        if call is None or call.type != "call_expression":
            continue
        root, members = _root_name(call)
        if root == "afterAll":
            return True
        if root in _PER_TEST_HOOKS:
            inside = _bound_inside(call)
            for n in cross_file_keys.walk(call):
                if n.type in ("assignment_expression", "augmented_assignment_expression", "update_expression"):
                    target = n.child_by_field_name("left") or n.child_by_field_name("argument")
                    while target is not None and target.type in ("member_expression", "subscript_expression", "parenthesized_expression"):
                        target = target.child_by_field_name("object") or (target.named_children[0] if target.named_children else None)
                    if target is None or target.type != "identifier" or _text(target) not in inside:
                        return True
                if n.type == "new_expression":
                    return True
                if n.type == "call_expression" and n.id != call.id:
                    hook_root, hook_members = _root_name(n)
                    if hook_root in ("vi", "jest") and hook_members and framework.framework(hook_root):
                        continue
                    if hook_root == "expect" and framework.framework(hook_root):
                        continue
                    if hook_root in inside and hook_members and hook_members[-1] in _MOCK_METHODS:
                        continue
                    return True  # `bump()`, `seen.push(...)`: may count the file's tests
    return False


#: The words through which a test file may register a lifecycle hook.
_HOOK_WORDS = re.compile(rb"\b(?:afterAll|afterEach|beforeAll|beforeEach|globalThis|global)\b")
_HOOK_NAMES = frozenset({"afterAll", "afterEach", "beforeAll", "beforeEach"})


def mentions_hooks(source: str) -> bool:
    """Whether ``source`` names a lifecycle hook or the global object anywhere
    (code, string or comment)."""
    return _HOOK_WORDS.search(source.encode("utf-8")) is not None


def _hooks_closed(program: Node) -> bool:
    """Whether every hook the file registers is in the closed form: a
    top-level ``afterAll|afterEach|beforeAll|beforeEach(...)`` statement
    calling the runner's hook by its own name. The hook words may appear
    nowhere else (a nested ``describe``, a block, an ``if``, a member
    ``globalThis.afterAll``, a binding ``const x = afterAll``), the global
    object is not named, and no runner module is imported under another name
    or whole."""
    if _renames_runner(program):
        return False
    allowed: set[int] = set()
    for statement in program.named_children:
        named = [c for c in statement.named_children if c.type != "comment"]
        if statement.type == "expression_statement" and len(named) == 1 and named[0].type == "call_expression":
            function = named[0].child_by_field_name("function")
            if function is not None and function.type == "identifier" and _text(function) in _HOOK_NAMES:
                allowed.add(function.start_byte)
        elif statement.type == "import_statement":
            source = statement.child_by_field_name("source")
            if source is not None and _plain_string(source) in _RUNNER_MODULES:
                for n in cross_file_keys.walk(statement):
                    if n.type == "import_specifier" and n.child_by_field_name("alias") is None:
                        name = n.child_by_field_name("name")
                        if name is not None:
                            allowed.add(name.start_byte)
    data = source_bytes.of(program)
    return all(m.start() in allowed for m in _HOOK_WORDS.finditer(data))


def _file_guards_hold(program: Node) -> bool:
    """Whether the file defines no matcher (one could be a matcher the
    whitelist trusts: any ``extend`` word counts, whatever its spelling), its
    hooks are in the closed form (:func:`_hooks_closed`), and none of them can
    count its tests (:func:`_hooks_see_rows`)."""
    data = source_bytes.of(program)
    return _EXTEND_WORD.search(data) is None and _hooks_closed(program) and not _hooks_see_rows(program)


def _runner_own(program: Node, name: str) -> bool:
    """Whether the ``describe``/``it``/``test`` a table is called on is the
    runner's own: imported from the runner by that name, or a global the file
    never binds. A ``test.extend`` fixture's ``it``, a local binding or another
    module's export may run code around every test, counting them."""
    strict = _Strict(program, frozenset(), set())
    if name in strict.imports:
        return strict.imports[name] in _RUNNER_MODULES
    return name not in strict.declarations


def _independent_ok(callee: str, body: Node, program: Node) -> bool:
    """Whether a table of objects in a file the customer declared independent
    may lose a row: the file-level guards hold (:func:`_file_guards_hold`:
    no matcher defined, every hook in the closed form and counting nothing;
    the declaration speaks for tests, not hooks), and a suite's body only
    registers tests (``it(title, fn)``/``test(title, fn)``): what the body
    runs at collection time runs before every test of the file, which the
    declaration does not speak for."""
    if not _file_guards_hold(program):
        return False
    if callee in ("it", "test"):
        return True
    strict = _Strict(program, frozenset(), set())
    for statement in body.named_children:
        if statement.type == "comment":
            continue
        named = [c for c in statement.named_children if c.type != "comment"]
        if statement.type != "expression_statement" or len(named) != 1 or named[0].type != "call_expression":
            return False
        function, arguments = named[0].child_by_field_name("function"), named[0].child_by_field_name("arguments")
        if function is None or function.type != "identifier" or _text(function) not in ("it", "test"):
            return False
        if not strict.framework(_text(function)) or arguments is None:
            return False
        args = [a for a in arguments.named_children if a.type != "comment"]
        if len(args) != 2 or _title(args[0]) is None or args[1].type not in _CALLBACKS:
            return False
    return True


def _renames_runner(program: Node) -> bool:
    """Whether the file binds a runner module's export under another name, or
    the module as a whole (``import { afterAll as done }``, ``import * as v``,
    ``require("vitest")``)."""
    for node in cross_file_keys.walk(program):
        if node.type == "import_statement":
            source = node.child_by_field_name("source")
            if source is None or _plain_string(source) not in _RUNNER_MODULES:
                continue
            for n in cross_file_keys.walk(node):
                if n.type == "namespace_import" or (n.type == "import_specifier" and n.child_by_field_name("alias") is not None):
                    return True
                if n.type == "import_clause" and any(c.type == "identifier" for c in n.named_children):
                    return True  # a default import
        elif node.type == "call_expression":
            function = node.child_by_field_name("function")
            if function is not None and _text(function) == "require":
                arguments = node.child_by_field_name("arguments")
                if arguments is not None and any(
                    a.type == "string" and _plain_string(a) in _RUNNER_MODULES for a in arguments.named_children
                ):
                    return True
    return False


def _strict(callback: Node, program: Node, factories: frozenset[str], subscripts: list[Node]) -> bool:
    """:class:`_Strict` over a table of objects' callback, in a file that
    defines no matcher and has no hook counting its tests."""
    if not _file_guards_hold(program):
        return False
    return _Strict(program, factories, {s.id for s in subscripts}).ok(callback)


#: What deleting a declaration left unread runs: nothing.
_INERT_DECLARATIONS = frozenset(
    {"function_declaration", "generator_function_declaration", "type_alias_declaration", "interface_declaration"}
)


def _without_orphans(source: str, language: str, removed: str) -> str | None:
    """``source`` without each file-local declaration that a deleted statement
    (``removed``, its text) named and that nothing else in the file names any
    more, repeatedly: a function, a type, or a ``const`` of a function. ``None``
    when such a declaration could run something (a class, a ``const`` of
    any other value): deleting it would change what the file does, and
    leaving it trips ``noUnusedLocals``/``no-unused-vars``."""
    from flag_cleanup import mock_stubs, unused

    names = {m.group(0) for m in re.finditer(r"[A-Za-z_$][\w$]*", removed)}
    while True:
        root = ts_syntax._parse(source, language)
        declarations = _top_declarations(root)
        orphan = None
        for name, node in declarations.items():
            if name not in names:
                continue
            uses = sum(
                1 for n in cross_file_keys.walk(root)
                if n.type in ("identifier", "type_identifier", "shorthand_property_identifier") and _text(n) == name
            )
            if uses == 1:  # its own name only
                orphan = node
                break
        if orphan is None:
            return source
        value = (
            orphan.named_children[0].child_by_field_name("value")
            if orphan.type in ("lexical_declaration", "variable_declaration") else None
        )
        inert = orphan.type in _INERT_DECLARATIONS or (
            value is not None
            and (value.type in ("arrow_function", "function_expression", *_PRIMITIVES) or _plain_string(value) is not None)
        )
        if not inert:
            return None
        data = source.encode("utf-8")
        start = mock_stubs._with_leading_comments(orphan, data)
        names |= _named(orphan)
        source = unused._delete_method(source, unused.Candidate("orphan", start, orphan.end_byte, "method", _text(orphan)))


def _takes_no_parameters(call: Node) -> bool:
    """Whether every function handed to ``call`` declares no parameter."""
    arguments = call.child_by_field_name("arguments")
    for arg in [] if arguments is None else arguments.named_children:
        if arg.type not in _CALLBACKS:
            continue
        if arg.child_by_field_name("parameter") is not None:
            return False
        params = arg.child_by_field_name("parameters")
        if params is not None and params.named_children:
            return False
    return True


def _used_as_index(body: Node, name: str) -> bool:
    """Whether ``name`` is the index of any subscript of ``body``."""
    return any(
        n.type == "identifier" and _text(n) == name and n.parent is not None
        and n.parent.type == "subscript_expression" and n.parent.child_by_field_name("index") == n
        for n in cross_file_keys.walk(body)
    )


def _nested_tests_take_nothing(body: Node) -> bool:
    """Whether every nested ``it``/``test`` callback of ``body`` declares no
    parameter (a ``ctx`` can read the row: ``ctx.task.name``)."""
    for n in cross_file_keys.walk(body):
        if n.type != "call_expression":
            continue
        root, members = _root_name(n)
        if root in ("it", "test") and not _takes_no_parameters(n):
            return False
    return True


def _calls_allowed(body: Node, subscripts: list[Node], factories: frozenset[str]) -> bool:
    ours = {s.id for s in subscripts}
    for n in cross_file_keys.walk(body):
        if n.type == "new_expression":
            return False
        if n.type != "call_expression":
            continue
        function = n.child_by_field_name("function")
        if function is not None and function.type == "subscript_expression":
            if function.id not in ours:
                return False
            continue
        root, members = _root_name(n)
        if root is None:
            return False
        if root == "expect" and all(m in _MATCHERS for m in members):
            continue
        if root in factories and not members:
            continue
        if root in ("it", "test") and not members and _takes_no_parameters(n):
            continue  # a parameter (`ctx`, `done`) can read the row: `ctx.task.name`
        if root in ("vi", "jest") and all(m in _STUBBING for m in members):
            continue
        return False
    return True


# NOTE: deliberately conservative. A file holding a two-row block, a one-row
# block and an export refuses every one of them, because the joint check below
# imagines ALL whitelisted statements deleted, whatever names are removed.
def _after_ok(found: list[Each], source: str, language: str) -> bool:
    """Whether the file is still sound with EVERY such statement gone: it keeps
    a test, or holds only residue and exports nothing (the run then deletes
    it). Judged over all of them together, whatever names are removed, so a
    statement is never cut while another that goes with it stays."""
    from flag_cleanup import ts_emptied_tests, unused

    after = source
    for each in sorted(found, key=lambda e: e.statement.start_byte, reverse=True):
        st = each.statement
        after = unused._delete_method(
            after, unused.Candidate("each", st.start_byte, st.end_byte, "method", _text(st))
        )
    if ts_emptied_tests._any_test(after, language):
        return True
    root = ts_syntax._parse(after, language)
    return ts_emptied_tests._only_residue(root.named_children, b"", True) and not ts_emptied_tests._exports(after, language)


def analyse(statement: Node, source: str, language: str, independent: bool = False) -> Each | None:
    """The :class:`Each` of a statement of exactly the whitelisted shape, else ``None``.

    ``independent``: the file is one the customer named in ``independent-test-files``, whose
    tests each pass whatever other tests of the file ran before them. A table of objects there
    may lose a row whatever its tests run (:class:`_Strict` is not asked); the file-level
    guards still hold, a suite's body may only register tests (:func:`_independent_ok`), and
    the snapshot check below holds as everywhere."""
    if statement.type != "expression_statement" or statement.parent is None or statement.parent.type != "program":
        return None
    named = [c for c in statement.named_children if c.type != "comment"]
    if len(named) != 1 or named[0].type != "call_expression":
        return None
    call = named[0]
    each = call.child_by_field_name("function")
    arguments = call.child_by_field_name("arguments")
    if each is None or each.type != "call_expression" or arguments is None or arguments.type != "arguments":
        return None
    if call.child_by_field_name("type_arguments") is not None or each.child_by_field_name("type_arguments") is not None:
        return None
    member = each.child_by_field_name("function")
    rows_args = each.child_by_field_name("arguments")
    if member is None or member.type != "member_expression" or rows_args is None or rows_args.type != "arguments":
        return None
    prop, root = member.child_by_field_name("property"), member.child_by_field_name("object")
    if prop is None or _text(prop) != "each" or root is None or root.type != "identifier" or _text(root) not in _CALLEES:
        return None
    if any(c.type == "?." for c in member.children):
        return None
    if any(c.type == "comment" for c in arguments.children) or any(c.type == "comment" for c in rows_args.children):
        return None
    args = arguments.named_children
    row_args = rows_args.named_children
    if len(row_args) == 1 and row_args[0].type == "as_expression":
        # `[...] as const`: the same rows, read-only
        inner = [c for c in row_args[0].named_children if c.type != "comment"]
        if len(inner) != 1 or inner[0].type != "array" or not _text(row_args[0]).rstrip().endswith("as const"):
            return None
        row_args = [inner[0]]
    if len(args) != 2 or len(row_args) != 1 or row_args[0].type != "array" or args[1].type not in _CALLBACKS:
        return None
    title = _title(args[0])
    callback = args[1]
    array = row_args[0]
    if title is None or any(c.type == "comment" for c in array.children):
        return None
    body = callback.child_by_field_name("body")
    if body is None or body.type != "statement_block":
        return None
    if any(n.type == "identifier" and _text(n) == "arguments" for n in cross_file_keys.walk(body)):
        return None  # `arguments[0]` reaches the row without naming the parameter
    objects = [_object_row(e) for e in array.named_children]
    rows: list[tuple[str, Node]] = []
    loose = False
    if objects and all(o is not None for o in objects):
        names = _pattern_names(callback)
        if names is None or any(set(o) != set(objects[0]) for o in objects) or not set(names) <= set(objects[0]):
            return None
        if any(_binds(n, body) for n in names):
            return None
        used = [n for n in names if _subscript_calls(body, n) is not None]
        if len(used) != 1:
            return None
        param = used[0]
        if any(_used_as_index(body, n) for n in names if n != param):
            return None  # another row field read as a member name
        if any(o[param] is None for o in objects):
            return None  # the member must be named by a string in every row
        if _reaches_snapshot(body, statement.parent):
            return None  # a cut row's stored snapshot would be left obsolete
        rows = [(o[param], e) for o, e in zip(objects, array.named_children)]
        literals = tuple(_member_literal(e, param) for e in array.named_children)
        loose = True
    else:
        for element in array.named_children:
            value = _plain_string(element)
            if value is None:
                return None
            rows.append((value, element))
        param = _parameter(callback)
        if param is None or _binds(param, body):
            return None
        literals = tuple((e.start_byte, e.end_byte) for _v, e in rows)
    if not rows or len({v for v, _ in rows}) != len(rows):
        return None
    subscripts = _subscript_calls(body, param)
    if subscripts is None:
        return None
    factories = set()
    for sub in subscripts:
        obj = sub.child_by_field_name("object")
        found = None if obj is None else _factory_of(obj, body)
        if found is None:
            return None
        factories.add(found)
    frozen = frozenset(factories)
    if not (_nested_tests_take_nothing(body) if loose else _calls_allowed(body, subscripts, frozen)):
        return None
    cuttable = not loose or (
        _runner_own(statement.parent, _text(root))
        and (
            _independent_ok(_text(root), body, statement.parent)
            if independent
            else _strict(callback, statement.parent, frozen, subscripts)
        )
    )
    return Each(
        statement, SCOPE + title, tuple(rows), frozen, frozenset((s.start_byte, s.end_byte) for s in subscripts), literals,
        cuttable,
    )


def statements(source: str, language: str, joint: bool = True, independent: bool = False) -> list[Each]:
    """Every whitelisted statement of the file. ``joint``: only when the file
    stays sound with all of them gone (:func:`_after_ok`); without it, each
    cut is checked on its own (:func:`_cut_ok`)."""
    root = ts_syntax._parse(source, language)
    found = [e for e in (analyse(n, source, language, independent) for n in root.named_children) if e is not None]
    if not joint:
        return found
    return found if found and _after_ok(found, source, language) else []


def _cut_ok(each: Each, name: str, source: str, language: str) -> bool:
    """Whether cutting the row ``name`` (the whole statement when it is the
    only one) leaves the file sound: it keeps a test, or holds only residue
    and exports nothing (the run then deletes it). Checked for the actual
    edit, so one table's row goes even when another table of the file could
    not be emptied (a table of objects; a table of strings keeps the joint
    check, :func:`_after_ok`)."""
    from flag_cleanup import ts_emptied_tests, unused

    if not each.cuttable:
        return False
    if len(each.rows) == 1:
        st = each.statement
        after = unused._delete_method(source, unused.Candidate("each", st.start_byte, st.end_byte, "method", _text(st)))
        after = _without_orphans(after, language, _text(st))
        if after is None:
            return False
    else:
        after = _without_row(source, each, name)
    if ts_emptied_tests._any_test(after, language):
        return True
    root = ts_syntax._parse(after, language)
    return ts_emptied_tests._only_residue(root.named_children, b"", True) and not ts_emptied_tests._exports(after, language)


def _without_row(source: str, each: Each, name: str) -> str:
    data = source.encode("utf-8")
    index = next(i for i, (n, _) in enumerate(each.rows) if n == name)
    row = each.rows[index][1]
    if index + 1 < len(each.rows):
        start, end = row.start_byte, each.rows[index + 1][1].start_byte
    else:
        start, end = each.rows[index - 1][1].end_byte, row.end_byte
    return (data[:start] + data[end:]).decode("utf-8")


def _objects(each: Each) -> bool:
    return any(row.type == "object" for _n, row in each.rows)


def _found(source: str, language: str, independent: bool = False) -> list[Each]:
    """The statements this module acts on: a table of strings under the joint
    check, a table of objects per cut."""
    loose = [e for e in statements(source, language, joint=False, independent=independent)]
    joint = {e.statement.start_byte for e in statements(source, language, independent=independent)}
    return [e for e in loose if _objects(e) or e.statement.start_byte in joint]


def row_of(node: Node, source: str, language: str, independent: bool = False) -> tuple[Each, str] | None:
    """``(statement, name)`` when ``node`` (a string, or its fragment) is a row
    of a whitelisted statement whose scope is the file's only one of that title."""
    literal = node.parent if node.type == "string_fragment" else node
    if literal is None or literal.type != "string":
        return None
    found = _found(source, language, independent)
    for each in found:
        for (name, _row), span in zip(each.rows, each.literals):
            if span == (literal.start_byte, literal.end_byte):
                if sum(1 for other in found if other.scope == each.scope) != 1:
                    return None
                if _objects(each) and not _cut_ok(each, name, source, language):
                    return None
                return each, name
    return None


def cut(
    source: str, language: str, names: frozenset[str], scopes: frozenset[str], independent: bool = False
) -> tuple[str, list[tuple[str, str]]]:
    """``source`` with the rows naming one of ``names`` cut from the statements
    whose scope is in ``scopes``, and what was cut: ``(title, name)`` for a
    row, ``(title, "")`` for a statement left with none."""
    from flag_cleanup import mock_stubs, unused

    removed: list[tuple[str, str]] = []
    while True:
        found = _found(source, language, independent)
        counts: dict[str, int] = {}
        for each in found:
            counts[each.scope] = counts.get(each.scope, 0) + 1
        target = next(
            (e for e in found if e.scope in scopes and counts[e.scope] == 1 and any(n in names for n, _ in e.rows)), None
        )
        if target is None:
            return source, removed
        if _objects(target) and not _cut_ok(target, next(n for n, _ in target.rows if n in names), source, language):
            return source, removed
        title = target.scope[len(SCOPE):]
        data = source.encode("utf-8")
        if all(n in names for n, _ in target.rows):
            start = mock_stubs._with_leading_comments(target.statement, data)
            source = unused._delete_method(
                source, unused.Candidate(title, start, target.statement.end_byte, "method", _text(target.statement))
            )
            if _objects(target):
                # :func:`_cut_ok` held, so every helper it leaves unread goes.
                source = _without_orphans(source, language, _text(target.statement)) or source
            removed += [(title, n) for n, _ in target.rows]
            removed.append((title, ""))
            continue
        index = next(i for i, (n, _) in enumerate(target.rows) if n in names)
        name, row = target.rows[index]
        if index + 1 < len(target.rows):
            start, end = row.start_byte, target.rows[index + 1][1].start_byte
        else:
            start, end = target.rows[index - 1][1].end_byte, row.end_byte
        source = (data[:start] + data[end:]).decode("utf-8")
        removed.append((title, name))


def removals(cut_rows: list[tuple[str, str]]) -> list:
    """What :func:`cut` reports, as the run lists it: a row as ``title (row name)``,
    a statement left with none by its title alone."""
    from flag_cleanup.mock_stubs import OWN_TEST, Removal

    return [
        Removal(OWN_TEST, f"{t} (row {n})" if n else t)
        for t, n in cut_rows
        if n or not any(x == t and y for x, y in cut_rows)
    ]


def row_subscript(node: Node, source: str, language: str) -> bool:
    """Whether ``node`` is the object of one of a whitelisted statement's
    ``<object>[param]`` subscripts: the factory call itself, or the ``const``
    that holds it."""
    return subscript_rows(node, source, language) is not None


def subscript_rows(node: Node, source: str, language: str) -> frozenset[str] | None:
    """The names of the rows of the whitelisted statement whose
    ``<object>[param]`` subscript ``node`` is the object of, else ``None``:
    the only members that subscript can reach."""
    sub = node.parent
    if sub is None or sub.type != "subscript_expression" or sub.child_by_field_name("object") != node:
        return None
    top = sub
    while top.parent is not None and top.parent.type != "program":
        top = top.parent
    if top.parent is None:
        return None
    for each in _found(source, language) + [e for e in statements(source, language, joint=False) if not _objects(e)]:
        if each.statement.start_byte == top.start_byte and (sub.start_byte, sub.end_byte) in each.subscripts:
            return frozenset(name for name, _ in each.rows)
    return None
