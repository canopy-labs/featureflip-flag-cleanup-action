"""Which tests of a Java class can reach a flag read their setup method stubs.

``@BeforeEach void setUp() { c = new Service(client); lenient().when(client.
isEnabled("k")).thenReturn(true); }`` answers the read with the value the flag
no longer has, so a test that runs the read is about deleted code and goes. A
test that never runs it is not, and stays. This module decides which is which,
or declines (``None``: the class keeps its refusal). It follows a CLOSED set of
shapes and refuses on anything else, because a test KEPT wrongly runs the
removed branch and a test DELETED wrongly only loses coverage:

* the stubbed mock ``m`` is a field of the test class, and each use of it is the
  receiver of a call (a stub, a verification) or an argument of ``new C(...)``
  of ONE class ``C`` (never anything else: not passed to a helper, a matcher,
  ``reset``, a lambda's captured value or a setter), or the class holds one
  ``@InjectMocks`` field of type ``C``;
* ``C`` is the one class of that name the checkout declares, with no
  superclass, and the argument ``m`` binds a parameter of an explicit
  constructor (the only one of that arity) that does nothing with it but
  ``this.f = p``;
* ``f`` is used in ``C`` only as the receiver of a call, and ``this`` never
  leaves ``C`` (no ``this`` as an argument, a value or a return);
* every call of a read callee on ``f`` is in a method of ``C`` (not a
  constructor, an initializer or a field), and the methods that reach those by
  name inside ``C`` (``this`` calls by name, any arity) are the ones that can
  run the read; no constructor or initializer calls one of them either;
* the test class's instance ``c`` of ``C`` (assigned from ``new C(...m...)``, or
  the ``@InjectMocks`` field) appears only as the receiver of a call inside a
  test or a helper of the class, never in a setup or teardown method, each call
  naming a method ``C`` declares itself (or one of ``Object``'s).

A test reaches the read when its body, with the helper methods of the test
class it calls (by name, transitively), calls ``c.name(...)`` for a ``name``
that can run the read. A test that stubs the read itself is decided by that
stub, not here.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass

from tree_sitter import Node

_SETUP = frozenset({"BeforeEach", "Before"})
_FIXTURE = frozenset({"Before", "BeforeEach", "BeforeAll", "BeforeClass", "After", "AfterEach", "AfterAll", "AfterClass"})
_OBJECT_METHODS = frozenset({"toString", "equals", "hashCode", "getClass"})
#: What a class under test may not declare: `Object`'s own methods run from places no call shows.
_OBJECT_OVERRIDES = frozenset({"toString", "equals", "hashCode", "finalize", "clone"})
_JUPITER = "org.junit.jupiter.api."
_MOCKITO = "org.mockito."
#: Annotations the proof follows, by the full name they must resolve to. Anything else
#: may add a lifecycle, a rule or a runner it cannot see.
_METHOD_ANNOTATIONS = frozenset(
    {
        _JUPITER + "Test", "org.junit.Test", _JUPITER + "BeforeEach", "org.junit.Before", _JUPITER + "AfterEach",
        "org.junit.After", _JUPITER + "BeforeAll", "org.junit.BeforeClass", _JUPITER + "AfterAll", "org.junit.AfterClass",
        _JUPITER + "DisplayName", _JUPITER + "Disabled", "org.junit.Ignore", _JUPITER + "Tag",
        "java.lang.Override", "java.lang.SuppressWarnings",
    }
)
_CLASS_ANNOTATIONS = frozenset(
    {
        _JUPITER + "extension.ExtendWith", "org.junit.runner.RunWith", _JUPITER + "DisplayName", _JUPITER + "Tag",
        "java.lang.SuppressWarnings", "org.mockito.junit.jupiter.MockitoSettings",
    }
)
_FIELD_ANNOTATIONS = frozenset(
    {_MOCKITO + "Mock", _MOCKITO + "InjectMocks", _MOCKITO + "Captor", "java.lang.SuppressWarnings", "java.lang.Deprecated"}
)
_JAVA_LANG = {"Override": "java.lang.Override", "SuppressWarnings": "java.lang.SuppressWarnings", "Deprecated": "java.lang.Deprecated"}
_RUNNERS = frozenset({"org.mockito.junit.MockitoJUnitRunner"})
_RUNNER_NESTED = frozenset({"Strict", "Silent"})


def _walk(node: Node) -> Iterable[Node]:
    stack = [node]
    while stack:
        current = stack.pop()
        yield current
        stack.extend(reversed(current.children))


def _text(node: Node, data: bytes) -> str:
    return data[node.start_byte : node.end_byte].decode("utf-8", "replace")


def _name(node: Node, data: bytes) -> str | None:
    named = node.child_by_field_name("name")
    return _text(named, data) if named is not None else None


def _body(node: Node) -> Node | None:
    return next((c for c in node.children if c.type.endswith("body")), None)


@dataclass(frozen=True)
class ClassFile:
    """A class the checkout declares: its node, its file's bytes and path."""

    node: Node
    data: bytes
    path: str


def _uses(root: Node, data: bytes, name: str, bare: bool = False, qualified: bool = False) -> list[Node]:
    """The nodes reading or writing a variable ``name`` (a bare identifier, or
    ``this.name``), leaving out declarations and method names."""
    found: list[Node] = []
    for node in _walk(root):
        if node.type != "identifier" or _text(node, data) != name:
            continue
        parent = node.parent
        if parent is None:
            continue
        if parent.type == "method_invocation" and parent.child_by_field_name("name") == node:
            continue
        if parent.type in ("variable_declarator", "formal_parameter", "catch_formal_parameter") and parent.child_by_field_name("name") == node:
            continue
        if parent.type == "field_access" and parent.child_by_field_name("field") == node:
            owner = parent.child_by_field_name("object")
            if owner is not None and owner.type == "this" and not bare:
                found.append(parent)
            continue
        if parent.type in ("scoped_identifier", "scoped_type_identifier"):
            continue
        if qualified:
            continue
        found.append(node)
    return found


def _receiver_call(use: Node) -> Node | None:
    call = use.parent
    if call is not None and call.type == "method_invocation" and call.child_by_field_name("object") == use:
        return call
    return None


def _member_of(node: Node, class_body: Node) -> Node | None:
    """The direct member of ``class_body`` holding ``node``."""
    current = node
    while current is not None and current.parent is not None and current.parent != class_body:
        current = current.parent
    return current if current is not None and current.parent == class_body else None


def _invoked(node: Node, data: bytes) -> set[str]:
    """Every method name ``node`` calls or references."""
    names: set[str] = set()
    for n in _walk(node):
        if n.type == "method_invocation":
            called = _name(n, data)
            if called:
                names.add(called)
        elif n.type == "method_reference":
            tail = n.children[-1] if n.children else None
            if tail is not None and tail.type == "identifier":
                names.add(_text(tail, data))
    return names


def _markers(node: Node, data: bytes) -> set[str]:
    modifiers = next((c for c in node.children if c.type == "modifiers"), None)
    if modifiers is None:
        return set()
    return {
        _text(c, data).lstrip("@").split("(", 1)[0].split(".")[-1].strip()
        for c in modifiers.children
        if c.type in ("marker_annotation", "annotation")
    }


def _field_types(body: Node, data: bytes) -> dict[str, tuple[Node, str]]:
    """Field name -> its declaration and the text of its type."""
    out: dict[str, tuple[Node, str]] = {}
    for member in body.named_children:
        if member.type != "field_declaration":
            continue
        declared = member.child_by_field_name("type")
        for declarator in member.named_children:
            if declarator.type == "variable_declarator":
                name = _name(declarator, data)
                if name and declared is not None:
                    out[name] = (member, _text(declared, data))
    return out


_COMMENTS = frozenset({"line_comment", "block_comment"})
_TYPES = frozenset(
    {"class_declaration", "interface_declaration", "enum_declaration", "record_declaration", "annotation_type_declaration"}
)


def _named(node: Node | None) -> list[Node]:
    """The named children of ``node`` that are not comments."""
    return [c for c in (node.named_children if node is not None else []) if c.type not in _COMMENTS]


def _broken(node: Node) -> bool:
    return any(n.type == "ERROR" or n.is_missing for n in _walk(node))


def find_class(repo_files: Iterable[tuple[str, str]], name: str, parse: Callable[[str], Node], skip: str) -> ClassFile | None:
    """The one class called ``name`` any JVM source of the checkout declares,
    outside ``skip`` (the test's own file), as a top-level Java class; ``None``
    when there is not exactly one declaration of that name, or a Kotlin source
    declares anything of it (a class, object, typealias or function)."""
    spelled = re.compile(rf"\b(?:class|interface|enum|record|object|typealias|fun|@interface)\s+(?:<[^>]*>\s*)?{re.escape(name)}\b")
    hits: list[ClassFile] = []
    for path, text in repo_files:
        if not spelled.search(text):
            continue
        if path == skip or not path.endswith(".java"):
            return None
        root = parse(text)
        if _broken(root):
            return None
        data = text.encode("utf-8")
        for node in _walk(root):
            if node.type in _TYPES and _name(node, data) == name:
                if node.type != "class_declaration" or node.parent is None or node.parent.type != "program":
                    return None
                hits.append(ClassFile(node, data, path))
    return hits[0] if len(hits) == 1 else None


def _is_key(argument: Node | None, data: bytes, flag_key: str) -> bool:
    """Whether a stub's key argument is the flag's literal, bare or in ``eq(...)``."""
    if argument is None:
        return False
    literal = f'"{flag_key}"'
    if argument.type == "string_literal":
        return _text(argument, data) == literal
    if argument.type == "method_invocation" and _name(argument, data) == "eq" and argument.child_by_field_name("object") is None:
        inner = _named(argument.child_by_field_name("arguments"))
        return len(inner) == 1 and inner[0].type == "string_literal" and _text(inner[0], data) == literal
    return False


def _this_escapes(node: Node) -> bool:
    for n in _walk(node):
        if n.type == "this" and n.parent is not None and n.parent.type != "explicit_constructor_invocation":
            if not (
                n.parent.type == "field_access"
                or (n.parent.type == "method_invocation" and n.parent.child_by_field_name("object") == n)
            ):
                return True
    return False


def _dotted(node: Node, data: bytes) -> list[str]:
    """The identifiers of a (scoped) name, in order, from its parsed nodes."""
    return [_text(n, data) for n in _walk(node) if n.type in ("identifier", "type_identifier")]


class _Scope(dict):
    """Simple name -> full name of each single-type import, and the simple
    names something else in scope could be: a type of the file, a static
    import, a type of the file's own package."""

    blocked: Callable[[str], bool] = staticmethod(lambda name: False)


def _imports(root: Node, data: bytes, repo_files: Callable[[], Iterable[tuple[str, str]]] | None = None) -> _Scope | None:
    """The file's scope (see :class:`_Scope`); ``None`` if two imports disagree."""
    found = _Scope()
    own = {_text(n.child_by_field_name("name"), data) for n in _walk(root) if n.type in _TYPES and n.child_by_field_name("name") is not None}
    statics: set[str] = set()
    for node in root.children:
        if node.type == "import_declaration" and any(c.type == "static" or _text(c, data) == "static" for c in node.children):
            name = next((c for c in node.named_children if c.type in ("scoped_identifier", "identifier")), None)
            parts = _dotted(name, data) if name is not None else []
            if parts:
                statics.add(parts[-1])
    package = next((_text(next((c for c in n.named_children if c.type in ("scoped_identifier", "identifier")), n), data) for n in root.children if n.type == "package_declaration"), "")
    same_package: dict[str, bool] = {}

    def blocked(name: str) -> bool:
        if name in own or name in statics:
            return True
        if name not in same_package:
            spelled = re.compile(rf"\b(?:class|interface|enum|record|@interface)\s+{re.escape(name)}\b")
            declares_package = re.compile(rf"^\s*package\s+{re.escape(package)}\s*(?:;|$)", re.MULTILINE)  # Kotlin: no `;`
            same_package[name] = repo_files is not None and any(
                spelled.search(text) and declares_package.search(text) for _, text in repo_files()
            )
            if repo_files is None:
                same_package[name] = True  # not known: not followed
        return same_package[name]

    found.blocked = blocked
    for node in root.children:
        if node.type != "import_declaration":
            continue
        if any(c.type in ("asterisk", "static") or _text(c, data) in ("*", "static") for c in node.children):
            continue
        name = next((c for c in node.named_children if c.type in ("scoped_identifier", "identifier")), None)
        if name is None:
            continue
        parts = _dotted(name, data)
        if len(parts) < 2:
            continue
        if found.get(parts[-1], ".".join(parts)) != ".".join(parts):
            return None
        found[parts[-1]] = ".".join(parts)
    return found


def _resolve(parts: list[str], imports: _Scope) -> str | None:
    """The full name a (possibly dotted) name stands for here: a qualified
    name as written, or a simple one through the import that binds it."""
    if not parts:
        return None
    if parts[0] in imports or (len(parts) == 1 and parts[0] in _JAVA_LANG):
        if imports.blocked(parts[0]):
            return None
        if parts[0] in imports:
            return ".".join([imports[parts[0]], *parts[1:]])
        return _JAVA_LANG[parts[0]]
    if len(parts) == 1:
        return None
    return ".".join(parts)


def _annotations_follow(
    node: Node, data: bytes, allowed: frozenset[str], imports: _Scope, value: Callable[[str, Node], bool]
) -> bool:
    """Whether every annotation of ``node`` is one of ``allowed`` by its parsed
    name, and the arguments of ``@ExtendWith`` / ``@RunWith`` are the one class
    literal the proof follows."""
    modifiers = next((c for c in node.children if c.type == "modifiers"), None)
    for annotation in (c for c in (modifiers.children if modifiers is not None else []) if c.type in ("marker_annotation", "annotation")):
        name = annotation.child_by_field_name("name")
        full = _resolve(_dotted(name, data), imports) if name is not None else None
        if full not in allowed:
            return False
        if not value(full, annotation):
            return False
    return True


def _class_literal_ok(annotation: Node, data: bytes, imports: _Scope, expected: Callable[[str], bool]) -> bool:
    arguments = annotation.child_by_field_name("arguments")
    given = _named(arguments)
    if len(given) != 1 or given[0].type != "class_literal":
        return False
    target = next((c for c in given[0].named_children if c.type in ("identifier", "type_identifier", "scoped_identifier", "scoped_type_identifier")), None)
    if target is None:
        return False
    full = _resolve(_dotted(target, data), imports)
    return full is not None and expected(full)


def _annotation_value_ok(full: str, annotation: Node, data: bytes, imports: _Scope) -> bool:
    if full == _JUPITER + "extension.ExtendWith":
        return _class_literal_ok(annotation, data, imports, lambda f: f == "org.mockito.junit.jupiter.MockitoExtension")
    if full == "org.junit.runner.RunWith":
        return _class_literal_ok(
            annotation, data, imports,
            lambda f: f in _RUNNERS or (f.rsplit(".", 1)[0] in _RUNNERS and f.rsplit(".", 1)[1] in _RUNNER_NESTED),
        )
    return True


def prove(
    *,
    owner: Node,
    data: bytes,
    stub: Node,
    statements: list[Node],
    tests: list[Node],
    stubs_read: Callable[[Node], bool],
    read_names: frozenset[str],
    flag_key: str,
    repo_files: Callable[[], Iterable[tuple[str, str]]],
    parse: Callable[[str], Node],
    path: str,
) -> tuple[Node, ...] | None:
    """The tests of ``owner`` that can reach the read ``stub`` answers, or
    ``None`` when the class is not one of the shapes above."""
    body = _body(owner)
    if body is None or _broken(owner):
        return None
    fields = _field_types(body, data)
    members = _named(body)
    methods = [m for m in members if m.type == "method_declaration"]
    test_ids = {t.id for t in tests}
    fixtures = [m for m in methods if _markers(m, data) & _FIXTURE]
    others = [m for m in members if m.type != "method_declaration"]
    if _this_escapes(body):
        return None
    # Every annotation is one the proof follows, by its parsed name (a
    # composed or custom one may be a setup, a rule or a runner it cannot see).
    tree = owner
    while tree.parent is not None:
        tree = tree.parent
    imports = _imports(tree, data, repo_files)
    if imports is None:
        return None

    def checked(full: str, annotation: Node) -> bool:
        return _annotation_value_ok(full, annotation, data, imports)

    if not _annotations_follow(owner, data, _CLASS_ANNOTATIONS, imports, checked):
        return None
    for method in methods:
        if not _annotations_follow(method, data, _METHOD_ANNOTATIONS, imports, checked):
            return None
    for member in members:
        if member.type == "field_declaration" and not _annotations_follow(member, data, _FIELD_ANNOTATIONS, imports, checked):
            return None

    # The stubbed mock, and the key its stub names.
    call = next(
        (
            n
            for n in _walk(stub)
            if n.type == "method_invocation" and _name(n, data) in read_names and n.child_by_field_name("object") is not None
        ),
        None,
    )
    if call is None:
        return None
    given_arguments = _named(call.child_by_field_name("arguments"))
    if not given_arguments or not _is_key(given_arguments[0], data, flag_key):
        return None
    holder = call.child_by_field_name("object")
    mock = None
    if holder.type == "identifier":
        mock = _text(holder, data)
    elif holder.type == "field_access" and holder.child_by_field_name("object") is not None and holder.child_by_field_name("object").type == "this":
        mock = _text(holder.child_by_field_name("field"), data)
    if mock is None or mock not in fields:
        return None
    declaration, mock_type = fields[mock]
    declarator = next((c for c in declaration.named_children if c.type == "variable_declarator" and _name(c, data) == mock), None)
    initial = declarator.child_by_field_name("value") if declarator is not None else None
    # Created as a plain mock, `@Mock` without arguments or `mock(X.class)`: a
    # mock with real methods (`CALLS_REAL_METHODS`), settings or a spy runs code.
    plain_annotation = any(
        c.type == "marker_annotation"
        and c.child_by_field_name("name") is not None
        and _resolve(_dotted(c.child_by_field_name("name"), data), imports) == _MOCKITO + "Mock"
        for c in (next((m for m in declaration.children if m.type == "modifiers"), declaration)).children
    )
    plain_creation = initial is not None and re.fullmatch(
        r"(?:Mockito\s*\.\s*)?mock\s*\(\s*[\w.]+\s*\.\s*class\s*\)", _text(initial, data)
    ) is not None
    if not plain_annotation and not plain_creation:
        return None
    if sum(1 for _, t in fields.values() if t == mock_type) != 1:
        return None
    # Every statement of the read outside a test is a stub in a setup method.
    inside = [s for s in statements if owner.start_byte <= s.start_byte < owner.end_byte]
    for statement in inside:
        if any(t.start_byte <= statement.start_byte < t.end_byte for t in tests):
            continue
        member = _member_of(statement, body)
        if member is None or member.type != "method_declaration" or not _markers(member, data) & _SETUP:
            return None

    # The mock appears only in the stub setups and as the argument of `new C(...)`.
    creations: list[Node] = []
    for use in _uses(body, data, mock):
        if any(s.start_byte <= use.start_byte and use.end_byte <= s.end_byte for s in inside):
            continue
        parent = use.parent
        if (
            parent is not None
            and parent.type == "argument_list"
            and parent.parent is not None
            and parent.parent.type == "object_creation_expression"
            and not any(c.type == "class_body" for c in parent.parent.children)
            and parent.parent.child_by_field_name("type") is not None
            and parent.parent.child_by_field_name("type").type == "type_identifier"
        ):
            creations.append(parent.parent)
            continue
        return None
    injected = [n for n, (decl, _) in fields.items() if "InjectMocks" in _markers(decl, data)]
    consumers = {_text(c.child_by_field_name("type"), data) for c in creations}
    if creations and injected:
        return None
    if not creations and not injected:
        return ()  # the mock reaches no class: nothing asks it the read
    if len(consumers) > 1 or len(injected) > 1:
        return None
    if injected:
        cname = injected[0]
        consumer = fields[cname][1]
        if not re.fullmatch(r"\w+", consumer):
            return None
    else:
        consumer = next(iter(consumers))
        names: set[str] = set()
        for creation in creations:
            assign = creation.parent
            if assign is None or assign.type != "assignment_expression" or assign.child_by_field_name("right") != creation:
                return None
            if assign.parent is None or assign.parent.type != "expression_statement":
                return None
            left = assign.child_by_field_name("left")
            if left is None:
                return None
            if left.type == "identifier":
                names.add(_text(left, data))
            elif left.type == "field_access" and left.child_by_field_name("object") is not None and left.child_by_field_name("object").type == "this":
                names.add(_text(left.child_by_field_name("field"), data))
            else:
                return None
        if len(names) != 1:
            return None
        cname = next(iter(names))
        if cname not in fields or fields[cname][1] != consumer or "static" in _text(fields[cname][0], data).split(consumer)[0].split():
            return None

    # The consumer class: a closed shape, so its call graph is its own methods.
    found = find_class(repo_files(), consumer, parse, path)
    if found is None:
        return None
    cls, cdata = found.node, found.data
    cbody = _body(cls)
    if cbody is None or _broken(cls):
        return None
    if any(c.type in ("superclass", "type_parameters", "super_interfaces", "permits") for c in cls.children):
        return None
    if "abstract" in _text(next((c for c in cls.children if c.type == "modifiers"), cls), cdata).split():
        return None
    for n in _walk(cbody):
        if n.type in _TYPES or (n.type == "object_creation_expression" and any(c.type == "class_body" for c in n.children)):
            return None  # a nested, inner, local or anonymous class
    cmembers = _named(cbody)
    if any(m.type == "method_declaration" and _name(m, cdata) in _OBJECT_OVERRIDES for m in cmembers):
        return None
    constructors = [m for m in cmembers if m.type == "constructor_declaration"]
    if not constructors or _this_escapes(cbody):
        return None
    holders: set[str] = set()

    def parameters_of(constructor: Node) -> list[Node]:
        return _named(constructor.child_by_field_name("parameters"))

    def bound(constructor: Node, index: int | None, type_name: str | None) -> str | None:
        declared = parameters_of(constructor)
        if any(p.type != "formal_parameter" for p in declared):
            return None
        if index is None:
            matching = [p for p in declared if _text(p.child_by_field_name("type"), cdata) == type_name]
            if len(matching) != 1:
                return None
            parameter = matching[0]
        else:
            if index >= len(declared):
                return None
            parameter = declared[index]
        pname = _name(parameter, cdata)
        block = constructor.child_by_field_name("body")
        if pname is None or block is None:
            return None
        if any(c.type == "explicit_constructor_invocation" and _text(c, cdata).startswith("this") for c in _walk(block)):
            return None
        used = _uses(block, cdata, pname, bare=True)
        if len(used) != 1:
            return None
        assignment = used[0].parent
        if (
            assignment is None
            or assignment.type != "assignment_expression"
            or assignment.child_by_field_name("right") != used[0]
            or assignment.parent is None
            or assignment.parent.type != "expression_statement"
        ):
            return None
        target = assignment.child_by_field_name("left")
        if target is None:
            return None
        if target.type == "identifier":
            return _text(target, cdata)
        if target.type == "field_access" and target.child_by_field_name("object") is not None and target.child_by_field_name("object").type == "this":
            return _text(target.child_by_field_name("field"), cdata)
        return None

    if injected:
        if len(constructors) != 1:
            return None
        held = bound(constructors[0], None, mock_type)
        if held is None:
            return None
        holders.add(held)
    else:
        for creation in creations:
            given = _named(creation.child_by_field_name("arguments"))
            position = next((i for i, a in enumerate(given) if _uses_mock(a, data, mock)), None)
            if position is None or sum(_uses_mock(a, data, mock) for a in given) != 1 or given[position].type not in ("identifier", "field_access"):
                return None
            arity = [c for c in constructors if len(parameters_of(c)) == len(given)]
            if len(arity) != 1:
                return None
            held = bound(arity[0], position, None)
            if held is None:
                return None
            holders.add(held)
    cfields = _field_types(cbody, cdata)
    for held in holders:
        if held not in cfields or "static" in _text(cfields[held][0], cdata).split("(")[0].split():
            return None

    # Uses of the holding field inside the consumer: receivers of calls only.
    assignments = set()
    for constructor in constructors:
        for held in holders:
            for use in _uses(constructor, cdata, held):
                parent = use.parent
                if parent is not None and parent.type == "assignment_expression" and parent.child_by_field_name("left") == use:
                    assignments.add(use.id)
    seeds: set[str] = set()
    for held in holders:
        scanned: list[Node] = []
        for member in cmembers:
            # A parameter of the member with the field's name hides it for
            # the whole body: only `this.f` names the field there. A local
            # or a lambda's parameter hides it for part of one: not followed.
            own = {_name(p, cdata) for p in _named(member.child_by_field_name("parameters")) if p.type == "formal_parameter"}
            partial = any(
                n.type in ("formal_parameter", "variable_declarator", "catch_formal_parameter", "inferred_parameters")
                and (n.type == "inferred_parameters" and held in _text(n, cdata) or _name(n, cdata) == held)
                and not (n.type == "formal_parameter" and n.parent == member.child_by_field_name("parameters"))
                for n in _walk(member)
            )
            if partial and member.type != "field_declaration":
                return None
            scanned += _uses(member, cdata, held, qualified=held in own)
        for use in scanned:
            if use.id in assignments:
                continue
            invoked = _receiver_call(use)
            if invoked is None:
                return None
            if _name(invoked, cdata) not in read_names:
                continue
            arguments = _named(invoked.child_by_field_name("arguments"))
            first = arguments[0] if arguments else None
            if first is not None and first.type == "string_literal" and _text(first, cdata) != f'"{flag_key}"':
                continue  # a read of a key the stub does not name
            member = _member_of(invoked, cbody)
            if member is None or member.type != "method_declaration":
                return None
            seeds.add(_name(member, cdata) or "")
    if "" in seeds:
        return None
    declared = {_name(m, cdata) for m in cmembers if m.type == "method_declaration"}
    reaching = set(seeds)
    changed = True
    while changed:
        changed = False
        for member in cmembers:
            if member.type != "method_declaration":
                continue
            member_name = _name(member, cdata)
            if member_name not in reaching and _invoked(member, cdata) & reaching:
                reaching.add(member_name or "")
                changed = True
    for member in cmembers:
        if member.type != "method_declaration" and _invoked(member, cdata) & reaching:
            return None
    if "" in reaching:
        return None

    # The test class's instance of the consumer: receiver of calls only.
    direct: dict[int, bool] = {}
    for use in _uses(body, data, cname):
        parent = use.parent
        if parent is not None and parent.type == "assignment_expression" and parent.child_by_field_name("left") == use and any(
            parent.child_by_field_name("right") == c for c in creations
        ):
            continue
        invoked = _receiver_call(use)
        member = _member_of(use, body)
        if invoked is None or member is None or member.type != "method_declaration":
            return None
        called = _name(invoked, data)
        if called not in declared and called not in _OBJECT_METHODS:
            return None
        if called in reaching:
            direct[member.id] = True
    # Reach through every method of the test class, tests and fixtures included.
    by_name: dict[str, list[Node]] = {}
    for m in methods:
        by_name.setdefault(_name(m, data) or "", []).append(m)
    edges = {m.id: _invoked(m, data) & set(by_name) for m in methods}
    reached: set[int] = set(direct)
    changed = True
    while changed:
        changed = False
        for method in methods:
            if method.id in reached:
                continue
            if any(o.id in reached for n in edges[method.id] for o in by_name[n]):
                reached.add(method.id)
                changed = True
    reached_names = {_name(m, data) for m in methods if m.id in reached}
    # Anything that runs around the tests and reaches the read makes every test reach it.
    for fixture in fixtures:
        if fixture.id in reached:
            return None
    for other in others:
        if _invoked(other, data) & reached_names or any(
            u for u in _uses(other, data, cname)
        ):
            return None
    return tuple(t for t in tests if t.id in reached and not stubs_read(t))


def _uses_mock(node: Node, data: bytes, mock: str) -> bool:
    return any((n.type == "identifier" and _text(n, data) == mock) for n in _walk(node))
