"""A JVM test class whose setup method stubs the REMOVED value of the flag read.

``@BeforeEach void setUp() { when(client.isEnabled("k")).thenReturn(true); }``
answers the read with the value the flag no longer has, so every test of the
class that does not stub the read itself runs the branch this run deletes.

A class with exactly ONE test (not parameterised, not repeated) is decided
without judging reach: the setup stub becomes that test's own stub, so the test
goes with it, and the file goes when that empties it.

A Java class with SEVERAL tests deletes only the ones that can reach the read,
by the closed proof in :mod:`flag_cleanup.jvm_reach` (which follows a few call
shapes and declines on anything else); the others keep running without the stub.
Kotlin classes with several tests still refuse: that deletion is a policy this
pass does not make without the proof.

Anything else refuses instead, leaving the stub for the refusal that was always
there: a test or helper that stubs any mock itself (its order and receiver are
not reasoned about), a class with a superclass, a nested class, a test method
of a kind it does not recognise, a statement of the read that is neither the
stub nor a verification, a class another file names, and a class that runs
through a framework context (Spring's test slices, ``MockMvc``) or reflection.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass

from tree_sitter import Node

_CLASS_NODES = frozenset(
    {
        "class_declaration", "interface_declaration", "enum_declaration", "record_declaration",
        "object_declaration", "companion_object", "annotation_type_declaration",
    }
)
_FUNCTION_NODES = frozenset({"method_declaration", "function_declaration"})
_TOP_LEVEL = frozenset({"program", "source_file"})
_SETUP_AND_TEARDOWN = frozenset(
    {"Before", "BeforeEach", "BeforeAll", "BeforeClass", "After", "AfterEach", "AfterAll", "AfterClass"}
)
#: A class running through a container or reflection reaches code no name shows.
_FRAMEWORK = re.compile(
    r"SpringBootTest|WebMvcTest|DataJpaTest|JsonTest|ContextConfiguration|SpringJUnitConfig|SpringExtension"
    r"|AutoConfigure\w*|MockMvc|WebTestClient|TestRestTemplate|ApplicationContext|\bClass\s*\.\s*forName"
    r"|\.\s*getDeclaredMethod|\.\s*getMethod\s*\(|\bMethodHandle|::class\.java\.get|EventListener"
)
#: A test-looking marker on a method the test pass did not recognise as a test.
_TEST_MARKER = re.compile(r"Test|Theory|Property|Example")
#: Any way of stubbing or re-stubbing a mock, Mockito, BDDMockito, MockK or a hand-rolled one.
_STUBBING = re.compile(
    r"\bwhen\s*\(|\bgiven\s*\(|\bdo(?:Return|Throw|Answer|Nothing|CallRealMethod)\b|\.\s*then\w*\s*\("
    r"|\bwill\w*\s*\(|\b(?:every|coEvery)\s*[{(]|\b(?:justRun|coJustRun|justAwait|coJustAwait)\b|\b(?:reset|clearMocks|clearAllMocks|clearStaticMockk|clearConstructorMockk|clearInvocations)\s*\(|\.\s*(?:returns|answers|throws|andThen)\b"
    r"|\bstub\w*\s*\(|\bmockkStatic\b|\bmockkObject\b"
)


@dataclass(frozen=True)
class Plan:
    """What one class's setup stub decides: the tests that go with it."""

    owner: Node
    tests: tuple[tuple[Node, str], ...]


def _name(node: Node, data: bytes) -> str | None:
    named = node.child_by_field_name("name")
    if named is None:
        named = next((c for c in node.children if c.type.endswith("identifier")), None)
    return data[named.start_byte:named.end_byte].decode("utf-8", "replace") if named is not None else None


def _body(node: Node) -> Node | None:
    return next((c for c in node.children if c.type.endswith("body")), None)


def plan(
    *,
    data: bytes,
    statements: list[Node],
    kind_of: Callable[[Node], tuple[str | None, str | None]],
    removed: Callable[[str], bool],
    enclosing_test: Callable[[Node], Node | None],
    test_name: Callable[[Node], str | None],
    markers: Callable[[Node], set[str]],
    checkout: tuple[str, str] | None,
    named_elsewhere: Callable[[str, tuple[int, int]], bool],
    stub: str,
    verification: str,
    reach: Callable[[Node, Node, list[Node]], tuple[Node, ...] | None] | None = None,
) -> dict[int, Plan]:
    """statement id -> the :class:`Plan` of its class, for each stub of the
    removed value in a top-level test class's setup method that this can decide
    (see the module docstring); empty when anything is unclear."""
    if checkout is None:
        return {}
    candidates: dict[int, Node] = {}
    for statement in statements:
        if enclosing_test(statement) is not None:
            continue
        method = statement.parent
        while method is not None and method.type not in _FUNCTION_NODES:
            if method.type in _CLASS_NODES:
                method = None
                break
            method = method.parent
        if method is None or not markers(method) & {"BeforeEach", "Before"}:
            continue
        body = method.parent
        owner = body.parent if body is not None and body.type.endswith("body") else None
        if owner is None or owner.type not in ("class_declaration",) or owner.parent is None or owner.parent.type not in _TOP_LEVEL:
            continue
        kind, value = kind_of(statement)
        if kind == stub and value is not None and removed(value):
            candidates[statement.id] = owner
    if not candidates:
        return {}
    plans: dict[int, Plan] = {}
    verdicts: dict[int, Plan | None] = {}
    for statement in statements:
        owner = candidates.get(statement.id)
        if owner is None:
            continue
        if reach is not None:
            # Judged per stub: which tests reach the read depends on the mock it stubs.
            verdict = _judge(
                owner, data, statements, kind_of, enclosing_test, test_name, markers, named_elsewhere, checkout, stub,
                statement, reach,
            )
            if verdict is not None:
                plans[statement.id] = verdict
            continue
        if owner.id not in verdicts:
            verdicts[owner.id] = _judge(
                owner, data, statements, kind_of, enclosing_test, test_name, markers, named_elsewhere, checkout, stub
            )
        verdict = verdicts[owner.id]
        if verdict is not None:
            plans[statement.id] = verdict
    return plans


def _judge(
    owner: Node,
    data: bytes,
    statements: list[Node],
    kind_of,
    enclosing_test,
    test_name,
    markers,
    named_elsewhere,
    checkout: tuple[str, str],
    stub: str,
    statement: Node | None = None,
    reach: Callable[[Node, Node, list[Node]], tuple[Node, ...] | None] | None = None,
) -> Plan | None:
    text = data[owner.start_byte:owner.end_byte].decode("utf-8", "replace")
    name = _name(owner, data)
    body = _body(owner)
    if name is None or body is None or _FRAMEWORK.search(text):
        return None
    # A superclass (or any supertype) may bring tests or setup this cannot see,
    # and so may a nested class.
    if any(c.type in ("superclass", "super_interfaces", "delegation_specifier", "delegation_specifiers") or c.type.startswith("extends") for c in owner.children):
        return None
    # A Kotlin `companion object` holding only `const val`s is no nested test
    # class; any other member (a function, an `init` block, a plain `val`) is not followed.
    if any(n != owner and n.type in _CLASS_NODES and n.type != "companion_object" for n in _walk(owner)):
        return None
    for companion in (n for n in _walk(owner) if n.type == "companion_object"):
        members = list((_body(companion) or companion).named_children)
        if any(
            m.type != "property_declaration"
            or "const" not in data[m.start_byte:m.end_byte].decode("utf-8", "replace").split("=", 1)[0].split()
            for m in members
            if m.type not in ("identifier", "type_identifier", "modifiers")
        ):
            return None
    if "Nested" in markers(owner) or "Disabled" in markers(owner) or "Disabled" in {m for n in body.named_children for m in markers(n)}:
        return None
    if named_elsewhere(name, (owner.start_byte, owner.end_byte)):
        return None
    members = list(body.named_children)
    methods = [m for m in members if m.type in _FUNCTION_NODES]
    tests: list[tuple[Node, str]] = []
    for method in methods:
        title = test_name(method)
        if title is not None:
            tests.append((method, title))
        elif any(_TEST_MARKER.search(m) for m in markers(method)):
            return None  # a kind of test this does not recognise
    # One test only: with several, "may reach" deletes most of a class that a
    # person would edit, which is a policy call this pass does not make.
    if any(re.search(r"Parameterized|Repeated|Factory|Template", m) for t, _ in tests for m in markers(t)):
        return None
    if len(tests) > 1:
        # Several tests: only the ones that can reach the read go
        # (:mod:`flag_cleanup.jvm_reach`); the rest keep running.
        if reach is None or statement is None:
            return None
        inside = [s for s in statements if owner.start_byte <= s.start_byte < owner.end_byte]
        for s in inside:
            if enclosing_test(s) is None and kind_of(s)[0] != stub:
                return None
        reached = reach(owner, statement, [t for t, _ in tests])
        if reached is None:
            return None
        titles = {t.id: title for t, title in tests}
        return Plan(owner, tuple((t, titles[t.id]) for t in reached))
    if len(tests) != 1:
        return None
    inside = [s for s in statements if owner.start_byte <= s.start_byte < owner.end_byte]
    # Every statement of the read in the class is a stub: a verification or
    # anything else this does not recognise leaves the class to the refusal.
    for s in inside:
        if enclosing_test(s) is None and kind_of(s)[0] != stub:
            return None
    # A test or helper that stubs any mock itself: not reasoned about.
    for method in methods:
        if not markers(method) & _SETUP_AND_TEARDOWN and _STUBBING.search(data[method.start_byte:method.end_byte].decode("utf-8", "replace")):
            return None
    test, title = tests[0]
    return Plan(owner, ((test, title),))


def _walk(node: Node):
    stack = [node]
    while stack:
        current = stack.pop()
        yield current
        stack.extend(current.children)
