"""Whether a PHP test is proven to ask the application for no page.

A Laravel Pennant route middleware that stays still answers by the flag, so a
test that sets the flag and reaches that route keeps its meaning. Which route a
test asks for is not looked at. A test is cleared only when every call in it, in
its hooks and in the helpers of the tests it reaches goes to something known to
send no request:

* a class or function the project declares outside its tests, and what it answers;
* a facade, a class or a function of the short lists below;
* a method of the test case on the list of those that Laravel, PHPUnit and Pest
  define themselves.

Everything else counts as a request: an object of a test class or of unknown
origin, a call by a computed name, a chain on ``it()``, an assertion nobody
declares, the test case handed to other code, code that is included.
"""

from __future__ import annotations

import functools
import posixpath
import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

from tree_sitter import Node

from flag_cleanup import cross_file_php as cp
from flag_cleanup import php_pennant_tests, syntax
from flag_cleanup.php_pennant_tests import CALLS, _walk

#: What a value is: harmless whatever is called on it, the test case, the
#: application's container, something else it holds (a kernel, a router), Pest's expectation, a call that defines a test or a hook, or anything else.
SAFE, CASE, CONTAINER, FETCHED, EXPECTS, DEFINES, OTHER = range(7)

#: Methods of the test case. Each is taken to answer the test case again, so a
#: call on its result is judged like one on the test.
_CASE = frozenset(
    """
    actingAs actingAsGuest be seed from followingRedirects flushHeaders flushSession withoutExceptionHandling
    withExceptionHandling withVite withoutVite withMix withoutMix withMiddleware withoutMiddleware withSession
    withHeader withHeaders withoutHeader withoutHeaders withToken withoutToken withBasicAuth withCookie withCookies
    withUnencryptedCookie withUnencryptedCookies withCredentials withServerVariables setUp tearDown setUpBeforeClass
    tearDownAfterClass afterApplicationCreated beforeApplicationDestroyed fail markTestSkipped markTestIncomplete
    addToAssertionCount expectNotToPerformAssertions expectException expectExceptionCode expectExceptionMessage
    expectExceptionMessageMatches expectExceptionObject expectOutputString expectOutputRegex
    expectsDatabaseQueryCount travelBack instance swap forgetMock assertAuthenticated assertAuthenticatedAs
    assertGuest assertCredentials assertInvalidCredentials assertDatabaseHas assertDatabaseMissing
    assertDatabaseCount assertDatabaseEmpty assertSoftDeleted assertNotSoftDeleted assertModelExists
    assertModelMissing
    """.split()
)
#: PHPUnit's assertions, which answer nothing.
_ASSERTIONS = frozenset(
    """
    assertThat assertCount assertNotCount assertSameSize assertEmpty assertNotEmpty assertTrue assertNotTrue
    assertFalse assertNotFalse assertNull assertNotNull assertSame assertNotSame assertEquals assertNotEquals
    assertEqualsCanonicalizing assertNotEqualsCanonicalizing assertEqualsIgnoringCase assertNotEqualsIgnoringCase
    assertEqualsWithDelta assertNotEqualsWithDelta assertGreaterThan assertGreaterThanOrEqual assertLessThan
    assertLessThanOrEqual assertContains assertNotContains assertContainsEquals assertNotContainsEquals
    assertContainsOnly assertNotContainsOnly assertContainsOnlyInstancesOf assertArrayHasKey assertArrayNotHasKey
    assertArrayIsList assertObjectHasProperty assertObjectNotHasProperty assertInstanceOf assertNotInstanceOf
    assertIsArray assertIsNotArray assertIsBool assertIsNotBool assertIsCallable assertIsFloat assertIsNotFloat
    assertIsInt assertIsNotInt assertIsIterable assertIsNumeric assertIsNotNumeric assertIsObject assertIsNotObject
    assertIsResource assertIsScalar assertIsString assertIsNotString assertMatchesRegularExpression
    assertDoesNotMatchRegularExpression assertStringContainsString assertStringNotContainsString
    assertStringContainsStringIgnoringCase assertStringNotContainsStringIgnoringCase assertStringStartsWith
    assertStringStartsNotWith assertStringEndsWith assertStringEndsNotWith assertStringEqualsFile assertJson
    assertJsonStringEqualsJsonString assertJsonStringNotEqualsJsonString assertJsonStringEqualsJsonFile
    assertFileExists assertFileDoesNotExist assertFileEquals assertDirectoryExists assertDirectoryDoesNotExist
    assertIsReadable
    """.split()
)
#: And those that answer an object of their own, which sends none either.
_CASE_ANSWERS = frozenset(
    """
    artisan blade view component mock partialMock spy createMock createConfiguredMock createStub
    createConfiguredStub prophesize faker travel travelTo freezeTime freezeSecond any once never exactly atLeast
    atLeastOnce returnValue returnCallback throwException equalTo identicalTo callback isTrue isFalse isNull
    anything stringContains
    """.split()
)
#: A closure these are given is handed a mock.
_MOCKS = frozenset({"mock", "partialMock", "spy"})
#: Pest's expectations.
_EXPECTATIONS = frozenset(
    """
    not and each toBe toBeArray toBeBetween toBeBool toBeCallable toBeEmpty toBeFalse toBeFalsy toBeFile toBeFloat
    toBeGreaterThan toBeGreaterThanOrEqual toBeIn toBeInstanceOf toBeInt toBeIterable toBeJson toBeLessThan
    toBeLessThanOrEqual toBeList toBeLowercase toBeNull toBeNumeric toBeObject toBeString toBeTrue toBeTruthy
    toBeUppercase toBeUrl toBeUuid toContain toContainEqual toContainOnlyInstancesOf toEndWith toEqual
    toEqualCanonicalizing toEqualWithDelta toHaveCount toHaveKey toHaveKeys toHaveLength toHaveProperties
    toHaveProperty toHaveSameSize toMatch toMatchArray toMatchObject toStartWith toThrow
    """.split()
)
#: What may follow ``it(…, fn)``, a hook or ``uses(…)`` without being a call on the test.
_MODIFIERS = frozenset(
    """
    with throws throwsIf throwsUnless group skip only todo repeat depends covers coversNothing note issue ticket pr
    in extend extends use uses beforeEach afterEach beforeAll afterAll
    """.split()
)
_HOOKS = frozenset({"beforeEach", "afterEach", "beforeAll", "afterAll"})
_FUNCTIONS = frozenset(
    """
    abs array_combine array_diff array_fill array_flip array_intersect array_key_exists array_key_first
    array_key_last array_keys array_merge array_pop array_push array_reverse array_search array_shift array_slice
    array_sum array_unique array_values basename base64_decode base64_encode bin2hex ceil count date dirname explode
    floor get_class gettype hash hrtime implode in_array intdiv is_a is_array is_bool is_int is_null is_numeric
    is_string iterator_to_array json_decode json_encode lcfirst ltrim max md5 microtime min mktime number_format
    random_int range round rtrim serialize sleep sort sprintf str_contains str_ends_with str_pad str_repeat
    str_replace str_starts_with strlen strpos strrev strtolower strtotime strtoupper substr sys_get_temp_dir tempnam
    time trim ucfirst uniqid unlink usleep var_export __ app_path base_path bcrypt cache class_basename collect
    config config_path csrf_token database_path data_get data_set decrypt dispatch dispatch_sync e encrypt event
    fake info lang_path logger now public_path report resource_path route storage_path str today trans trans_choice
    url auth
    """.split()
)
#: Laravel's facades that send no request, and classes of packages.
_FACADES_AT = "illuminate\\support\\facades\\"
_FACADES = frozenset(
    """
    artisan auth blade broadcast bus cache config cookie crypt date db event exceptions file gate hash lang log mail
    notification password queue ratelimiter redis schema session storage url validator view
    """.split()
)
_CLASSES = frozenset(
    """
    laravel\\pennant\\feature feature carbon\\carbon carbon\\carbonimmutable illuminate\\support\\carbon
    illuminate\\support\\str illuminate\\support\\arr illuminate\\support\\collection illuminate\\support\\sleep
    illuminate\\http\\uploadedfile illuminate\\http\\testing\\file mockery phpunit\\framework\\assert stdclass
    datetime datetimeimmutable dateinterval datetimezone arrayobject exception runtimeexception logicexception
    invalidargumentexception illuminate\\database\\eloquent\\model mockery\\mockinterface
    mockery\\legacymockinterface spatie\\permission\\permissionregistrar
    """.split()
)
#: Of these only some methods send none, and nothing is known of what they answer.
_PARTLY = {
    "http": frozenset(
        "preventStrayRequests fake response assertSent assertNotSent assertSentCount assertSentInOrder assertNothingSent".split()
    ),
    "process": frozenset({"preventStrayProcesses"}),
}
_CONTAINER = frozenset("instance bind singleton scoped forgetInstance".split())
#: Runs the code of a file, whatever it is called on.
_RUNS_A_FILE = frozenset({"getRequire", "requireOnce"})
_TAKES_CLASSES = frozenset({"uses", "use", "extend", "extends"})
#: Take a closure and leave alone what it answers.
_DROPS_ANSWERS = frozenset({"it", "test", "expect", "each"}) | _HOOKS
_SCALARS = frozenset({"int", "float", "string", "bool", "null", "false", "true"})
#: Laravel's own that take a request; a class of the project built on one does too.
_TAKES_REQUESTS = re.compile(r"\w*(?:Kernel|Router|TestCase|Browser|Application)\w*")
_PEST = "pest\\laravel\\"
#: Attributes of a method that is no hook.
_NO_HOOK = re.compile(r"(?:Test|DataProvider|Group|Depends|Covers|Uses|Requires|RunIn|Ticket|Small|Medium|Large|Override)\w*")
_HOOK_NAME = re.compile(r"setUp\w*|tearDown\w*|assertP(?:re|ost)Conditions", re.I)
_HOOK_COMMENT = re.compile(r"@(?:before|after|preCondition|postCondition)")
_CLASS_LINE = re.compile(
    r"^[ \t]*(?:#\[[^\n]*\][ \t]*)?(?:(?:final|abstract|readonly)\s+)*(?:class|interface|trait|enum)\s+(\w+)([^{;]*)\{", re.M
)
_NAMESPACE = re.compile(r"^[ \t]*(?:<\?php\s+)?namespace\s+([\w\\]+)", re.M)
_FUNCTION_LINE = re.compile(r"^[ \t]*function\s+&?\s*(\w+)\s*\(", re.M)
_ADDED = re.compile(r"""\b(?:extend|pipe|intercept)\(\s*['"](\w+)""")
_CLOSURES = ("anonymous_function", "arrow_function")
_MEMBERS = ("member_access_expression", "nullsafe_member_access_expression")
_ASSIGNS = ("assignment_expression", "reference_assignment_expression")
#: What may hold the test case, the container or something it holds.
_HOLDS = (*CALLS, *_MEMBERS, *_ASSIGNS, "object_creation_expression", "subscript_expression", "variable_name")
#: Code that is not written here.
_UNSEEN = (
    "include_expression", "include_once_expression", "require_expression", "require_once_expression",
    "dynamic_variable_name", "shell_command_expression", "scoped_property_access_expression",
)
#: Values that are harmless whatever they are made of: what runs in them is read where it is written.
_VALUES = frozenset(
    """
    string encapsed_string heredoc nowdoc integer float boolean null name qualified_name unary_op_expression
    class_constant_access_expression anonymous_function arrow_function
    """.split()
)
#: How deep helpers are followed.
_DEPTH = 12


class _Asks(Exception):
    """Something may send a request."""


@dataclass
class _Class:
    data: bytes
    name: str
    bases: str
    of_tests: bool


@dataclass
class _Case:
    """What PHPUnit or Pest runs the tests of one class, or one Pest file, with."""

    #: The hooks, each with the block whose tests it runs for, if not for all.
    hooks: list[tuple[bytes, Node, Node | None]] = field(default_factory=list)
    #: The methods of the test case that the project declares, by name.
    methods: dict[str, list[tuple[bytes, Node]]] = field(default_factory=dict)


@dataclass
class _Project:
    """What the checkout declares: its classes by full name, and by name its
    functions, those of its tests, and the expectations the tests add."""

    classes: dict[str, _Class] = field(default_factory=dict)
    functions: set[str] = field(default_factory=set)
    helpers: dict[str, list[tuple[bytes, Node]]] = field(default_factory=dict)
    expectations: set[str] = field(default_factory=set)
    #: Its ``Pest.php`` files, each with its folder.
    pest: list[tuple[bytes, Path]] = field(default_factory=list)
    #: What :func:`_case` has answered, by the file, its path and where its class starts.
    cases: dict[tuple[bytes, str | None, int], _Case] = field(default_factory=dict)

    def harmless(self, fqn: str | None) -> bool:
        """Whether nothing of the class ``fqn`` sends a request: one of the
        project's own code, built on none that takes requests, or a listed one."""
        if fqn is None:
            return False
        if fqn not in self.classes:
            return fqn in _CLASSES or fqn.removeprefix(_FACADES_AT) in _FACADES
        seen: set[str] = set()
        pending = [fqn]
        while pending:
            if (each := pending.pop()) in seen:
                continue
            seen.add(each)
            found = self.classes[each]
            if found.of_tests or b"MakesHttpRequests" in found.data:
                return False
            for word in re.findall(r"\w+", found.bases):
                aliased = re.search(rf"(\w+)\s+as\s+{word}\b".encode(), found.data)
                word = aliased[1].decode() if aliased is not None else word
                if _TAKES_REQUESTS.fullmatch(word) is not None:
                    return False
                pending += [n for n in self.classes if n.rsplit("\\", 1)[-1] == word.lower()]
        return True

    def declaration(self, fqn: str | None) -> list[tuple[bytes, Node]]:
        """The class ``fqn``; none for one of a package."""
        found = self.classes.get(fqn or "")
        return [] if found is None else [
            (found.data, node) for node in _walk(_root(found.data))
            if node.type in cp._CLASS_LIKES and cp._text(node.child_by_field_name("name")) == found.name
        ]


@functools.lru_cache(maxsize=2)
def _project(repo_dir: str) -> _Project:
    from flag_cleanup.piranha_runner import _php_test_file

    found = _Project()
    for path in php_pennant_tests._php_files(repo_dir):
        try:
            data = path.read_bytes()
        except OSError:
            continue
        text, of_tests = data.decode("utf-8", "replace"), _php_test_file(str(path), repo_dir)
        spaces = [(m.start(), m[1]) for m in _NAMESPACE.finditer(text)]
        for line in _CLASS_LINE.finditer(text):
            space = next((name for at, name in reversed(spaces) if at < line.start()), "")
            fqn = f"{space}\\{line[1]}".lower().lstrip("\\")
            if of_tests or fqn not in found.classes:
                found.classes[fqn] = _Class(data, line[1], line[2], of_tests)
        if not of_tests:
            found.functions |= {m[1].lower() for m in _FUNCTION_LINE.finditer(text)}
            continue
        found.expectations |= {m[1] for m in _ADDED.finditer(text)}
        if path.name == "Pest.php":
            found.pest.append((data, path.parent))
        for node in _walk(_root(data)):
            if node.type == "function_definition":
                found.helpers.setdefault(_name_of(node).lower(), []).append((data, node))
    return found


def _root(data: bytes) -> Node:
    return syntax._parse(data.decode("utf-8", "replace"), "php")


def _resolved(node: Node, data: bytes) -> str | None:
    return cp._resolve_class(*php_pennant_tests._names(data), node)


def _name_of(declared: Node) -> str:
    return cp._text(declared.child_by_field_name("name"))


def may_ask(test: Node, data: bytes, repo_dir: str | None, path: str | None = None) -> bool:
    """Whether ``test`` of the file ``path``, a hook around it or a helper they reach may ask the
    application for a page."""
    if repo_dir is None:
        return True
    try:
        _Proof(test, data, _project(repo_dir), path)
    except (_Asks, RecursionError):
        return True
    return False


def _case(project: _Project, data: bytes, owner: Node | None, path: str | None) -> _Case:
    """The hooks and methods around the tests of the class ``owner``, or of the Pest file ``path``."""
    key = data, path, owner.start_byte if owner is not None else -1
    if key in project.cases:
        return project.cases[key]
    found = project.cases[key] = _Case()
    classes = [(data, owner)] if owner is not None else []
    for where, folder in ((data, None), *project.pest) if owner is None else ():
        for call in _walk(_root(where)):
            called = php_pennant_tests._called(call) if call.type in CALLS else ""
            if called in _TAKES_CLASSES | _HOOKS and folder is not None and _elsewhere(call, folder, path):
                continue
            if called in _TAKES_CLASSES:
                for given in cp._arguments(call):
                    if given is not None and given.type == "class_constant_access_expression":
                        classes += project.declaration(_resolved(given.named_children[0], where))
            elif called in _HOOKS:
                found.hooks.append((where, _statement(call), _block(call) if where == data else None))
    seen = set()
    while classes:
        where, owner = classes.pop()
        if (where, owner.start_byte) in seen:
            continue
        seen.add((where, owner.start_byte))
        built_on = [n for c in owner.children if c.type == "base_clause" for n in c.named_children]
        for member in owner.child_by_field_name("body").named_children:
            if member.type == "use_declaration":
                built_on += member.named_children
            elif member.type == "method_declaration":
                found.methods.setdefault(_name_of(member).lower(), []).append((where, member))
                if _is_hook(member):
                    found.hooks.append((where, member, None))
        for name in built_on:
            classes += project.declaration(_resolved(name, where))
    return found


def _elsewhere(call: Node, folder: Path, path: str | None) -> bool:
    """Whether the chain ``call`` of a ``Pest.php`` in ``folder`` is for other files than
    ``path``: every ``in(…)`` in it names plain folders or files, none of which holds it."""
    named: list[str] = []
    link = call
    while link.type in CALLS:
        if php_pennant_tests._called(link) == "in":
            for given in cp._arguments(link) or [None]:
                written = cp._literal(given) if given is not None else None
                if not written or re.search(r"[*?\[\]{}\\]|^/|(?:^|/)\.\.(?:/|$)", written) is not None:
                    return False
                named.append(posixpath.normpath(written).lower())
        if link.parent.type not in CALLS:
            break
        link = link.parent
    while (inner := link.child_by_field_name("object")) is not None:
        link = inner
    if not named or path is None or php_pennant_tests._called(link) not in ("uses", "pest"):
        return False
    try:
        held = Path(path).resolve().relative_to(folder.resolve()).as_posix().lower()
    except ValueError:
        return True
    return not any(name == "." or held == name or held.startswith(f"{name}/") for name in named)


class _Proof:
    """The proof that one test sends no request: raises :class:`_Asks` otherwise."""

    def __init__(self, test: Node, data: bytes, project: _Project, path: str | None):
        self.project = project
        #: What each helper answers; nothing known while it is read.
        self.answers: dict[tuple[bytes, int], int] = {}
        case = _case(project, data, test.parent.parent if test.type == "method_declaration" else None, path)
        self.methods = case.methods
        #: The properties the code sets on the test case, always to something harmless.
        self.properties = {"faker"}
        bodies = [
            _Body(self, where, hook, 0) for where, hook, block in case.hooks
            if hook != test and (block is None or block.start_byte <= test.start_byte and test.end_byte <= block.end_byte)
        ]
        for body in [*bodies, _Body(self, data, test, 0)]:
            body.check()

    def follow(self, helpers: list[tuple[bytes, Node]], depth: int) -> int | None:
        """What a call of ``helpers``, all of one name, answers once each is
        proven; ``None`` when there are none."""
        if helpers and depth >= _DEPTH:
            raise _Asks
        kinds = set()
        for data, node in helpers:
            key = data, node.start_byte
            if key not in self.answers:
                self.answers[key] = OTHER
                body = _Body(self, data, node, depth + 1)
                body.check()
                returned = [n.named_children[0] for n in body.nodes if n.type == "return_statement" and n.named_children]
                self.answers[key] = _one({body.kind(n) for n in returned} or {SAFE})
            kinds.add(self.answers[key])
        return _one(kinds) if kinds else None


class _Body:
    """One test, hook or helper: what its variables hold, and its calls."""

    def __init__(self, proof: _Proof, data: bytes, body: Node, depth: int):
        self.proof, self.data, self.depth = proof, data, depth
        self.nodes = list(_walk(body))
        self.kinds: dict[int, int] = {}
        #: What each variable is given: a value, or a kind.
        self.given: dict[str, list[Node | int]] = {}
        for node in self.nodes:
            if node.type in _ASSIGNS:
                self._bind(node.child_by_field_name("left"), node.child_by_field_name("right"))
            elif node.type == "foreach_statement":
                self._bind(node.named_children[1], node.named_children[0])
            elif node.type in ("simple_parameter", "variadic_parameter"):
                self._bind(node.child_by_field_name("name"), SAFE if self._harmless_parameter(node) else OTHER)
            elif node.type == "catch_clause" and (name := node.child_by_field_name("name")) is not None:
                self._bind(name, SAFE)

    def _bind(self, target: Node, value: Node | int) -> None:
        if target.type == "variable_name":
            self.given.setdefault(cp._text(target), []).append(value)
        elif target.type in _MEMBERS and cp._text(target.child_by_field_name("object")) == "$this":
            self.proof.properties.add(cp._text(target.child_by_field_name("name")))
        elif target.type in ("pair", "list_literal", "array_creation_expression", "array_element_initializer"):
            for each in target.named_children:
                self._bind(each, value)

    def _harmless_parameter(self, parameter: Node) -> bool:
        """Whether a closure is handed a mock there, or something of a harmless type."""
        closure = parameter.parent.parent
        if closure.type not in _CLOSURES:
            return False
        call, typed = _given_to(closure), parameter.child_by_field_name("type")
        if call is not None and php_pennant_tests._called(call) in _MOCKS:
            return True
        if typed is None:
            return False
        names = [n for n in _walk(typed) if n.type in ("named_type", "primitive_type")]
        return bool(names) and all(
            cp._text(n) in _SCALARS if n.type == "primitive_type"
            else self.proof.project.harmless(_resolved(n.named_children[0], self.data))
            for n in names
        )

    def check(self) -> None:
        for node in reversed(self.nodes):  # the inner ones first
            if node.type in _UNSEEN:
                raise _Asks
            if node.type == "variable_name":
                self._variable(node)
            elif node.type in ("string", "encapsed_string", "class_constant_access_expression"):
                self._named(node)
            elif node.type in _ASSIGNS and node.child_by_field_name("left").type != "variable_name":
                if self.kind(node.child_by_field_name("right")) != SAFE:
                    raise _Asks
            if node.type in _HOLDS and cp._text(node) != "$this" and (held := self.kind(node)) in (CASE, CONTAINER, FETCHED):
                if node.parent.type in ("return_statement", "arrow_function"):
                    self._answered(node)
                elif node.parent.type not in (*CALLS, *_MEMBERS, "expression_statement") and (held == CASE or not _stays(node)):
                    raise _Asks  # the test case, the container or what it holds, handed to other code

    def _variable(self, node: Node) -> None:
        if cp._text(node) == "$this":
            if node.parent.type == "return_statement":
                self._answered(node)
            elif node.parent.child_by_field_name("object") != node:
                raise _Asks
        elif cp._text(node) not in self.given:
            raise _Asks  # captured from around the test

    @staticmethod
    def _answered(node: Node) -> None:
        """Refuses a closure that answers the test case to other code. A helper's answer is
        judged where it is called, and a test's or a hook's goes nowhere."""
        function = node.parent
        while function.type not in (*_CLOSURES, "method_declaration", "function_definition"):
            function = function.parent
        call = _given_to(function) if function.type in _CLOSURES else None
        if function.type in _CLOSURES and (call is None or php_pennant_tests._called(call) not in _DROPS_ANSWERS):
            raise _Asks

    def _named(self, node: Node) -> None:
        """Refuses code of the tests handed on by its name: ``->map('openPage')``. The classes
        ``uses(…)`` names are read as the test case (:func:`_case`)."""
        call = _given_to(node)
        if (
            node.type == "class_constant_access_expression" and call is not None
            and php_pennant_tests._called(call) in _TAKES_CLASSES and self.kind(call) == DEFINES
        ):
            return
        project, written = self.proof.project, (cp._literal(node) or "").lower()
        fqn = _resolved(node.named_children[0], self.data) if node.type == "class_constant_access_expression" else written.split("::")[0]
        if written in project.helpers or written.startswith(_PEST) or (fqn in project.classes and project.classes[fqn].of_tests):
            raise _Asks

    def kind(self, node: Node) -> int:
        """What the value of ``node`` is."""
        if node.id not in self.kinds:
            self.kinds[node.id] = OTHER  # while it is read: a variable made of itself
            self.kinds[node.id] = self._kind(node)
        return self.kinds[node.id]

    def _kind(self, node: Node) -> int:
        if node.type in CALLS:
            return self._call(node)
        if node.type == "variable_name":
            if cp._text(node) == "$this":
                return CASE
            return _one({v if isinstance(v, int) else self.kind(v) for v in self.given.get(cp._text(node), [OTHER])})
        if node.type in _MEMBERS:
            held = self.kind(node.child_by_field_name("object"))
            if held == CASE and cp._text(node.child_by_field_name("name")) == "app":
                return CONTAINER
            if held == CASE and cp._text(node.child_by_field_name("name")) not in self.proof.properties:
                raise _Asks
            return SAFE if held == CASE else held
        if node.type == "object_creation_expression":
            if not self.proof.project.harmless(_resolved(node.named_children[0], self.data)):
                raise _Asks
            return SAFE
        if node.type == "subscript_expression" and self.kind(node.named_children[0]) == CONTAINER:
            return SAFE if cp._literal(node.named_children[-1]) == "config" else FETCHED
        if node.type in ("parenthesized_expression", "clone_expression", "subscript_expression"):
            return self.kind(node.named_children[0])
        if node.type in _ASSIGNS:
            return self.kind(node.child_by_field_name("right"))
        if node.type == "array_creation_expression":
            return _one({SAFE, *(self.kind(v) for i in node.named_children if i.type != "comment" for v in i.named_children)})
        if node.type == "binary_expression":
            return OTHER if any(c.type == "??" for c in node.children) else SAFE
        return SAFE if node.type in _VALUES else OTHER

    def _call(self, call: Node) -> int:
        name = call.child_by_field_name("name") or call.child_by_field_name("function")
        if name.type not in ("name", "qualified_name"):
            raise _Asks
        if call.type == "function_call_expression":
            return self._function(name, call)
        called = cp._text(name)
        if called in _RUNS_A_FILE:
            raise _Asks
        scope = call.child_by_field_name("scope")
        if scope is not None:
            if scope.type == "relative_scope":
                return self._on_case(called, cp._text(scope).lower() == "parent")
            fqn = _resolved(scope, self.data)
            if self.proof.project.harmless(fqn):
                return SAFE
            if fqn is not None and called in _PARTLY.get(fqn.removeprefix(_FACADES_AT), ()):
                return OTHER
            raise _Asks
        held = self.kind(call.child_by_field_name("object"))
        if held == CASE:
            return self._on_case(called)
        if held == SAFE or held == DEFINES and called in _MODIFIERS and (
            called != "with" or all(a is not None and cp._literal(a) is None for a in cp._arguments(call))  # a dataset's name
        ):
            return held
        if held == CONTAINER and called in _CONTAINER:
            return OTHER
        if held == CONTAINER and called in ("make", "get"):
            return self._made(call)
        if held == EXPECTS and called in _EXPECTATIONS and called not in self.proof.project.expectations:
            return self._expects(call) if called == "and" else held
        raise _Asks

    def _expects(self, call: Node) -> int:
        if any(a is None or self.kind(a) == CASE for a in cp._arguments(call)):
            raise _Asks
        return EXPECTS

    def _made(self, call: Node) -> int:
        """What the container answers for a class."""
        given = next(iter(cp._arguments(call)), None)
        return SAFE if given is not None and (
            cp._literal(given) == "config" or given.type == "class_constant_access_expression"
            and self.proof.project.harmless(_resolved(given.named_children[0], self.data))
        ) else FETCHED

    def _on_case(self, called: str, inherited: bool = False) -> int:
        if inherited and _HOOK_NAME.fullmatch(called) is not None:
            return CASE  # each of them is read as a hook
        answer = self.proof.follow(self.proof.methods.get(called.lower(), []), self.depth)
        if answer is None and called not in _CASE | _CASE_ANSWERS | _ASSERTIONS:
            raise _Asks
        return CASE if called in _CASE else SAFE if answer is None else answer

    def _function(self, name: Node, call: Node) -> int:
        plain = cp._text(name).lstrip("\\")
        head, _, rest = plain.partition("\\")
        for each in php_pennant_tests._names(self.data)[1]:
            if each.kind == "unreadable":
                raise _Asks
            if each.alias.lower() == head.lower() and each.kind == ("class" if rest else "function"):
                plain = f"{each.target}\\{rest}" if rest else each.target
                break
        short, arguments = plain.rsplit("\\", 1)[-1], cp._arguments(call)
        if plain.lower().startswith(_PEST):
            return self._on_case(short)
        answer = self.proof.follow(self.proof.project.helpers.get(short.lower(), []), self.depth)
        if answer is not None:
            return answer
        if plain == "test" and not arguments:
            return CASE
        if plain in ("it", "test", *_HOOKS) and any(a is not None and a.type in _CLOSURES for a in arguments) or plain in ("uses", "pest"):
            return DEFINES
        if plain == "expect":
            return self._expects(call)
        if plain in ("app", "resolve"):
            return self._made(call) if arguments else CONTAINER
        if plain == "array_map" and arguments and arguments[0] is not None and self.kind(arguments[0]) == SAFE:
            return OTHER
        if plain in _FUNCTIONS or short.lower() in self.proof.project.functions:
            return SAFE
        raise _Asks


def _one(kinds: set[int]) -> int:
    if len(kinds) == 1:
        return next(iter(kinds))
    return CASE if CASE in kinds else FETCHED if kinds & {CONTAINER, FETCHED} else OTHER


def _given_to(value: Node) -> Node | None:
    """The call ``value`` is an argument of."""
    outer = value.parent
    return outer.parent.parent if outer.type == "argument" and outer.parent.parent.type in CALLS else None


def _stays(value: Node) -> bool:
    """Whether ``value``, given to no other code but ``new`` and assertions, is only kept in a
    variable, whose uses are read too, or looked at."""
    outer = value.parent
    if outer.type == "argument":
        call = outer.parent.parent
        return call.type == "object_creation_expression" or call.type in CALLS and (
            php_pennant_tests._called(call) in _ASSERTIONS | {"expect", "and"}
        )
    if outer.type == "assignment_expression":
        return outer.child_by_field_name("left").type == "variable_name" or outer.child_by_field_name("left") == value
    if outer.type == "subscript_expression":
        return outer.named_children[0] == value
    if outer.type == "binary_expression":
        return all(c.type != "??" for c in outer.children)
    return outer.type == "anonymous_function_use_clause"


def _block(call: Node) -> Node:
    """The block ``call`` is written in."""
    block = call.parent
    while block.type not in ("compound_statement", "program"):
        block = block.parent
    return block


def _statement(call: Node) -> Node:
    while call.parent.type in (*CALLS, "expression_statement"):
        call = call.parent
    return call


def _is_hook(method: Node) -> bool:
    before = method.prev_named_sibling
    if _HOOK_NAME.fullmatch(_name_of(method)) is not None or (
        before is not None and before.type == "comment" and _HOOK_COMMENT.search(cp._text(before)) is not None
    ):
        return True
    marks = method.child_by_field_name("attributes")
    return marks is not None and any(
        node.type == "attribute" and _NO_HOOK.fullmatch(cp._text(node.named_children[0]).rsplit("\\", 1)[-1]) is None
        for node in _walk(marks)
    )
