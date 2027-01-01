"""Resolve the test doubles that stub or verify the flag read being removed.

A test that mocks the SDK says, in its stub, which branch it exercises:

    when(client.boolVariation("k", ctx, false)).thenReturn(false)    // Mockito
    client.Setup(c => c.BoolVariation("k", ctx, false)).Returns(false); // Moq
    m.EXPECT().BoolVariation("k", gomock.Any(), false).Return(false)  // gomock

Once the read is folded to the kept value, every such line is about a call
that no longer happens, and what is left of the test is decided by the
stub's own literal:

* **It returns the KEPT value.** The test exercises the branch that stays. The
  stub is dead (and under a strict mock it is an error), so the STUB goes and
  the test keeps running against the kept branch.
* **It returns the REMOVED value.** The test exercises the branch this removal
  deletes, so its assertions describe behaviour the code can no longer
  produce. The whole TEST goes — the same thing the fold just did to the
  branch it tested.
* **A verification of the read** (``verify(client).boolVariation(...)``,
  ``client.Verify(c => c.BoolVariation(...), ...)``, a gomock expectation)
  asserts a call that no longer exists, so it goes whatever the test is about.

Anything not provable from those literals is left alone: a stub returning a
variable or a ``[Theory]`` parameter, a test stubbing BOTH values, a stub in a
setup method or constructor that returns the removed value (no single test to
delete), a DSL spelling no profile here recognises. In every language but C#,
what is left then reaches the existing refusals — the fold turns a leftover
``when(client.boolVariation(…))`` into ``when(true)``, and
``syntax._mock_stubbed_literals`` / Go's ``literal_residues`` refuse the flag
— so an unprovable stub still costs the customer the flag's diff and never a
test that quietly stopped stubbing. C#'s Moq is untouched by the fold (see
``rules/csharp.toml``'s expression-tree guard) and reaches the pull request's
stub caveat instead.

**This runs BEFORE the engine, on the customer's bytes**, and that is not a
preference. Mockito, MockK, Dart mockito, ts-mockito and gomock take a REAL
call (mocktail takes one as the body of a lambda), so the engine folds the
read inside the stub along with every other read, and afterwards there is
nothing left to recognise. Guarding those reads
in the rules instead was rejected when the refusals were written: a
``not_enclosing_node`` per DSL name per language, each able to stop guarding
silently. Reading the stub first needs no rule at all.

**Only when this run folded a real read**, which the runner asks after the
engine (:func:`folded_a_read`), or when another language of the directory
performs one (:func:`performs_a_read`), as Java does under a Kotlin test;
otherwise it undoes the whole transform and runs it again without this pass. A stub sits in
a test while the read it stubs sits in production code, so a repository whose
read the rules cannot match — a key held in a variable — would otherwise get a
pull request that deletes its tests and nothing else.

**The decision is structural, the spelling is per library.** Each profile below
says which nodes hold statements, which are tests, and how each library spells
a stub and a verification. The recognisers are anchored regular expressions
over ONE statement's text: the grammars disagree underneath (Kotlin's
booleans are identifiers, Dart hangs arguments off selectors), and a statement
is already the unit being deleted, so a whole-statement match leaves nothing
partial behind. A statement that mentions the read inside a mocking DSL and
matches no recogniser marks its test as unprovable.

**C# test code says it two more ways**, for a keyless wrapper. A helper whose
``bool`` parameter feeds a stub (``.Returns(on)``) lets each call choose: the
pin (:mod:`flag_cleanup.cs_param_pins`) deletes the stub, the parameter and
every argument passed to it, and each calling test is judged by its
argument, or the default. A test fake -- an inert sibling -- is chosen by
its knob: a write of a literal (``stub.Enabled = false``) is a stub of that
value, and a fake built with one (``new StubGate { Enabled = false }``,
``new FixedGate(false)``) decides its test the same way but is never deleted.
Both are made only in a test project's files, and only for a wrapper that
completes; what they cannot resolve is reported by the wrapper pass and
keeps the wrapper.
"""

from __future__ import annotations

import bisect
import functools
import os
import re
import subprocess
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Iterable, Mapping

from tree_sitter import Node

from flag_cleanup import cs_param_pins, go_defaults, go_setters, go_table_fields, go_test_phases, go_table_stubs, jvm_matchers, jvm_reach, jvm_setup_tests, key_const, kotlin_sentinel, php_pennant_tests, ruby_cuts, ruby_flag_reach, ruby_made_tests, rule_synthesis, syntax, ts_syntax, ts_tests, unused
from flag_cleanup.key_const import (
    _CSHARP_FLAG_READ_CALLEES,
    _DART_FLAG_READ_CALLEES,
    _GO_FLAG_READ_CALLEES,
    _JAVA_FLAG_READ_CALLEES,
    _KOTLIN_FLAG_READ_CALLEES,
    _PHP_FLAG_READ_CALLEES,
    _PYTHON_FLAG_READ_CALLEES,
    _RUBY_FLAG_READ_CALLEES,
    _TS_FLAG_READ_CALLEES,
)

if TYPE_CHECKING:
    from flag_cleanup.python_pin_keys import PinKeys

#: What a removal is reported as. ``test`` carries the test's name.
STUB, VERIFICATION, TEST = "stub", "verification", "test"
#: A Python test class deleted whole because it was pinned to the removed
#: value; carries its name and tests (:class:`python_patches.DeletedClass`).
TEST_CLASS = "test class"
#: A test that set the kept value itself, deleted from a Python class that is
#: pinned to the removed value and stays for its other tests.
KEPT_VALUE_TEST = "kept-value test"
#: One of several definitions of a Python test, another of which stays.
TEST_DEFINITION = "test definition"
#: Ends the text of a deleted Python test of which another definition stays
#: that may or may not run.
OTHER_DEFINITION = "\nanother definition stays"
#: A C# test that read a keyless wrapper's member through a receiver typed as
#: a sibling implementation; carries the test's name.
SIBLING_TEST = "sibling test"
#: A TypeScript or JavaScript test whose only subject was a removed wrapper
#: member, called on an object the test built with an injected fake; carries
#: the test's title.
OWN_TEST = "own unit test"
#: A suite (``describe``) or a whole test file a removal left with no test; the
#: row carries what was left and what went.
EMPTIED_SUITE = "emptied suite"
#: A Go test deleted because it pinned the removed value with a test setter
#: (:mod:`flag_cleanup.go_setters`); carries the test's name.
SETTER_TEST = "setter test"
#: A Java or Kotlin test deleted because its class's setup method stubbed the
#: removed value of the read and the test may reach that read
#: (:mod:`flag_cleanup.jvm_setup_tests`); carries the test's name.
SETUP_TEST = "setup test"
#: A Go test deleted because it can reach the read through a shared helper that pinned the
#: removed value (:mod:`flag_cleanup.go_reach`); carries the test's name.
REACHED_TEST = "reached test"
#: A C# test deleted because a loose double of the read answered it the
#: removed ``false`` by default (:mod:`flag_cleanup.cs_loose_defaults`).
DEFAULT_TEST = "default test"
#: One that relied on that default too, left for the customer's CI to judge.
DEFAULT_TEST_KEPT = "default test kept"
#: A Go table row deleted because its title names the flag in the removed
#: state and the guard left the flag unset (:mod:`flag_cleanup.go_defaults`);
#: carries ``Test/title``.
DEFAULT_ROW = go_defaults.DEFAULT_ROW
#: A Go table row that never set the flag, so ran its registry default, which
#: was the removed branch; carries ``Test/title``.
RELIED_ON_DEFAULT = go_defaults.RELIED_ON_DEFAULT
#: A Go setter of the REMOVED value that stays (outside any test): the read it
#: was meant to steer is folded, so it no longer has an effect. A ``bindings``
#: row carrying the statement (:func:`flag_cleanup.go_setters.inert`).
INERT_OVERRIDE = "override without effect"
#: A TypeScript/JavaScript test file that replaces a module declaring the
#: flag's key constant (:mod:`flag_cleanup.ts_key_mocks`): kept as it is and
#: listed for review. Carries a :class:`MockedModule`.
KEY_MODULE_MOCK = "key module mock"
#: A TypeScript/JavaScript test file that replaces a module a read of the flag
#: goes through (the accessor's, a client's or a hook's) by a module mock with
#: a factory, an object or a manual mock: kept as it is and listed for review,
#: like :data:`KEY_MODULE_MOCK`, in the same section of the pull request.
#: Carries a :class:`MockedModule`.
ACCESSOR_MODULE_MOCK = "accessor module mock"
#: A TS/JS test that uses the shared flag client only with other flags' keys
#: (:mod:`flag_cleanup.ts_other_keys`); a :class:`MockedModule` without a
#: module, whose line is the first use. For a setup file, or a helper one
#: loads, the module is :data:`BEFORE_EVERY_TEST`.
OTHER_FLAGS_TEST = "test of other flags"
BEFORE_EVERY_TEST = "setup"

#: Characters a line of text shown in a log or a pull request must not hold:
#: C0 and C1 controls (CR and LF end a GitHub Actions workflow command's line,
#: so a value holding them could start one) and the Unicode line and
#: paragraph separators.
_UNPRINTABLE = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]")


def one_line(text: str) -> str:
    """``text`` as one plain line: every control character (newlines
    included) becomes a space, and runs of whitespace collapse to one."""
    return " ".join(_UNPRINTABLE.sub(" ", text).split())


@dataclass(frozen=True)
class MockedModule:
    """The text of a :data:`KEY_MODULE_MOCK` or :data:`ACCESSOR_MODULE_MOCK`
    row: the mocked module as the call spells it (customer source, made one
    line by :func:`one_line` here), and the 1-based line of the call. Two
    fields, never joined into one string: a specifier is the customer's text,
    and a separator inside it would let it rewrite the line number."""

    module: str
    line: int

    @classmethod
    def of(cls, module: str, line: int) -> "MockedModule":
        return cls(one_line(module), int(line))
#: A C# test helper's parameter removed by a pin (:mod:`flag_cleanup.cs_param_pins`),
#: one per helper; carries its signature and how many calls lost the argument.
PINNED_PARAMETER = "pinned parameter"
#: The statements of a C# test that set a fake's knob to the removed value
#: and back (:func:`_phases`); carries the test's name and the first write.
TEST_PHASE = "test phase"
#: A ``[Theory]`` that lost the rows passing the removed value to a helper.
TEST_ROWS = "test rows"
#: A member that called a public test helper (:mod:`flag_cleanup.cs_shared_pins`)
#: with the removed value, or a private one relying on a default that is the
#: removed value, and now runs with the kept one; carries the member and its
#: line, for review.
REBUILT = "rebuilt with the kept value"
#: A C# stub of the read kept, answering the kept literal, because a read of
#: the key survives the run (:func:`_pinned_stub`); carries the line as left.
PINNED_STUB = "stub pinned to the kept value"
#: What hides a pinned stub's read from the engine while it runs: prefixed to
#: the read's name, it is no accessor the rules or the passes match, and
#: :func:`unpin` takes it out again before anything judges the result.
PIN_MARK = "__ff_pinned_"
#: A C# test with a phase cut (:data:`TEST_PHASE`) whose name still states
#: the branch the cut took (``…_UntilTheGateIsOn``); carries the test's name
#: (:mod:`flag_cleanup.cs_kept_tests`).
FALSE_TITLE = "false title"
#: A ``[Theory]`` the run left with one ``[InlineData]`` row, rewritten as a
#: ``[Fact]`` with each parameter's value written where it was read; carries
#: the test's name and the values.
THEORY_FACT = "theory made a fact"
#: A doc comment on a member the run edited that counts gates (``both``,
#: ``either``, ``each gate``, ``two gates``), which one fewer may have made
#: wrong; reported, never edited. Carries ``member: "the sentence"``.
COUNT_WORD = "counts gates"
#: A kept C# test whose name held the removed gate's kept state as a part of
#: its own (``…_GateOn_…``), renamed without it; carries ``old\nnew``.
RENAMED_METHOD = "renamed test method"
#: A kept C# test whose name spoke of several gates (``EitherGateOff``),
#: renamed for the one gate fake it still sets (``PlanGateOff``); carries
#: ``old\nnew`` like :data:`RENAMED_METHOD`.
RENAMED_FOR_GATE = "test renamed for the gate left"
#: A kept C# test whose name still states the removed gate's state and was
#: not renamed; carries the test's name and why.
GATE_NAMED = "named for the gate"
#: A kept C# test the run shrank whose remaining statements begin
#: the way a sibling test's do (:mod:`flag_cleanup.cs_kept_tests`); carries the
#: test's name and why, as ``name: reason``.
DUPLICATE_TEST = "may duplicate"
#: A :data:`FALSE_TITLE` test whose arrangement and act were, token for
#: token, a sibling's, and which then only asserted: its assertions moved to
#: the end of the sibling and the test was deleted; carries
#: ``name\nsibling\nassertions moved``.
FOLDED_TEST = "folded into a sibling"

#: An argument list's tail after the key: balanced to three levels, which
#: covers matchers such as ``any(Context.class)`` and ``It.IsAny<C>()``.
_BALANCED = r"(?:[^()]|\((?:[^()]|\((?:[^()]|\([^()]*\))*\))*\))*"
_TAIL = rf"(?:\s*,{_BALANCED})?\)"
#: A receiver chain ending in a dot: ``client.``, ``this.client.``, ``m.EXPECT().``.
_CHAIN = r"(?:[\w$!?]+(?:\(\s*\))?\s*\.\s*)+"
#: A bare mock expression, as handed to ``verify(...)`` or ``when(...)``.
_MOCK = r"[\w$.!?]+"
_BOOL = r"(?P<value>true|false)"
#: Explicit type arguments on a Mockito entry point, which a call may need to
#: pick a generic overload: Java writes them after the qualifier
#: (``Mockito.<Boolean>when(…)``), Kotlin after the name
#: (``Mockito.`when`<Boolean>(…)``, ``whenever<Boolean>(…)``). Nested once:
#: ``<Map<String, Boolean>>``. They choose a type, never which call is stubbed.
_TYPE_ARGUMENTS = r"<[^<>()]*(?:<[^<>()]*>[^<>()]*)*>"
_JAVA_TYPE_ARGUMENTS = rf"(?:{_TYPE_ARGUMENTS}\s*)?"
_KOTLIN_TYPE_ARGUMENTS = rf"(?:\s*{_TYPE_ARGUMENTS})?"
#: mockito-kotlin's stub openers, which its infix `doReturn` follows.
_KOTLIN_WHEN = rf"(?:whenever|`when`){_KOTLIN_TYPE_ARGUMENTS}"
#: ``lenient()`` before a stub: the same stub, exempt from strict stubs.
_LENIENT = r"(?:(?:Mockito\s*\.\s*)?lenient\s*\(\s*\)\s*\.\s*)?"
#: Mockito's and BDDMockito's stub openers, in either language's spelling.
_MOCKITO_WHEN = (
    rf"{_LENIENT}(?:(?:Mockito|BDDMockito)\s*\.\s*{_JAVA_TYPE_ARGUMENTS})?(?:when|`when`|whenever|given){_KOTLIN_TYPE_ARGUMENTS}"
)
#: ``doReturn(v).when(mock)``'s ``when``, and ``verify(mock)``: Kotlin must
#: backtick ``when``, its own keyword, and mockito-kotlin also spells it
#: ``whenever``.
_MOCKITO_DO_WHEN = rf"{_JAVA_TYPE_ARGUMENTS}(?:when|`when`|whenever){_KOTLIN_TYPE_ARGUMENTS}"
_MOCKITO_VERIFY = rf"(?:Mockito\s*\.\s*{_JAVA_TYPE_ARGUMENTS})?verify{_KOTLIN_TYPE_ARGUMENTS}"
#: A C# wrapper stub's value: a literal, or a name a helper's parameter may
#: hold (:mod:`flag_cleanup.cs_param_pins`).
_VALUE = r"(?:(?P<value>true|false)|(?P<param>[A-Za-z_]\w*))"


def _cs_returns(methods: str, value: str) -> str:
    """A C# stub's ``.Returns(<value>)``, where a Task-returning read is
    usually given its value wrapped: ``Task.FromResult(true)``,
    ``Task.FromResult<bool>(true)``, ``new ValueTask<bool>(true)`` or
    ``ValueTask.FromResult(true)``. The wrapper is matched whole, so a
    wrapped call or a chained ``.ContinueWith`` decides nothing."""
    generic = r"(?:\s*<\s*bool\s*>)?"
    wrapper = (
        rf"(?:(?:Value)?Task\s*\.\s*FromResult{generic}|new\s+ValueTask\s*<\s*bool\s*>)\s*\(\s*"
    )
    return rf"(?:{methods})\(\s*(?P<wrapped>{wrapper})?{value}\s*(?(wrapped)\)\s*)\)"

#: A C# stub's answer, wherever its statement spells it: what a pin rewrites.
_STUB_ANSWER = re.compile(_cs_returns(r"\b(?:Returns(?:Async|ForAnyArgs)?)", _VALUE))
#: A Moq setup anywhere in a stub's statement: never pinned. A pinned setup is
#: one the test no longer reaches, so anything that verifies every setup of its
#: mock fails the test, and the mock's object reaches code the run cannot read
#: (an extension method, a package helper, a fixture, reflection over a field)
#: that can take the mock back and do that.
_MOQ_SETUP = re.compile(r"\.\s*Setup\w*\s*\(")


def _pinned_stub(
    node: Node, data: bytes, mention: re.Pattern[str], treatment: bool, flag_key: str, checkout: str | None
) -> str | None:
    """``node``, a C# stub of the read, answering the kept literal, with its
    read hidden from the engine (:data:`PIN_MARK`) and the key spelled as a
    string; ``None`` when its statement does not spell exactly one answer
    this can rewrite, or spells the key in a way it cannot, and for every
    Moq setup (:data:`_MOQ_SETUP`).

    A read of the key the run leaves still asks the double, so the double must
    go on answering what the fold gives every read it took: the kept value.
    The key is spelled ``"<key>"`` because the constant it named may be one
    the run deletes, or one a proven reader must stop naming.
    """
    text = _text(node, data)
    answers = list(_STUB_ANSWER.finditer(text))
    if PIN_MARK in text or len(answers) != 1 or _MOQ_SETUP.search(text) is not None:
        return None
    group = "value" if answers[0].group("value") is not None else "param"
    edits = [(*answers[0].span(group), "true" if treatment else "false")]
    literal = f'"{flag_key}"'
    names: frozenset[str] | None = None
    for read in mention.finditer(text):
        edits.append((read.start(), read.start(), PIN_MARK))
        opened = text.index("(", read.start())
        start = opened + 1 + (len(text[opened + 1 : read.end()]) - len(text[opened + 1 : read.end()].lstrip()))
        spelled = text[start : read.end()]
        if spelled == literal:
            continue
        named = re.fullmatch(r"(?:nameof\s*\(\s*)?(?:@?[A-Za-z_]\w*\s*\.\s*)*@?([A-Za-z_]\w*)(\s*\))?", spelled)
        if named is None or spelled.startswith("nameof") != (named.group(2) is not None):
            return None
        if spelled.startswith("nameof"):
            if named.group(1) != flag_key:
                return None
        else:
            if names is None:
                names = _checkout_key_names(checkout, flag_key) if checkout else frozenset()
            if named.group(1) not in names:
                return None  # an enum member, or a name this cannot tell is the key's string
        edits.append((start, read.end(), literal))
    if len(edits) == 1:
        return None
    for start, end, replacement in sorted(edits, key=lambda e: (e[0], e[1]), reverse=True):
        text = text[:start] + replacement + text[end:]
    return text


def unpin(text: str) -> str:
    """``text`` with every pinned stub's read spelled as the customer wrote it."""
    return text.replace(PIN_MARK, "")

#: The words a statement must hold to be a test-double line at all. A read
#: with none of them is a real read, and the engine folds it.
_DSL = re.compile(
    r"\b(?:when|`when`|whenever|given|every|coEvery|verify|coVerify|verifyNever|"
    r"Verify|VerifyGet|Setup|SetupGet|EXPECT|doReturn|Returns|ReturnsAsync|ReturnsForAnyArgs|"
    r"Received|DidNotReceive|thenReturn|thenResolve|willReturn|withArgs|CallTo)\b"
)


@dataclass(frozen=True)
class Removal:
    """One thing this pass deleted, for the pull request body."""

    kind: str
    #: A deleted line's whitespace-collapsed text, or a deleted test's name.
    text: str


@dataclass(frozen=True)
class _Profile:
    #: Node types whose named children are statements.
    blocks: frozenset[str]
    #: ``(kind, pattern)``; a stub pattern captures ``value``. Built per run
    #: from the read names and key spellings.
    patterns: Callable[[str, str], list[tuple[str, str]]]
    #: The test's name if ``node`` is a single test this pass may delete whole.
    test_name: Callable[[Node, bytes], str | None]
    parse: Callable[[str, str], Node]
    reads: frozenset[str]
    #: Node types holding statements unless a mocking DSL owns them: Kotlin's
    #: `every { read }` lambda describes a read, and holds no line of a test.
    lambda_blocks: frozenset[str] = frozenset()


def _text(node: Node, data: bytes) -> str:
    return data[node.start_byte : node.end_byte].decode("utf-8", "replace")


def _walk(node: Node) -> Iterable[Node]:
    stack = [node]
    while stack:
        current = stack.pop()
        yield current
        stack.extend(reversed(current.children))


def _simple_name(text: str) -> str:
    """``@org.junit.Test(timeout = 1)`` -> ``Test``."""
    text = text.lstrip("@[ ").split("(", 1)[0].strip()
    return text.rsplit(".", 1)[-1].removesuffix("Attribute")


#: Marks a single test. In C# any PARAMETERISED marker beside it disqualifies
#: the method: its stub's value may be one row of a table, not the whole test.
#: On the JVM such a method is a test: a stub of a row (`thenReturn(value)`)
#: matches no recogniser, so it stays unprovable, and a literal holds in every
#: row.
_TEST_MARKERS = frozenset({"Test", "Fact", "TestMethod"})
_PARAMETERISED_MARKERS = frozenset(
    {
        "ParameterizedTest", "RepeatedTest", "TestFactory", "TestTemplate",
        "Theory", "TestCase", "TestCaseSource", "DataRow", "DataTestMethod",
        "InlineData", "MemberData", "ClassData", "Values", "Combinatorial",
        "Sequential", "Range", "Random", "AutoData", "InlineAutoData",
    }
)


def _marked_test(markers: list[str], node: Node, data: bytes) -> str | None:
    names = {_simple_name(m) for m in markers}
    if not names & _TEST_MARKERS or names & _PARAMETERISED_MARKERS:
        return None
    # TestNG parameterises through the marker itself.
    if any("dataProvider" in m for m in markers):
        return None
    name = node.child_by_field_name("name")
    return _text(name, data) if name is not None else None


def _jvm_marked(markers: list[str]) -> bool:
    return bool({_simple_name(m) for m in markers} & (_TEST_MARKERS | _PARAMETERISED_MARKERS))


def _java_test(node: Node, data: bytes) -> str | None:
    if node.type != "method_declaration":
        return None
    modifiers = next((c for c in node.children if c.type == "modifiers"), None)
    if modifiers is None:
        return None
    markers = [
        _text(c, data) for c in modifiers.children if c.type in ("marker_annotation", "annotation")
    ]
    name = node.child_by_field_name("name")
    return _text(name, data) if _jvm_marked(markers) and name is not None else None


#: minutest, Spek and Kotest: a single test, or a group whose `before {}` a
#: stub of the removed value sends with every test under it.
_KOTLIN_TEST_CALLEES = frozenset({"test", "it", "should", "context", "describe"})
#: Kotest styles whose tests are a string invoked with a lambda, ``"title" { … }``.
#: Anywhere else that call is whatever ``String.invoke`` the file brings in.
_KOTEST_STRING_SPECS = frozenset({"StringSpec", "WordSpec", "FreeSpec"})


def _plain_title(title: Node, data: bytes) -> str | None:
    """A string literal's text, when it has no interpolation."""
    parts = [c for c in title.named_children if "comment" not in c.type]
    return _text(parts[0], data) if len(parts) == 1 and parts[0].type == "string_content" else None


def _in_kotest_string_spec(node: Node, data: bytes) -> bool:
    """``node`` sits in a class or object extending a style of
    :data:`_KOTEST_STRING_SPECS`, by its lambda or its ``init``."""
    ancestor = node.parent
    while ancestor is not None and ancestor.type not in ("class_declaration", "object_declaration", "object_literal"):
        ancestor = ancestor.parent
    if ancestor is None:
        return False
    specifiers = next((c for c in ancestor.children if c.type == "delegation_specifiers"), None)
    if specifiers is None:
        return False
    return any(
        c.type == "user_type" and _text(c, data).rsplit(".", 1)[-1] in _KOTEST_STRING_SPECS
        for specifier in specifiers.named_children
        for invocation in specifier.named_children
        if invocation.type == "constructor_invocation"
        for c in invocation.named_children
    )


def _kotest_test_position(node: Node, data: bytes) -> bool:
    """``node`` is a statement of a Kotest string spec's own lambda, its
    ``init``, or a container's body. Anywhere deeper, as in a test's body,
    ``"x" { … }`` is the file's own ``String.invoke`` DSL, not a test."""
    body = node.parent
    holder = body.parent if body is not None else None
    if holder is None or not _in_kotest_string_spec(node, data):
        return False
    if body.type == "block":
        return holder.type == "anonymous_initializer"
    if body.type != "lambda_literal":
        return False
    if holder.type == "value_argument":
        invocation = holder.parent.parent if holder.parent is not None else None
        return invocation is not None and invocation.type == "constructor_invocation"
    return holder.type in ("infix_expression", "binary_expression") and _kotlin_container_body(holder, data) == body


def _kotlin_call_test(node: Node, data: bytes) -> str | None:
    """``test("title") { … }``, or Kotest's ``"title" { … }``, and the title
    with no interpolation."""
    call = node.named_children[0] if node.named_children else None
    if call is None or not any(c.type == "annotated_lambda" for c in node.children):
        return None
    if call.type == "string_literal":
        return _plain_title(call, data) if _kotest_test_position(node, data) else None
    if call.type != "call_expression":
        return None
    callee = call.named_children[0]
    arguments = next((c for c in call.children if c.type == "value_arguments"), None)
    if callee.type != "identifier" or _text(callee, data) not in _KOTLIN_TEST_CALLEES or arguments is None:
        return None
    values = [c for c in arguments.named_children if c.type == "value_argument"]
    title = values[0].named_children[0] if len(values) == 1 and values[0].named_children else None
    if title is None or title.type != "string_literal":
        return None
    return _plain_title(title, data)


#: WordSpec's ``"x" should { … }`` and ``"x" When { … }`` containers.
_KOTEST_INFIX_CONTAINERS = frozenset({"should", "When", "`when`"})


def _kotlin_container_body(node: Node, data: bytes) -> Node | None:
    """The lambda holding a container's tests: a call-shaped test's
    (``context("x") { … }``), or a Kotest string spec's ``"x" should { … }``
    or FreeSpec ``"x" - { … }``."""
    if node.type == "call_expression" and _kotlin_call_test(node, data) is not None:
        annotated = next((c for c in node.children if c.type == "annotated_lambda"), None)
        return next((c for c in annotated.named_children if c.type == "lambda_literal"), None) if annotated else None
    children = node.named_children
    if (
        node.type not in ("infix_expression", "binary_expression")
        or len(children) not in (2, 3)
        or children[0].type != "string_literal"
        or children[-1].type != "lambda_literal"
        or not _in_kotest_string_spec(node, data)
    ):
        return None
    if node.type == "infix_expression":
        infix = children[1] if len(children) == 3 else None
        return children[-1] if infix is not None and _text(infix, data) in _KOTEST_INFIX_CONTAINERS else None
    operator = node.child_by_field_name("operator")
    return children[-1] if len(children) == 2 and operator is not None and _text(operator, data) == "-" else None


def _kotlin_emptied_containers(tests: list[tuple[Node, str, str]], data: bytes) -> list[tuple[Node, str, str]]:
    """``tests``, with a container whose every statement is a deleted test
    deleted in their place, outward until a container keeps a line."""
    while True:
        by_parent: dict[int, list[tuple[Node, str, str]]] = {}
        for entry in tests:
            if entry[0].parent is not None:
                by_parent.setdefault(entry[0].parent.id, []).append(entry)
        for gone in by_parent.values():
            body = gone[0][0].parent
            statements = [c for c in body.named_children if "comment" not in c.type]
            container = body.parent.parent if body.parent is not None and body.parent.type == "annotated_lambda" else body.parent
            ids = {test.id for test, _, _ in gone}
            if (
                container is None
                or _kotlin_container_body(container, data) != body
                or {s.id for s in statements} != ids
            ):
                continue
            tests = [entry for entry in tests if entry[0].id not in ids]
            tests.append((container, ", ".join(name for _, name, _ in gone), gone[0][2]))
            break
        else:
            return tests


def _kotlin_test(node: Node, data: bytes) -> str | None:
    if node.type == "call_expression":
        return _kotlin_call_test(node, data)
    if node.type != "function_declaration":
        return None
    modifiers = next((c for c in node.children if c.type == "modifiers"), None)
    if modifiers is None:
        return None
    markers = [_text(c, data) for c in modifiers.children if c.type == "annotation"]
    name = next((c for c in node.children if c.type in ("identifier", "simple_identifier")), None)
    return _text(name, data) if _jvm_marked(markers) and name is not None else None


def _csharp_test(node: Node, data: bytes) -> str | None:
    if node.type != "method_declaration":
        return None
    markers = [
        _text(attribute, data)
        for attribute_list in node.children
        if attribute_list.type == "attribute_list"
        for attribute in attribute_list.named_children
        if attribute.type == "attribute"
    ]
    return _marked_test(markers, node, data)


def _enclosing_parameterised_test(statement: Node, data: bytes) -> tuple[Node | None, str | None]:
    """The C# test method around ``statement`` that a parameterised marker (``[Theory]``,
    ``[TestCase]``, a data attribute) makes a test, or ``(None, None)``."""
    ancestor = statement.parent
    while ancestor is not None:
        if ancestor.type == "method_declaration":
            markers = {
                _simple_name(_text(attribute, data))
                for attribute_list in ancestor.children
                if attribute_list.type == "attribute_list"
                for attribute in attribute_list.named_children
                if attribute.type == "attribute"
            }
            name = ancestor.child_by_field_name("name")
            if markers & (_TEST_MARKERS | _PARAMETERISED_MARKERS) and name is not None:
                return ancestor, _text(name, data)
            return None, None
        ancestor = ancestor.parent
    return None, None


def _direct_statement(statement: Node, test: Node) -> bool:
    """Whether ``statement`` is a statement of the C# test method ``test``'s
    own body, not one under a condition, a loop, a lambda or a nested block."""
    body = test.child_by_field_name("body")
    return body is not None and statement.parent is not None and statement.parent.id == body.id


def _go_test(node: Node, data: bytes) -> str | None:
    """``func TestX(t *testing.T)``, or one ``t.Run("name", func(…) {…})`` subtest."""
    if node.type == "function_declaration":
        name = node.child_by_field_name("name")
        parameters = node.child_by_field_name("parameters")
        if (
            name is not None
            and re.fullmatch(r"Test[A-Z_0-9]\w*|Test", _text(name, data))
            and parameters is not None
            and "*testing.T" in _text(parameters, data)
        ):
            return _text(name, data)
        return None
    if node.type != "expression_statement" or not node.named_children:
        return None
    call = node.named_children[0]
    if call.type != "call_expression":
        return None
    function = call.child_by_field_name("function")
    arguments = call.child_by_field_name("arguments")
    if (
        function is None
        or function.type != "selector_expression"
        or arguments is None
        or len(arguments.named_children) != 2
    ):
        return None
    field_node = function.child_by_field_name("field")
    title, body = arguments.named_children
    if (
        field_node is None
        or _text(field_node, data) != "Run"
        or title.type != "interpreted_string_literal"
        or body.type != "func_literal"
    ):
        return None
    return _text(title, data)[1:-1]


def _dart_test(node: Node, data: bytes) -> str | None:
    """``test('title', () { … });`` and ``testWidgets(…)``."""
    if node.type != "expression_statement" or len(node.named_children) < 2:
        return None
    callee, selector = node.named_children[0], node.named_children[1]
    if callee.type != "identifier" or _text(callee, data) not in ("test", "testWidgets"):
        return None
    match = re.match(r"\(\s*(['\"])(.*?)\1\s*,", _text(selector, data), re.DOTALL)
    return match.group(2) if match else None


#: ``it``/``test`` and their ``.only``/``.skip``/``x``/``f`` spellings — a
#: single test, never a ``describe`` group.
_TS_TEST_CALLEES = frozenset({"it", "test", "fit", "xit", "ftest", "xtest"})


def _ts_test(node: Node, data: bytes) -> str | None:
    if node.type != "expression_statement" or not node.named_children:
        return None
    call = node.named_children[0]
    if call.type != "call_expression":
        return None
    callee = call.child_by_field_name("function")
    arguments = call.child_by_field_name("arguments")
    if callee is None or arguments is None or not arguments.named_children:
        return None
    if callee.type == "member_expression":
        callee = callee.child_by_field_name("object")
    if callee is None or callee.type != "identifier" or _text(callee, data) not in _TS_TEST_CALLEES:
        return None
    title = arguments.named_children[0]
    if title.type != "string":
        return None
    return "".join(_text(c, data) for c in title.named_children)


def ts_each_rows(node: Node) -> Node | None:
    """The rows argument of ``it.each(<rows>)("title", cb)`` (``test.each``, and
    with ``.only``/``.skip``/``.concurrent`` before ``.each``) when ``node`` is
    that statement; else ``None``. A tagged-template table is not read."""
    if node.type != "expression_statement" or not node.named_children:
        return None
    call = node.named_children[0]
    if call.type != "call_expression":
        return None
    each = call.child_by_field_name("function")
    if each is None or each.type != "call_expression":
        return None
    member = each.child_by_field_name("function")
    rows = each.child_by_field_name("arguments")
    if member is None or member.type != "member_expression" or rows is None or rows.type != "arguments":
        return None
    prop = member.child_by_field_name("property")
    if prop is None or prop.text != b"each":
        return None
    root = member.child_by_field_name("object")
    while root is not None and root.type == "member_expression":
        root = root.child_by_field_name("object")
    if root is None or root.type != "identifier" or root.text.decode("utf-8", "replace") not in _TS_TEST_CALLEES:  # root-text-ok: an identifier node, not a tree root
        return None
    named = [c for c in rows.named_children if c.type != "comment"]
    return named[0] if len(named) == 1 else None


def ts_owned_test(node: Node, data: bytes) -> str | None:
    """:func:`_ts_test`, and also the title of a parametrised ``it.each(rows)``
    test (:func:`ts_each_rows`): the shapes a wrapper's own unit test may take."""
    title = _ts_test(node, data)
    if title is not None or ts_each_rows(node) is None:
        return title
    arguments = node.named_children[0].child_by_field_name("arguments")
    first = arguments.named_children[0] if arguments is not None and arguments.named_children else None
    if first is None or first.type != "string":
        return None
    return "".join(_text(c, data) for c in first.named_children)


#: RSpec's examples and ActiveSupport's ``test "…" do``, each with its focused
#: and skipped spellings: a single test.
_RUBY_TEST_CALLEES = frozenset(
    {"it", "specify", "example", "scenario", "test", "fit", "fspecify", "fexample", "xit", "xspecify", "xexample"}
)
#: A group whose ``before`` a stub of the removed value sends with every test
#: under it, unless it is the file's outermost: see :func:`_ruby_test`.
_RUBY_GROUP_CALLEES = frozenset({"context", "describe", "feature", "fcontext", "fdescribe", "xcontext", "xdescribe"})


def _ruby_callee(node: Node, data: bytes) -> str | None:
    """A call's method name, when it takes a block and has no receiver but
    ``RSpec``."""
    if node.type != "call" or node.child_by_field_name("block") is None:
        return None
    receiver = node.child_by_field_name("receiver")
    if receiver is not None and _text(receiver, data) != "RSpec":
        return None
    method = node.child_by_field_name("method")
    return _text(method, data) if method is not None else None


def _ruby_test(node: Node, data: bytes) -> str | None:
    """A Minitest method, an example, or a group inside another group.

    The outermost group is not one: it is the file's tests, of whatever they
    are about, so a ``before`` there stubbing the removed value leaves no one
    test to delete, as a ``setUp`` does not. Its stub stays, and keeps the
    wrapper."""
    if node.type == "method":
        name = node.child_by_field_name("name")
        return _text(name, data) if name is not None and _text(name, data).startswith("test_") else None
    if (made := ruby_made_tests.name_of(node)) is not None:
        return made
    callee = _ruby_callee(node, data)
    if callee in _RUBY_GROUP_CALLEES:
        ancestor = node.parent
        while ancestor is not None and _ruby_callee(ancestor, data) not in _RUBY_GROUP_CALLEES:
            ancestor = ancestor.parent
        if ancestor is None:
            return None
    elif callee not in _RUBY_TEST_CALLEES:
        return None
    arguments = node.child_by_field_name("arguments")
    title = arguments.named_children[0] if arguments is not None and arguments.named_children else None
    return _text(title, data).strip("\"'") if title is not None else callee


def _php_parent_class(method: Node, data: bytes) -> str:
    """The short name of what a method's class extends, or ``""``."""
    owner = method.parent.parent if method.parent is not None else None
    base = next((c for c in owner.children if c.type == "base_clause"), None) if owner is not None else None
    return _text(base, data).split()[-1].rsplit("\\", 1)[-1] if base is not None else ""


@functools.lru_cache(maxsize=32)
def _php_spec_classes(data: bytes) -> frozenset[int]:
    """Where each class of the file extending PhpSpec's ``ObjectBehavior``
    starts, the name read through the file's imports."""
    from flag_cleanup import cross_file_php as cp

    if b"objectbehavior" not in data.lower():
        return frozenset()
    root = _PROFILES["php"].parse(data.decode("utf-8", "replace"), "php")
    sections, imports = cp._sections(root), cp._imports(root)
    return frozenset(
        node.start_byte
        for node in _walk(root)
        if node.type == "class_declaration"
        for clause in node.children
        if clause.type == "base_clause"
        for base in clause.named_children
        if base.type != "comment" and cp._resolve_class(sections, imports, base) == "phpspec\\objectbehavior"
    )


def _in_php_spec(method: Node, data: bytes) -> bool:
    """Whether ``method`` belongs to a class extending ``PhpSpec\\ObjectBehavior``
    itself. Another class of that name, or a base class of the customer's own
    (its file is not read), is not one."""
    owner = method.parent.parent if method.parent is not None else None
    return owner is not None and owner.start_byte in _php_spec_classes(data)


def _chain_root(call: Node) -> Node:
    """The call a chain of method calls starts with."""
    while call.type == "member_call_expression" and call.child_by_field_name("object") is not None:
        call = call.child_by_field_name("object")
    return call


def _php_test(node: Node, data: bytes) -> str | None:
    """A PHPUnit method, by its name, a ``#[Test]`` or a ``@test`` docblock, a
    PhpSpec example (``it_…``/``its_…`` in a :func:`_in_php_spec` class), or a Pest
    ``it("…", …)`` or ``test("…", …)``, whatever is chained to it
    (``->with([…])``, ``->group('x')``)."""
    if node.type == "method_declaration":
        name = _text(node.child_by_field_name("name"), data)
        attributes = [c for c in node.children if c.type == "attribute_list"]
        docblock = node.prev_named_sibling
        marked = any(re.search(r"\bTest\b", _text(a, data)) for a in attributes) or (
            docblock is not None and docblock.type == "comment" and "@test" in _text(docblock, data)
        )
        example = name.startswith(("it_", "its_")) and _in_php_spec(node, data)
        return name if name.startswith("test") or marked or example else None
    if node.type != "expression_statement" or not node.named_children:
        return None
    call = _chain_root(node.named_children[0])
    if call.type != "function_call_expression":
        return None
    callee = call.child_by_field_name("function")
    arguments = call.child_by_field_name("arguments")
    if callee is None or _text(callee, data) not in ("it", "test") or arguments is None or not arguments.named_children:
        return None
    return _text(arguments.named_children[0], data).strip("\"'")


def _mockito_patterns(read_call: str, read: str, key: str) -> list[tuple[str, str]]:
    """Mockito and BDDMockito, and the Kotlin and Dart ports of them."""
    times = rf"(?:\s*,\s*(?:Mockito\s*\.\s*)?\w+\s*\({_BALANCED}\))?"
    return [
        (STUB, rf"(?<![\w$.]){_MOCKITO_WHEN}\s*\(\s*{read_call}\s*\)\s*\.\s*(?:thenReturn|willReturn)\(\s*{_BOOL}\s*\)"),
        (
            STUB,
            rf"(?<![\w$.]){_LENIENT}(?:Mockito\s*\.\s*)?doReturn\s*\(\s*{_BOOL}\s*\)\s*\.\s*{_MOCKITO_DO_WHEN}\s*\(\s*{_MOCK}\s*\)"
            rf"\s*\.\s*(?:{read})\(\s*{key}{_TAIL}",
        ),
        (VERIFICATION, rf"(?<![\w$.]){_MOCKITO_VERIFY}\s*\(\s*{_MOCK}{times}\s*\)\s*\.\s*(?:{read})\(\s*{key}{_TAIL}"),
    ]


@dataclass(frozen=True)
class WrapperStub:
    """Resolve the doubles of keyless wrappers instead of the SDK read.

    A wrapper takes no key, so a stub of it is recognised by the wrapper's
    name on a receiver the wrapper pass proved is the wrapper (see
    :mod:`flag_cleanup.wrapper_inline`), with any arguments: matchers such as
    ``any()`` are calls, and a stub is deleted, never inlined, so they drop
    nothing.
    """

    names: tuple[str, ...]
    #: C#: ``(test method, receiver)`` of one file, each receiver proven typed
    #: as a sibling implementation in that test. The test, reading a member
    #: through it, goes whole, whatever its rows -- but only for a wrapper
    #: that completes, whose sibling member is deleted with it (see ``kept``).
    siblings: frozenset[tuple[str, str]] = frozenset()
    #: Names of the wrappers that do NOT complete. A statement naming one is
    #: left with its whole test; for C#, their sibling members stay, and a
    #: test mentioning one through a sibling receiver stays, whatever else
    #: it reads.
    kept: frozenset[str] = frozenset()
    #: C#: the settable members of test fakes (inert siblings) that choose
    #: what the fake's member returns, written by tests as
    #: ``fake.Knob = <literal>``. A write is resolved like a stub of its value.
    knobs: frozenset[str] = frozenset()
    #: C#: ``(owner, knob, primary)`` for each test fake whose construction
    #: sets its knob, written ``new Owner { Knob = <literal> }`` or, for a
    #: ``primary`` constructor parameter, ``new Owner(<literal>)``. One built
    #: with the removed value decides its test; one built with the kept value
    #: is left as written.
    sibling_owners: frozenset[tuple[str, str, bool]] = frozenset()
    #: C#: ``(owner, default)`` for each fake of :attr:`sibling_owners` set by
    #: a member knob, with the value that knob holds until a test sets it. A
    #: test that builds one with no initializer and never writes the knob
    #: is decided by that value.
    owner_defaults: frozenset[tuple[str, bool]] = frozenset()
    #: C#: the fakes of :attr:`sibling_owners` built through a constructor that
    #: writes a SETTABLE knob (``Stub(bool on) => Enabled = on;``). Unlike a
    #: primary constructor's parameter, the value it is built with can be
    #: overwritten later, by a helper or a lambda no receiver proof sees, so a
    #: construction decides its test only when the fake is handed straight to
    #: another construction, bound to no name anything could reach it by.
    settable_owners: frozenset[str] = frozenset()
    #: C#: the fakes whose knob some test code writes from outside a test
    #: body, or inside a lambda or local function (a helper's
    #: ``g.Enabled = true``, ``s => s.Enabled = true``): such a write can set a
    #: fake back after a test chose its value, unseen by the test. While any
    #: is listed, a test is decided by a knob write or a settable fake's
    #: construction only when the fake cannot reach such code
    #: (:func:`_escapes`). Empty, every write is in a test body, judged there.
    flippable_owners: frozenset[str] = frozenset()
    #: C#: the simple names of the types test projects declare. A fake handed
    #: to one of them being constructed (``new Flipper(g)``) may be stored
    #: where something later sets its knob; one handed to anything else
    #: built (the code under test) cannot be.
    test_types: frozenset[str] = frozenset()
    #: C#: whether the file is test code this pass may edit for the pins,
    #: knobs and constructions above (its project is a test project). Off
    #: unless the caller says so.
    test_code: bool = False
    #: C#: ``(owner, method, parameter, index)`` of each public static test
    #: helper whose parameter builds one of these fakes, which a private
    #: helper's pin may pass its own parameter on to
    #: (:func:`flag_cleanup.cs_shared_pins.forwards`).
    forwards: frozenset[tuple[str, str, str, int]] = frozenset()


@dataclass(frozen=True)
class StubTargets:
    """Where a test may stub one keyless wrapper in one file, as the wrapper
    pass proved it (see :mod:`flag_cleanup.wrapper_ts` and
    :mod:`flag_cleanup.wrapper_ruby`).

    ``receivers`` are the objects a stub may name, as written with the
    whitespace taken out (``m``, ``flags``, ``Flags.prototype``,
    ``vi.mocked(flags)``). ``modules`` are the specifiers of the
    ``jest.mock``/``vi.mock`` calls there that replace the wrapper's own module.
    ``modules`` names every module mock proven to target the wrapper's own
    module; whether a factory there is resolvable is decided by the test-double
    pass. An automock never is.

    In Ruby, ``receivers`` are the constants a class method is stubbed on, and
    ``instances`` those an instance method is stubbed on through any instance
    (``allow_any_instance_of(Flags)``, ``Flags.any_instance``).
    """

    receivers: frozenset[str] = frozenset()
    modules: frozenset[str] = frozenset()
    instances: frozenset[str] = frozenset()
    #: TypeScript and JavaScript: the wrapper returns a Promise, so a spy
    #: answering ``mockResolvedValue(<bool>)`` decides the test as
    #: ``mockReturnValue(<bool>)`` does for a synchronous one.
    resolved: bool = False
    #: TypeScript and JavaScript, a factory member: ``(module specifier,
    #: getter name)`` of each entry of a module mock's factory in this file
    #: that replaces a getter proven to return the factory's object
    #: (``vi.mock("./flags", () => ({ getFlags: () => ({ isX: mocks.isX }) }))``).
    #: The member's value there is a reference the test stubs by name.
    getters: frozenset[tuple[str, str]] = frozenset()


#: The calls that replace a whole module, with a factory or without one.
TS_MODULE_MOCKS = frozenset(
    {"jest.mock", "jest.doMock", "jest.unstable_mockModule", "vi.mock", "vi.doMock"}
)


def ts_callee(call: Node) -> str:
    """A call's function as written, whitespace removed: ``jest.mock``."""
    function = call.child_by_field_name("function")
    return "" if function is None else "".join(function.text.decode("utf-8", "replace").split())


def ts_arguments(call: Node) -> list[Node]:
    arguments = call.child_by_field_name("arguments")
    return [] if arguments is None else [c for c in arguments.named_children if c.type != "comment"]


def _plain_string(node: Node | None) -> str | None:
    """A string literal's text when it has no escapes; ``None`` otherwise."""
    if node is None or node.type != "string":
        return None
    parts = node.named_children
    if len(parts) != 1 or parts[0].type != "string_fragment":
        return None
    return parts[0].text.decode("utf-8", "replace")


def ts_module_specifier(node: Node | None) -> str | None:
    """The module a ``jest.mock``/``vi.mock`` first argument names: a plain
    string, or Vitest's ``import("<string>")``. ``None`` for anything computed."""
    if node is not None and node.type == "call_expression":
        function = node.child_by_field_name("function")
        inner = ts_arguments(node)
        if function is None or function.type != "import" or len(inner) != 1:
            return None
        node = inner[0]
    return _plain_string(node)


def ts_factory_object(call: Node) -> Node | None:
    """The object literal a module mock's factory returns, when the factory is
    written out as one: ``() => ({...})`` or ``() => { return {...}; }``.
    ``None`` for an automock, an ``async`` factory, a factory held in a
    variable, or anything else."""
    args = ts_arguments(call)
    if len(args) != 2:
        return None
    return ts_function_object(args[1])


def ts_function_object(factory: Node) -> Node | None:
    """The object literal a function returns when written out as one:
    ``() => ({...})``, ``() => { return {...}; }`` or a method of that body.
    ``None`` for an ``async`` function or any other body."""
    if factory.type not in ("arrow_function", "function_expression", "function", "method_definition"):
        return None
    if any(c.type == "async" for c in factory.children):
        return None
    body = factory.child_by_field_name("body")
    if body is not None and body.type == "statement_block":
        statements = [c for c in body.named_children if c.type != "comment"]
        if len(statements) != 1 or statements[0].type != "return_statement":
            return None
        returned = [c for c in statements[0].named_children if c.type != "comment"]
        body = returned[0] if len(returned) == 1 else None
    while body is not None and body.type == "parenthesized_expression":
        inner = [c for c in body.named_children if c.type != "comment"]
        body = inner[0] if len(inner) == 1 else None
    return body if body is not None and body.type == "object" else None


def ts_entry_name(entry: Node) -> str | None:
    """The key an object literal entry sets (``k: v``, ``"k": v``, ``k``,
    ``k() {}``); ``None`` for a spread or a computed key."""
    if entry.type == "shorthand_property_identifier":
        return entry.text.decode("utf-8", "replace")
    if entry.type == "pair":
        key = entry.child_by_field_name("key")
    elif entry.type == "method_definition":
        key = entry.child_by_field_name("name")
    else:
        return None
    if key is None:
        return None
    if key.type == "property_identifier":
        return key.text.decode("utf-8", "replace")
    return _plain_string(key)


def ts_actual_spread(entry: Node, specifier: str | None) -> bool:
    """``...jest.requireActual("<specifier>")``: the real module, spread in."""
    if entry.type != "spread_element" or specifier is None:
        return False
    inner = [c for c in entry.named_children if c.type != "comment"]
    if len(inner) != 1 or inner[0].type != "call_expression":
        return False
    args = ts_arguments(inner[0])
    return ts_callee(inner[0]) == "jest.requireActual" and len(args) == 1 and _plain_string(args[0]) == specifier


def _wrapper_patterns(language: str, names: str, receivers: str) -> list[tuple[str, str]]:
    if language == "csharp":
        return _csharp_wrapper_patterns(names, receivers)
    receiver = rf"(?:this\s*\.\s*)?(?:{receivers})"
    read_call = rf"{receiver}\s*\.\s*(?:{names})\(\s*{_BALANCED}\)"
    times = rf"(?:\s*,\s*(?:Mockito\s*\.\s*)?\w+\s*\({_BALANCED}\))?"
    patterns = [
        (STUB, rf"(?<![\w$.]){_MOCKITO_WHEN}\s*\(\s*{read_call}\s*\)\s*\.\s*(?:thenReturn|willReturn)\(\s*{_BOOL}\s*\)"),
        (
            STUB,
            rf"(?<![\w$.]){_LENIENT}(?:Mockito\s*\.\s*)?doReturn\s*\(\s*{_BOOL}\s*\)\s*\.\s*{_MOCKITO_DO_WHEN}\s*\(\s*{receiver}\s*\)"
            rf"\s*\.\s*(?:{names})\(\s*{_BALANCED}\)",
        ),
        (
            VERIFICATION,
            rf"(?<![\w$.]){_MOCKITO_VERIFY}\s*\(\s*{receiver}{times}\s*\)\s*\.\s*(?:{names})\(\s*{_BALANCED}\)",
        ),
    ]
    if language == "kt":
        patterns += [
            (STUB, rf"(?:co)?every\s*\{{\s*{read_call}\s*\}}\s*returns\s+{_BOOL}"),
            (STUB, rf"{_KOTLIN_WHEN}\(\s*{read_call}\s*\)\s+doReturn\s+{_BOOL}"),
            (VERIFICATION, rf"(?:co)?verify\s*(?:\({_BALANCED}\))?\s*\{{\s*{read_call}\s*\}}"),
        ]
    return patterns


def _csharp_wrapper_patterns(names: str, receivers: str) -> list[tuple[str, str]]:
    """Moq and NSubstitute, on a property (no call) or a method (any
    arguments). A Moq lambda must read the member off its own parameter,
    which :func:`_same_parameter` checks. A stub's value may name a helper's
    parameter (``param``), which only a pin proves."""
    member = rf"(?:{names})(?:\(\s*{_BALANCED}\))?"
    lam = (
        r"(?:\(\s*(?:[\w<>.?\[\], ]+\s+)?(?P<parameter>\w+)\s*\)|(?P<bare>\w+))\s*=>\s*"
        rf"(?P<receiver>\w+)\s*\.\s*{member}"
    )
    mock = rf"(?:this\s*\.\s*)?(?:{receivers})"
    return [
        (STUB, rf"{mock}\s*\.\s*Setup(?:Get)?\(\s*{lam}\s*\)\s*\.\s*" + _cs_returns("Returns(?:Async)?", _VALUE)),
        (VERIFICATION, rf"{mock}\s*\.\s*Verify(?:Get)?\(\s*{lam}\s*(?:,{_BALANCED})?\)"),
        (STUB, rf"{mock}\s*\.\s*{member}\s*\.\s*" + _cs_returns("Returns(?:ForAnyArgs)?", _VALUE)),
        (
            VERIFICATION,
            rf"(?:_\s*=\s*)?{mock}\s*\.\s*(?:Received\(\s*\d*\s*\)|DidNotReceive\(\s*\))\s*\.\s*{member}",
        ),
    ]


def csharp_receiver_read(receivers: Iterable[str], members: Iterable[str], *, reads_only: bool) -> re.Pattern[str]:
    """``<receiver>.<member>`` and ``this.<receiver>.<member>``, for
    :func:`reads_through`. With ``reads_only``, an assignment target
    (``fake.IsXEnabled = true``) is not a read."""
    alternation = "|".join(re.escape(r) for r in sorted(receivers, key=len, reverse=True))
    names = "|".join(re.escape(m) for m in sorted(members, key=len, reverse=True))
    write = r"(?!\s*=(?!=))" if reads_only else ""
    return re.compile(rf"(?<![\w$])(?:this\s*\.\s*)?(?:{alternation})\s*\.\s*(?:{names})\b{write}")


def csharp_mock_mention(receiver: str, member: str) -> re.Pattern[str]:
    """Any statement through ``receiver`` that names ``member`` before it
    ends -- ``m.Setup(x => x.M)``, ``m.M.Returns(…)``, ``m.Received().M`` --
    for :func:`reads_through`. Deliberately loose: it only ever keeps a stub."""
    return re.compile(
        rf"(?<![\w$])(?:this\s*\.\s*)?{re.escape(receiver)}\s*\.[^;{{}}]*?\b{re.escape(member)}\b"
    )


def reads_through(text: str, pattern: re.Pattern[str]) -> bool:
    """Whether ``text`` reads a member through an UNQUALIFIED receiver (or
    ``this.``): ``h.gate.M``, ``h?.gate.M``, ``p->gate.M`` and ``base.gate.M`` name a member
    of another object, whatever ``gate`` is bound to here, so they never
    count -- as the wrapper pass never counts them as reads through ``gate``."""
    for match in pattern.finditer(text):
        before = match.start() - 1
        while before >= 0 and text[before].isspace():
            before -= 1
        if before >= 1 and text[before - 1 : before + 1] == "->":
            continue
        if before < 0 or text[before] not in ".?":
            return True
    return False


#: Languages whose tests a sibling read deletes.
_SIBLING_LANGUAGES = frozenset({"csharp", "java", "kt"})


def _csharp_any_test(node: Node, data: bytes) -> bool:
    """Whether ``node`` is a C# test method of any kind, parameterised
    included: a read through a sibling deletes the test whatever its rows."""
    if node.type != "method_declaration":
        return False
    names = {
        _simple_name(_text(attribute, data))
        for attribute_list in node.children
        if attribute_list.type == "attribute_list"
        for attribute in attribute_list.named_children
        if attribute.type == "attribute"
    }
    return bool(names & (_TEST_MARKERS | _PARAMETERISED_MARKERS))


def _any_test_name(node: Node, data: bytes, language: str, profile: _Profile) -> str | None:
    """The name of ``node`` when it is a test of any kind."""
    if language != "csharp":
        return profile.test_name(node, data)
    name = node.child_by_field_name("name")
    return _text(name, data) if name is not None and _csharp_any_test(node, data) else None


def _java_patterns(read: str, key: str) -> list[tuple[str, str]]:
    return _mockito_patterns(rf"{_CHAIN}(?:{read})\(\s*{key}{_TAIL}", read, key)


def _kotlin_patterns(read: str, key: str, scope_key: str | None = None) -> list[tuple[str, str]]:
    """``scope_key`` is the key as spelled inside MockK's ``every { }`` /
    ``verify { }``, where a bare ``eq`` is the scope's member."""
    read_call = rf"{_CHAIN}(?:{read})\(\s*{key}{_TAIL}"
    scoped = rf"{_CHAIN}(?:{read})\(\s*{scope_key or key}{_TAIL}"
    on_call = rf"(?:it\s*\.\s*)?(?:{read})\(\s*{key}{_TAIL}"
    return [
        *_mockito_patterns(read_call, read, key),
        (STUB, rf"(?:co)?every\s*\{{\s*{scoped}\s*\}}\s*returns\s+{_BOOL}"),
        (STUB, rf"{_KOTLIN_WHEN}\(\s*{read_call}\s*\)\s+doReturn\s+{_BOOL}"),
        (VERIFICATION, rf"(?:co)?verify\s*(?:\({_BALANCED}\))?\s*\{{\s*{scoped}\s*\}}"),
        # mockito-kotlin inside `mock { }` / `stub { }`: the read is called on the
        # mock the lambda receives (bare, or through `it`).
        (STUB, rf"on\s*\{{\s*{on_call}\s*\}}\s*doReturn\s+{_BOOL}"),
        (STUB, rf"on\s*\{{\s*{on_call}\s*\}}\s*\.\s*(?:thenReturn|doReturn)\(\s*{_BOOL}\s*\)"),
    ]


def _dart_patterns(read: str, key: str) -> list[tuple[str, str]]:
    """``package:mockito``, which takes the call, and ``package:mocktail``,
    which takes it as the body of a no-argument lambda: ``when(() => <read>)``.
    Either library may answer with a function instead of a value; one that
    returns a literal decides the test the same way."""
    read_call = rf"(?:\(\s*\)\s*(?:async\s*)?=>\s*)?{_CHAIN}(?:{read})\(\s*{key}{_TAIL}"
    when = rf"when\(\s*{read_call}\s*\)\s*\.\s*"
    return [
        (STUB, rf"{when}thenReturn\(\s*{_BOOL}\s*\)"),
        (STUB, rf"{when}thenAnswer\(\s*\(\s*\w+\s*\)\s*(?:async\s*)?=>\s*{_BOOL}\s*\)"),
        (VERIFICATION, rf"verify(?:Never)?\(\s*{read_call}\s*\)(?:\s*\.\s*called\(\s*\d+\s*\))?"),
    ]


def _ts_patterns(read: str, key: str) -> list[tuple[str, str]]:
    read_call = rf"{_CHAIN}(?:{read})\(\s*{key}{_TAIL}"
    return [
        (
            STUB,
            rf"when\(\s*{read_call}\s*\)\s*\.\s*(?:thenReturn|thenResolve)\(\s*{_BOOL}\s*\)",
        ),
        (VERIFICATION, rf"verify\(\s*{read_call}\s*\)\s*\.\s*\w+\(\s*\d*\s*\)"),
    ]


def _sinon_patterns(read: str, key: str, names: Iterable[str]) -> list[tuple[str, str]]:
    """Sinon's keyed stub of a read: on ``sinon.stub(obj, 'read')`` or a name
    bound to one in the file."""
    made = rf"[\w$]+\s*\.\s*stub\(\s*[\w$.]+\s*,\s*['\"`](?:{read})['\"`]\s*\)"
    bound = "|".join(re.escape(name) for name in sorted(names, key=len, reverse=True))
    stub = rf"(?:{made}|{bound})" if bound else made
    keyed = rf"{stub}\s*\.\s*withArgs\(\s*{key}\s*\)\s*\.\s*"
    return [
        (STUB, rf"{keyed}(?:returns|resolves)\(\s*{_BOOL}\s*\)"),
        (STUB, rf"{keyed}callsFake\(\s*\(\s*\)\s*=>\s*{_BOOL}\s*\)"),
    ]


def _sinon_names(source: str, read: str) -> set[str]:
    """Names ``source`` binds to a Sinon stub of the read."""
    return set(
        re.findall(
            rf"([\w$.]+)\s*=\s*[\w$]+\s*\.\s*stub\(\s*[\w$.]+\s*,\s*['\"`](?:{read})['\"`]\s*\)", source
        )
    )


_TS_LANGUAGES = frozenset({"ts", "tsx", "js"})
#: A TS wrapper's stub may sit at the top of a test file as well as in a block.
_TS_WRAPPER_BLOCKS = frozenset({"statement_block", "program"})
#: Words that make a statement mentioning a wrapper a line of a double, even
#: when it spells the wrapper as a call (ts-mockito's ``when(f.m())``).
_TS_DOUBLE = re.compile(
    r"\b(?:spyOn|stub|when|verify|mocked|mock|doMock|mockReturnValue|mockReturnValueOnce|"
    r"mockImplementation|mockImplementationOnce|returns|thenReturn)\b"
)


def _alternation(names: Iterable[str]) -> str:
    return "|".join(re.escape(n) for n in sorted(names, key=len, reverse=True))


def _spelled(receiver: str) -> str:
    """A receiver as written, with any whitespace allowed between its tokens."""
    return r"\s*".join(re.escape(token) for token in re.findall(r"[\w$]+|\S", receiver))


def _ts_ref_patterns(refs: str, resolved: bool = False) -> list[tuple[str, str]]:
    """A stub written on the reference a module mock's factory hands the
    wrapper (``mocks.isX.mockResolvedValue(true)``). ``refs`` are spelled."""
    answer = "(?:mockResolvedValue|mockReturnValue)" if resolved else "mockReturnValue"
    returns = rf"\s*\.\s*{answer}(?:Once)?\(\s*{_BOOL}\s*\)"
    return [(STUB, rf"(?<![\w$.])(?:{refs}){returns}")]


def _ts_wrapper_patterns(name: str, receivers: str, resolved: bool = False) -> list[tuple[str, str]]:
    """Jest and Vitest spies, Sinon stubs, a mock's member (jest-mock-extended,
    ``vi.mocked``), and ts-mockito, each on a receiver the wrapper pass
    proved. ``name`` is already escaped. ``resolved``: the wrapper returns a
    Promise, and a stub may answer with ``mockResolvedValue`` too."""
    target = rf"(?:{receivers})"
    member = rf"(?P<quote>['\"`]){name}(?P=quote)"
    # Awaiting a stub's plain boolean gives the boolean, so a Promise wrapper's
    # caller is decided by either answer; a synchronous one's by the plain one.
    answer = "(?:mockResolvedValue|mockReturnValue)" if resolved else "mockReturnValue"
    returns = rf"\s*\.\s*{answer}(?:Once)?\(\s*{_BOOL}\s*\)"
    spy = rf"(?:jest|vi)\s*\.\s*spyOn\(\s*{target}\s*,\s*{member}\s*\)"
    return [
        (STUB, spy + returns),
        (STUB, spy + rf"\s*\.\s*mockImplementation\(\s*\(\s*\)\s*=>\s*{_BOOL}\s*\)"),
        (STUB, rf"sinon\s*\.\s*stub\(\s*{target}\s*,\s*{member}\s*\)\s*\.\s*returns\(\s*{_BOOL}\s*\)"),
        (STUB, rf"{target}\s*\.\s*{name}{returns}"),
        # `vi.mocked(f.m).mockResolvedValue(v)`: the member typed as its mock.
        (STUB, rf"(?:jest|vi)\s*\.\s*mocked\(\s*{target}\s*\.\s*{name}\s*\)" + returns),
        (
            STUB,
            rf"when\(\s*{target}\s*\.\s*{name}\(\s*{_BALANCED}\)\s*\)\s*\.\s*thenReturn\(\s*{_BOOL}\s*\)",
        ),
        (
            VERIFICATION,
            rf"verify\(\s*{target}\s*\.\s*{name}\(\s*{_BALANCED}\)\s*\)\s*\.\s*\w+\(\s*\d*\s*\)",
        ),
    ]


#: A Ruby stub's answer. ``nil`` is the false branch of the condition a wrapper
#: sits in, as is a stub with no answer: such a pattern has no ``value``.
_RUBY_BOOL = r"(?P<value>true|false|nil)"
#: Words of a line of a double, beside a symbol or string spelling a wrapper.
_RUBY_DOUBLE = re.compile(
    r"\b(?:allow|expect|receive|receive_messages|have_received|stubs|expects|any_instance)\b"
)
#: What a stub's chain may say about which calls it answers, and how often.
_RUBY_CONSTRAINTS = (
    rf"(?:\s*\.\s*(?:(?:with|exactly|at_least|at_most)\({_BALANCED}\)"
    r"|once|twice|thrice|times|ordered|at_least_once|at_most_once))*"
)


def _ruby_wrapper_patterns(name: str, receivers: str, instances: str) -> list[tuple[str, str]]:
    """RSpec's partial doubles and Mocha's, each on a receiver the wrapper pass
    proved. ``name`` is already escaped; either receiver list may be empty."""
    symbol = rf"(?::{name}|:?(?P<quote>['\"]){name}(?P=quote))"
    chain = _RUBY_CONSTRAINTS
    heads = [rf"(?:allow|expect)\(\s*(?:{receivers})\s*\)"] if receivers else []
    heads += [rf"(?:allow|expect)_any_instance_of\(\s*(?:{instances})\s*\)"] if instances else []
    mochas = [rf"(?:{receivers})"] if receivers else []
    mochas += [rf"(?:{instances})\s*\.\s*any_instance"] if instances else []
    double = "(?:" + "|".join(heads) + ")"
    mocha = "(?:" + "|".join(mochas) + r")\s*\.\s*"
    receive = rf"{double}\s*\.\s*to\s+receive\(\s*{symbol}\s*\){chain}"
    expected = rf"{mocha}(?:stubs|expects)\(\s*{symbol}\s*\){chain}"
    return [
        (STUB, rf"{receive}\s*\.\s*and_return\(\s*{_RUBY_BOOL}\s*\){chain}"),
        (STUB, rf"{receive}\s*\{{\s*{_RUBY_BOOL}\s*\}}"),
        (STUB, receive),
        (STUB, rf"{double}\s*\.\s*to\s+receive_messages\(\s*{name}:\s*{_RUBY_BOOL}\s*\)"),
        (VERIFICATION, rf"{double}\s*\.\s*(?:not_to|to_not)\s+receive\(\s*{symbol}\s*\){chain}"),
        (VERIFICATION, rf"{double}\s*\.\s*(?:to|not_to|to_not)\s+have_received\(\s*{symbol}\s*\){chain}"),
        (STUB, rf"{expected}\s*\.\s*returns\(\s*{_RUBY_BOOL}\s*\){chain}"),
        (STUB, expected),
        (STUB, rf"{mocha}stubs\(\s*{name}:\s*{_RUBY_BOOL}\s*\)"),
        (VERIFICATION, rf"{expected}\s*\.\s*never"),
    ]


def _resolve_ruby_wrappers(
    source: str, language: str, treatment: bool, wrapper: WrapperStub, targets: Mapping[str, StubTargets]
) -> tuple[str, list[Removal]]:
    """:func:`resolve` for Ruby keyless wrappers.

    A stub spells the wrapper as a symbol, a string or a hash key, so that with
    a word of a double makes a statement a line of one. A real call in a test,
    ``expect(Flags.on?).to be(true)``, is left to the fold.
    """
    names = [n for n in wrapper.names if n in targets]
    if not names:
        return source, []
    words = _alternation(names)
    mention = re.compile(
        rf"(?::(?:{words})(?![\w?!=])|['\"](?:{words})['\"]|(?<![\w@$.:])(?:{words}):(?!:))"
    )
    if not mention.search(source):
        return source, []

    def describes(text: str) -> bool:
        return mention.search(text) is not None and _RUBY_DOUBLE.search(text) is not None

    profile = _PROFILES[language]
    data = source.encode("utf-8")
    root = profile.parse(source, language)
    patterns = [
        (kind, re.compile(pattern))
        for name in names
        if targets[name].receivers or targets[name].instances
        for kind, pattern in _ruby_wrapper_patterns(
            re.escape(name),
            "|".join(_spelled(r) for r in sorted(targets[name].receivers, key=len, reverse=True)),
            "|".join(_spelled(r) for r in sorted(targets[name].instances, key=len, reverse=True)),
        )
    ]
    return _apply(source, language, profile, root, data, _statements(root, data, profile, describes), patterns, treatment)


#: The hooks that run once a test is over: RSpec's `after` and Minitest's
#: (or ActiveSupport's) `teardown`.
_RUBY_AFTER_HOOKS = frozenset({"after", "teardown"})


def _in_ruby_after_hook(statement: Node, data: bytes) -> bool:
    body = statement.parent
    hook = body.parent.parent if body is not None and body.parent is not None else None
    if hook is not None and _ruby_callee(hook, data) in _RUBY_AFTER_HOOKS:
        return True
    method = body.parent if body is not None else None
    return (
        method is not None
        and method.type == "method"
        and _text(method.child_by_field_name("name"), data) == "teardown"
    )


#: What a Laravel Pennant or Flipper statement sets the flag to.
_PENNANT_VALUES = {"activate": "true", "deactivate": "false", "enable": "true", "disable": "false"}

#: A Flipper write of the key: ``Flipper.enable(:k)``, ``Flipper[:k].disable``.
_FLIPPER = r"(?:::)?Flipper"
_FLIPPER_WRITE = re.compile(rf"{_FLIPPER}\s*(?:\[[^\]]*\]\s*)?\.\s*(?:enable|disable)(?:_\w+)?(?![\w?])")


def _ruby_key(flag_key: str, consts: Iterable[str]) -> str:
    """The key as a Ruby test spells it: a string, a symbol, or a constant."""
    spellings = [re.escape(f'{q}{flag_key}{q}') for q in ('"', "'")]
    spellings += [re.escape(f":{q}{flag_key}{q}") for q in ('"', "'")]
    if re.fullmatch(r"[A-Za-z_]\w*[?!]?", flag_key):
        spellings.append(re.escape(f":{flag_key}") + r"(?![\w?!=])")
    spellings += [rf"(?<![\w:@$]){re.escape(name)}(?![\w?!])" for name in consts]
    return "(?:" + "|".join(spellings) + ")"


def _flipper_patterns(key: str, reads: str) -> list[tuple[str, str]]:
    """Flipper's writes of the key, and RSpec and Mocha stubs of a read
    callee constrained to the key with ``with(<key>, …)``."""
    write = rf"{_FLIPPER}\s*\.\s*(?P<value>enable|disable)"
    symbol = rf"(?::(?:{reads})|(?P<quote>['\"])(?:{reads})(?P=quote))"
    receiver = r"(?:::)?[A-Za-z_]\w*(?:(?:::|\.)[A-Za-z_]\w*)*"
    with_key = rf"\s*\.\s*with\(\s*{key}(?:\s*,\s*{_BALANCED})?\s*\)"
    chain = _RUBY_CONSTRAINTS
    receive = rf"(?:allow|expect)\(\s*{receiver}\s*\)\s*\.\s*to\s+receive\(\s*{symbol}\s*\){with_key}{chain}"
    mocha = rf"{receiver}\s*\.\s*(?:stubs|expects)\(\s*{symbol}\s*\){with_key}{chain}"
    return [
        (STUB, rf"{write}\(\s*{key}(?:\s*,\s*{_BALANCED})?\s*\)"),
        (STUB, rf"{write}\s+{key}(?:\s*,\s*[\w.:@]+)?"),
        (STUB, rf"{_FLIPPER}\s*\[\s*{key}\s*\]\s*\.\s*(?P<value>enable|disable)(?:\(\s*\))?"),
        (STUB, rf"{receive}\s*\.\s*and_return\(\s*{_RUBY_BOOL}\s*\){chain}"),
        (STUB, rf"{receive}\s*\{{\s*{_RUBY_BOOL}\s*\}}"),
        (
            VERIFICATION,
            rf"expect\(\s*{receiver}\s*\)\s*\.\s*(?:to|not_to|to_not)\s+have_received\(\s*{symbol}\s*\)"
            rf"{with_key}{chain}",
        ),
        (STUB, rf"{mocha}\s*\.\s*returns\(\s*{_RUBY_BOOL}\s*\){chain}"),
    ]


def _ruby_trailing_reset(statement: Node, data: bytes) -> bool:
    """Whether ``statement`` is a Flipper write that puts the flag back once
    its test is done: something other than a Flipper write comes before it in
    its body, and only Flipper writes follow it. It says nothing of the branch
    the test ran."""
    if not _FLIPPER_WRITE.match(" ".join(_text(statement, data).split())):
        return False
    siblings = [c for c in statement.parent.named_children if c.type != "comment"] if statement.parent else []
    index = next((i for i, c in enumerate(siblings) if c.id == statement.id), None)
    if index is None:
        return False
    writes = [_FLIPPER_WRITE.match(" ".join(_text(c, data).split())) is not None for c in siblings]
    return not all(writes[:index]) and all(writes[index + 1 :])


#: The hooks that run before each test: a pin there states the branch of
#: every test it governs.
_RUBY_BEFORE_HOOKS = frozenset({"before", "setup"})


def _ruby_hook_of(statement: Node, data: bytes) -> Node | None:
    """The before-hook ``statement`` is written directly in (``before do``,
    ``setup do``, ``def setup``), when no test encloses it: a hook inside a
    nested group is that group's, and the group is a test of its own."""
    body = statement.parent
    if body is None or body.parent is None:
        return None
    holder = body.parent
    hook = body if body.type == "method" else holder.parent if holder.type in ("do_block", "block") else holder
    if hook.type == "call" and _ruby_callee(hook, data) in _RUBY_BEFORE_HOOKS:
        pass
    elif not (hook.type == "method" and _text(hook.child_by_field_name("name"), data) == "setup"):
        return None
    if _enclosing_test(hook, _PROFILES["ruby"], data)[0] is not None:
        return None
    return hook


def _ruby_governed_tests(hook: Node, data: bytes) -> list[Node]:
    """The outermost tests in the body ``hook`` is written in."""
    scope = hook.parent
    found: list[Node] = []
    stack = list(scope.children) if scope is not None else []
    while stack:
        node = stack.pop(0)
        if node.id != hook.id and _ruby_test(node, data) is not None:
            found.append(node)
            continue
        stack = list(node.children) + stack
    return found


def _ruby_pin_span(statement: Node, data: bytes) -> tuple[int, int]:
    """A pin's line, with the ``;`` that parts it from a neighbour on it."""
    start, end = _line_span(statement, data)
    after = re.match(rb"[ \t]*;[ \t]*", data[end:])
    if after:
        return start, end + after.end()
    before = re.search(rb"[ \t]*;[ \t]*\Z", data[:start])
    return (before.start() if before else start), end


def _ruby_pin_spans(pins: list[Node], data: bytes) -> list[tuple[int, int]]:
    """:func:`_ruby_pin_span` of each of one hook's ``pins``, in order. Two
    neighbours on a line both claim the ``;`` between them: the first keeps
    it, and gives up the one before it instead, which would be left over."""
    spans = [_ruby_pin_span(p, data) for p in pins]
    order = sorted(range(len(spans)), key=lambda i: spans[i])
    for left, right in reversed(list(zip(order, order[1:]))):
        if spans[right][0] < spans[left][1]:
            spans[right] = (spans[left][1], spans[right][1])
            before = re.search(rb"[ \t]*;[ \t]*\Z", data[: spans[left][0]])
            if before:
                spans[left] = (before.start(), spans[left][1])
    return spans


def _ruby_pinned_hooks(
    statements: list[Node], data: bytes, patterns: list[tuple[str, re.Pattern[str]]], treatment: bool,
    reach: ruby_flag_reach.Reach,
) -> tuple[list[Node], list[tuple[int, int, Removal]]]:
    """``(statements decided here, spans)`` for the pins of the REMOVED value
    in a before-hook no test encloses: every test it governs runs the removed
    branch and goes, except one that may run the kept value, and the pin
    goes with them (the hook too, once nothing else is in it). A hook pinning
    the kept value is the ordinary path's; one pinning both, or anything it
    cannot read, is left."""
    hooks: dict[int, tuple[Node, list[tuple[Node, str | None, str | None]]]] = {}
    for statement in statements:
        hook = _ruby_hook_of(statement, data)
        if hook is None:
            continue
        kind, value, _ = _recognise(_text(statement, data), patterns)
        hooks.setdefault(hook.id, (hook, []))[1].append((statement, kind, value))
    decided: list[Node] = []
    spans: list[tuple[int, int, Removal]] = []
    for hook, pins in hooks.values():
        if any(kind != STUB for _, kind, _ in pins) or {v == "true" for _, _, v in pins} != {not treatment}:
            continue
        decided += [s for s, _, _ in pins]
        for test in _ruby_governed_tests(hook, data):
            own = [
                s for s in statements
                if test.start_byte <= s.start_byte and s.end_byte <= test.end_byte
            ]
            if reach.may_keep(test):
                continue
            decided += own
            spans.append((_with_leading_comments(test, data), test.end_byte, Removal(TEST, _ruby_test(test, data) or "")))
        held = hook.child_by_field_name("body") or _ruby_block_body(hook)
        body = [c for c in held.named_children if c.type != "comment"] if held is not None else []
        # `def setup = Flipper.enable(:k)` has the call itself for a body.
        if len(body) == len(pins) or held is not None and held.id == pins[0][0].id:
            spans.append((_with_leading_comments(hook, data), hook.end_byte, Removal(STUB, " ".join(_text(pins[0][0], data).split()))))
        else:
            lines = [s for s, _, _ in pins]
            spans += [
                (*span, Removal(STUB, " ".join(_text(s, data).split())))
                for s, span in zip(lines, _ruby_pin_spans(lines, data))
            ]
    return decided, spans


def _ruby_block_body(call: Node) -> Node | None:
    block = call.child_by_field_name("block")
    if block is None:
        return None
    return next((c for c in block.named_children if c.type in ("body_statement", "block_body")), None)


#: No statement that sets the flag is longer: a call that is holds other code in its block.
_RUBY_WRITE_LENGTH = 1000
#: What one spells, whichever way it is written.
_RUBY_WRITE_WORD = re.compile(rb"enable|disable|receive|stubs|expects")


def _ruby_reach(root: Node, data: bytes, patterns: list[tuple[str, re.Pattern[str]]], treatment: bool) -> ruby_flag_reach.Reach:
    """Which examples each write of the flag may reach, wherever in the file it is written."""
    return ruby_flag_reach.Reach(root, _ruby_writes(root, data, patterns, treatment))


def _ruby_writes(
    root: Node, data: bytes, patterns: list[tuple[str, re.Pattern[str]]], treatment: bool
) -> list[tuple[Node, bool]]:
    """Each write of the flag, in order, and whether it is of the kept value."""
    kept = "true" if treatment else "false"
    writes: list[tuple[Node, bool]] = []
    end = 0  # of the last write: an outer call comes before those in it
    for node in _walk(root):
        if node.type != "call" or node.end_byte <= end or node.end_byte - node.start_byte > _RUBY_WRITE_LENGTH:
            continue
        if _RUBY_WRITE_WORD.search(data, node.start_byte, node.end_byte):
            kind, value, _ = _recognise(_text(node, data), patterns)
            if kind == STUB and value is not None:
                writes.append((node, value == kept))
                end = node.end_byte
    return writes


def _ruby_titles(node: Node, data: bytes) -> tuple[str, ...]:
    """The titles of the groups around a test and its own, which tell it from
    one of the same title in another group."""
    found = [_ruby_title(node, data)]
    while (node := node.parent) is not None:
        if _ruby_callee(node, data) in _RUBY_GROUP_CALLEES:
            found.insert(0, _ruby_test(node, data) or "")
    return tuple(found)


#: More examples than this under one hook are listed as one.
_RUBY_LISTED_TESTS = 5


def _ruby_title(node: Node, data: bytes) -> str:
    """What the pull request calls a test: its title, else its first line."""
    title = _ruby_test(node, data)
    # One without a title is known by its code.
    return title if title and title != _ruby_callee(node, data) else _text(node, data).split("\n")[0].strip()


def ruby_left_pins(
    source: str, flag_key: str, treatment: bool, accessors: tuple[str, ...], spellings: tuple[str, ...],
    now: str | None = None,
) -> tuple[list[str], list[str], list[str]]:
    """``(pins, tests, groups)`` of one Ruby spec that the removal does not
    clean up, for the pull request to name: ``tests`` are the examples left in
    the file that may have run with the removed value, ``pins`` the writes of
    it that stay in a hook, a ``let`` or a helper. More than a handful of tests
    under one hook that do not name the flag are one entry of ``groups``, with
    their lines in ``now``, the file as the run leaves it. Reads only."""
    found = _flipper_statements(source, flag_key, accessors, spellings)
    if found is None:
        return [], [], []
    root, data, _, patterns = found
    reach = _ruby_reach(root, data, patterns, treatment)
    left, _ = _resolve_found(source, found, reach, treatment)
    # A definition of several tests that is there at the end refuses the flag when it loses.
    judged = _RubyJudged(found, treatment) if "define_method" in source else None
    listed = [
        (e, _ruby_titles(e, data)) for e in reach.examples
        if reach.names_itself(e) and reach.may_lose(e) and (judged is None or not ruby_made_tests.many(e) or judged.level(e) == REFUSES)
    ]
    here = _ruby_titled(left, {titles[-1] for _, titles in listed})
    names = re.compile("|".join(rf"(?<![\w?!]){re.escape(s)}(?![\w?!])" for s in {flag_key, *spellings}))
    tests: list[str] = []
    grouped: dict[int, tuple[Node, list[tuple[str, ...]]]] = {}
    for example, titles in listed:
        if titles not in here or now is not None and titles[-1] not in now:
            continue
        group = reach.group_of(example)
        if group is None or names.search(_text(example, data)):
            tests.append(titles[-1])
        else:
            grouped.setdefault(group.id, (group, []))[1].append(titles)
    many = [(group, held) for group, held in grouped.values() if len(held) > _RUBY_LISTED_TESTS]
    tests += [titles[-1] for _, held in grouped.values() if len(held) <= _RUBY_LISTED_TESTS for titles in held]
    lines = _ruby_titled(left if now is None else now, {t[-1] for _, held in many for t in held}) if many else {}
    groups = [_ruby_group_entry(group, held, data, lines) for group, held in many]
    pins = [
        " ".join(_text(s, data).split()) for s in reach.shared
        if not (
            (hook := _ruby_hook_of(s, data)) is not None and not ruby_cuts.stays(hook)
            or _ruby_enclosing_hook(s, data, direct=True) and _ruby_trailing_reset(s, data)
        )
    ]
    remaining = " ".join(left.split())
    return [p for p in dict.fromkeys(pins) if p in remaining], list(dict.fromkeys(tests)), groups


#: The nodes a test can be; an example an unknown macro defines can be a bare name.
_RUBY_TEST_NODES = frozenset({"call", "method", "identifier"})


def _ruby_titled(source: str, wanted: set[str]) -> dict[tuple[str, ...], tuple[int, int]]:
    """The first and the last line of each test of ``source`` titled one of ``wanted``, by
    :func:`_ruby_titles`."""
    if not wanted:
        return {}
    data = source.encode("utf-8")
    found: dict[tuple[str, ...], tuple[int, int]] = {}
    for node in _walk(_PROFILES["ruby"].parse(source, "ruby")):
        if node.type in _RUBY_TEST_NODES and _ruby_title(node, data) in wanted:
            first, last = found.get(titles := _ruby_titles(node, data), (node.start_point[0] + 1, 0))
            found[titles] = min(first, node.start_point[0] + 1), max(last, node.end_point[0] + 1)
    return found


def _ruby_group_entry(
    group: Node, tests: list[tuple[str, ...]], data: bytes, lines: dict[tuple[str, ...], tuple[int, int]]
) -> str:
    """``30 tests in "with the banner", lines 12-340``."""
    arguments = group.child_by_field_name("arguments")
    name = group.child_by_field_name("name") or (arguments.named_children[0] if arguments is not None and arguments.named_children else None)
    where = f" in {_text(name, data)}" if name is not None else ""
    found = [lines[titles] for titles in tests if titles in lines]
    if not found:
        return f"{len(tests)} tests{where}"
    return f"{len(tests)} tests{where}, lines {min(f for f, _ in found)}-{max(e for _, e in found)}"


def _ruby_enclosing_hook(statement: Node, data: bytes, direct: bool = False):
    """For a line written directly in a ``before``/``setup``: the group the
    hook belongs to, or with ``direct`` a ``(hook,)`` pair; else ``None``."""
    body = statement.parent
    if body is None or body.parent is None:
        return None
    holder = body.parent
    hook = body if body.type == "method" else holder.parent if holder.type in ("do_block", "block") else holder
    if not (
        hook.type == "call" and _ruby_callee(hook, data) in _RUBY_BEFORE_HOOKS
        or hook.type == "method" and _text(hook.child_by_field_name("name"), data) == "setup"
    ):
        return None
    return (hook,) if direct else _enclosing_test(hook, _PROFILES["ruby"], data)[0]


#: Blocks a Flipper write may sit in and still say which branch its test runs.
_RUBY_WRITE_HOLDERS = frozenset({"before", "after", "around", "setup", "teardown"})


def _ruby_write_elsewhere(statement: Node, data: bytes) -> bool:
    """Whether ``statement`` is a Flipper write inside a block that is not a
    test, a group or a hook: ``expect { Flipper.enable(:k) }.to change { … }``
    is a test OF the write, and deleting the write would empty it."""
    if not _FLIPPER_WRITE.match(" ".join(_text(statement, data).split())):
        return False
    body = statement.parent
    holder = body.parent if body is not None else None
    if holder is None:
        return False
    if holder.type in ("block", "do_block"):
        call = holder.parent
        if call is not None and call.parent is not None and call.parent.type == "argument_list":
            # `define_method(:test_a, -> { … })`
            made = call.parent.parent
            call = made if made is not None and ruby_made_tests.makes_test(made) else call
        return not (
            call is not None
            and (
                _ruby_test(call, data) is not None
                or ruby_made_tests.many(call)
                or _ruby_callee(call, data) in _RUBY_WRITE_HOLDERS | _RUBY_GROUP_CALLEES
            )
        )
    if holder.type == "method":
        name = _text(holder.child_by_field_name("name"), data)
        return not (name.startswith("test_") or name in ("setup", "teardown"))
    return holder.type not in ("program", "class", "module", "body_statement")


def _resolve_flipper(
    source: str, flag_key: str, treatment: bool, accessors: tuple[str, ...], key_texts: frozenset[str]
) -> tuple[str, list[Removal]]:
    """:func:`resolve` for a Ruby test of a direct read: Flipper's
    ``enable``/``disable`` of the key, and a stub of a read callee answering
    for the key (``allow(Flipper).to receive(:enabled?).with(:k, u).and_return(true)``).
    A Flipper write after the test's code is its reset, and goes either way."""
    found = _flipper_statements(source, flag_key, accessors, key_texts)
    if found is None:
        return source, []
    root, data, _, patterns = found
    return _resolve_found(source, found, _ruby_reach(root, data, patterns, treatment), treatment)


def _resolve_found(
    source: str, found: tuple[Node, bytes, list[Node], list[tuple[str, re.Pattern[str]]]], reach: ruby_flag_reach.Reach, treatment: bool
) -> tuple[str, list[Removal]]:
    root, data, statements, patterns = found
    decided, extra = _ruby_pinned_hooks(_ruby_decidable(statements), data, patterns, treatment, reach)
    held = {s.id for s in decided}
    statements = [s for s in statements if s.id not in held]
    return _apply(
        source, "ruby", _PROFILES["ruby"], root, data, statements, patterns, treatment, extra, keeps=reach.may_keep
    )


def _ruby_decidable(statements: list[Node]) -> list[Node]:
    # `def setup = Flipper.enable(:k)`: the body is no statement of a block.
    alone = [
        body for s in statements
        if s.type == "method" and (body := s.child_by_field_name("body")) is not None and body.type == "call"
    ]
    return [*statements, *alone]


def ruby_run_time_tests(
    source: str, now: str, flag_key: str, treatment: bool, accessors: tuple[str, ...], spellings: tuple[str, ...]
) -> tuple[str | None, list[str]]:
    """What a Ruby test file says of the tests it makes under names put together at run time
    (:mod:`flag_cleanup.ruby_made_tests`): ``(why the flag is refused, rows)``. Reads only.

    Every definition in ``now``, the file as the run leaves it, is asked whether a line that sets
    the removed value is in it or runs before it: one that is gone cannot fail, and one that is
    there cannot be missed. ``source``, the file as the customer had it, adds the two things the run
    took away: a ``setup`` pin it deleted with the tests it belonged to, and a line setting the kept
    value after the removed one."""
    if "define_method" not in now:
        return None, []
    before = _flipper_statements(source, flag_key, accessors, spellings)
    if before is None:
        return None, []
    judged = _RubyJudged(before, treatment)
    after = _flipper_statements(now, flag_key, accessors, spellings)
    left = _RubyJudged(after, treatment) if after is not None else None
    root = after[0] if after is not None else _PROFILES["ruby"].parse(now, "ruby")
    made = left.made if left is not None else _ruby_made(root)
    if not made:
        return None, []
    originals = _ruby_originals(made, left.writes if left is not None else [], judged)
    # The customer's file again, with some of its lines: those of a `setup` the run deleted, and
    # those in none of these definitions.
    hooks = _ruby_hook_pins_taken(before, treatment)
    taken = _RubyJudged(before, treatment, {h.id for h in hooks}) if hooks else None
    outside: _RubyJudged | None = None
    lost_of: dict[int, list[Node]] = {}  # (many a definition reads the same as others)
    refused: list[tuple[int, str]] = []
    unread: dict[tuple[int | None, str], tuple[Node | None, list[Node]]] = {}
    for node in made:
        were = originals[node.id]
        if id(were) not in lost_of:
            lost_of[id(were)] = [o for o in were if judged.level(o)]
        lost = lost_of[id(were)]
        if were and not lost:
            continue
        level = left.level(node) if left is not None else NOTHING
        if level and were and not left.sets_itself(node):
            # By a hook, whose line of the kept value the run may have taken.
            if outside is None:
                spans = [(m.start_byte, m.end_byte) for m in judged.made]
                outside = _RubyJudged(before, treatment, {
                    w.id for w in judged.writes if not any(start <= w.start_byte < end for start, end in spans)
                })
            level = max(outside.level(o) for o in lost)
        if taken is not None and lost:
            level = max(level, *(taken.level(o) for o in lost))
        if were:
            level = min(level, max(judged.level(o) for o in lost))
        if not level:
            continue
        if ruby_made_tests.many(node) and level == REFUSES:
            refused.append(((lost or [node])[0].start_point[0] + 1, " ".join(ruby_made_tests.written(node).split())))
        else:
            group = ruby_made_tests.class_of(node)
            runs = judged.run_by((lost or [node])[0]) if level == LISTS else ""
            unread.setdefault((group.id if group is not None else None, runs), (group, []))[1].append(node)
    reason = None
    if refused:
        line, name = min(refused)
        reason = (
            f"line {line} makes tests with names put together at run time (`define_method({name})`), and one may run with "
            "the value this removal rules out and fail afterwards; write them out with their names, or delete them, first"
        )
    rows: list[str] = []
    for (_, runs), (group, nodes) in unread.items():
        by = f", which {runs} too" if runs else ""
        if len(nodes) > _RUBY_LISTED_TESTS:
            name = group.child_by_field_name("name") if group is not None else None
            where = f" in {name.text.decode('utf-8', 'replace')}" if name is not None else ""
            rows.append(
                f"{len(nodes)} `define_method` calls{where}, lines {nodes[0].start_point[0] + 1}-{nodes[-1].end_point[0] + 1}{by}"
            )
        else:
            rows += [
                f"line {n.start_point[0] + 1}, `define_method({' '.join(ruby_made_tests.written(n).split())})`{by}" for n in nodes
            ]
    return reason, rows


def _ruby_made(root: Node) -> list[Node]:
    return [n for n in _walk(root) if n.type == "call" and (ruby_made_tests.many(n) or ruby_made_tests.unread(n))]


#: How sure it is that a definition runs with the removed value: not at all, enough for a row (a
#: line sets the kept value after it, but may never run or come too late, or only a class built on
#: its own sets the removed one), or enough to refuse the flag.
NOTHING, LISTS, REFUSES = range(3)


class _RubyJudged:
    """The definitions of one text whose tests have names put together at run time, and how sure it
    is that they run with the removed value. ``only``: of the writes of that value, those with these ids."""

    def __init__(
        self, found: tuple[Node, bytes, list[Node], list[tuple[str, re.Pattern[str]]]], treatment: bool,
        only: set[int] | None = None,
    ) -> None:
        root, data, _, patterns = found
        writes = _ruby_writes(root, data, patterns, treatment)
        self.writes = [w for w, _ in writes]
        self.made = _ruby_made(root)
        self._answers: dict[int, int] = {}
        self._root = root
        self._counted = [(w, kept) for w, kept in writes if kept or only is None or w.id in only]
        self._reach = ruby_flag_reach.Reach(root, self._counted, judged=True) if self.made else None
        self._within: dict[int, ruby_flag_reach.Reach] = {}

    def level(self, node: Node) -> int:
        if node.id not in self._answers:
            if self._may_lose(node, False):
                self._answers[node.id] = REFUSES if self._reach.ends_lost(node) and not self._set_again(node) else LISTS
            else:
                self._answers[node.id] = LISTS if self._may_lose(node, True) or self.run_by(node) else NOTHING
        return self._answers[node.id]

    def sets_itself(self, node: Node) -> bool:
        return self._reach is not None and self._reach.sets_itself(node)

    def _set_again(self, node: Node) -> bool:
        """Whether ``node`` sets the kept value, and does so after each line in it that sets the
        removed one."""
        held = [(w, kept) for w, kept in self._counted if node.start_byte <= w.start_byte < node.end_byte]
        again = [w for w, kept in held if kept]
        return bool(again) and all(
            any(k.start_byte > w.start_byte and not ruby_flag_reach.either_or(w, k) for k in again)
            for w, kept in held if not kept
        )

    def run_by(self, node: Node) -> str:
        """The class built on that of ``node`` which runs it with the removed value, and how many
        more do; empty when none does."""
        own = ruby_made_tests.class_of(node)
        found = [
            _text_of(c.child_by_field_name("name")) for c in self._setting
            if self._reach is not None and own in self._reach.built_on(c) and self._as_run_in(c).may_lose(node, plain=True)
        ]
        return "" if not found else f"`{found[0]}` runs" if len(found) == 1 else f"`{found[0]}` and {len(found) - 1} more run"

    def _may_lose(self, node: Node, plain: bool) -> bool:
        if self._reach is None or not self._reach.may_lose(node, plain):
            return False
        # The hooks of a class do not run for one written in it.
        own = ruby_made_tests.class_of(node)
        return own is None or ruby_made_tests.class_of(own) is None or any(
            own.start_byte <= w.start_byte < own.end_byte for w in self._reach.removed
        )

    @functools.cached_property
    def _setting(self) -> list[Node]:
        """The classes built on another that set the removed value outside their tests: they run
        the tests of that one too."""
        found: list[Node] = []
        for write, kept in self._counted:
            holder = None if kept else write.parent
            while holder is not None and not (
                holder.type == "method" and _text(holder.child_by_field_name("name"), holder.text or b"").startswith("test_")
                or ruby_made_tests.may_make_test(holder)
            ):
                if holder.type == "class" and holder.child_by_field_name("superclass") is not None:
                    if holder not in found:
                        found.append(holder)
                    break
                holder = holder.parent
        return found

    def _as_run_in(self, group: Node) -> ruby_flag_reach.Reach:
        if group.id not in self._within:
            self._within[group.id] = ruby_flag_reach.Reach(self._root, self._counted, judged=True, runs_in=group)
        return self._within[group.id]


def _ruby_hook_pins_taken(
    found: tuple[Node, bytes, list[Node], list[tuple[str, re.Pattern[str]]]], treatment: bool
) -> list[Node]:
    """The pins of the removed value in a ``setup`` or ``before`` that the run deletes, though a
    definition under it stays."""
    root, data, statements, patterns = found
    pins = [s for s in _ruby_decidable(statements) if _ruby_hook_of(s, data) is not None]
    decided, _ = _ruby_pinned_hooks(pins, data, patterns, treatment, _ruby_reach(root, data, patterns, treatment))
    return [w for w, kept in _ruby_writes(root, data, patterns, treatment) if not kept and any(
        d.start_byte <= w.start_byte and w.end_byte <= d.end_byte for d in decided
    )]


def _ruby_originals(made: list[Node], writes: list[Node], judged: _RubyJudged) -> dict[int, list[Node]]:
    """For each definition of the finished file, those of the customer's it may be: of its class,
    the ones that read the same but for the lines that set the flag, else those of its name, else
    those of its body (a flag read in the name was folded), else those no other is."""
    def told(node: Node, cuts: list[Node], starts: list[int]) -> tuple[tuple[str, ...], str, str]:
        classes = []
        holder = ruby_made_tests.class_of(node)
        while holder is not None:
            name = holder.child_by_field_name("name")
            classes.append(name.text.decode("utf-8", "replace") if name is not None else "")
            holder = ruby_made_tests.class_of(holder)
        text, at = b"", node.start_byte
        whole = node.text or b""
        for cut in cuts[bisect.bisect_left(starts, node.start_byte) : bisect.bisect_left(starts, node.end_byte)]:
            text += whole[at - node.start_byte : cut.start_byte - node.start_byte]
            at = cut.end_byte
        text += whole[at - node.start_byte :]
        return tuple(classes), re.sub(r"[\s;]", "", ruby_made_tests.written(node)), re.sub(rb"[\s;]", b"", text).decode("utf-8", "replace")

    was = [(o, told(o, judged.writes, [w.start_byte for w in judged.writes])) for o in judged.made]
    now = [(n, told(n, writes, [w.start_byte for w in writes])) for n in made]
    same: dict[tuple, list[Node]] = {}
    named: dict[tuple, list[Node]] = {}
    bodied: dict[tuple, list[Node]] = {}
    inside: dict[tuple, list[Node]] = {}
    texts, names = {k for _, k in now}, {k[:2] for _, k in now}

    def body(key: tuple[tuple[str, ...], str, str]) -> tuple[tuple[str, ...], str]:
        return key[0], key[2].replace(key[1], "", 1)

    for o, key in was:
        same.setdefault(key, []).append(o)
        if key not in texts:
            named.setdefault(key[:2], []).append(o)
            bodied.setdefault(body(key), []).append(o)
            if key[:2] not in names:
                inside.setdefault(key[0], []).append(o)
    none: list[Node] = []
    return {n.id: same.get(k) or named.get(k[:2]) or bodied.get(body(k)) or inside.get(k[0], none) for n, k in now}


def _flipper_statements(
    source: str, flag_key: str, accessors: tuple[str, ...], key_texts: Iterable[str]
) -> tuple[Node, bytes, list[Node], list[tuple[str, re.Pattern[str]]]] | None:
    """``source`` parsed, its statements that name the flag in a write or a
    stub, and the patterns that read them; ``None`` when it has none."""
    reads = "|".join(re.escape(n) for n in sorted(_RUBY_FLAG_READ_CALLEES | set(accessors), key=len, reverse=True))
    if "Flipper" not in source and not re.search(r"\b(?:receive|stubs|expects|have_received)\(\s*:", source):
        return None
    profile = _PROFILES["ruby"]
    data = source.encode("utf-8")
    root = profile.parse(source, "ruby")
    consts = [k.name for k in key_const.key_consts(root, data, "ruby", flag_key)]
    key = _ruby_key(flag_key, [*consts, *key_texts])
    symbol = rf"(?::(?:{reads})|['\"](?:{reads})['\"])"
    mention = re.compile(
        rf"{_FLIPPER}\s*(?:\.\s*\w+\s*\(?\s*{key}|\[\s*{key})"
        rf"|\b(?:receive|have_received|stubs|expects)\(\s*{symbol}\s*\)[\s\S]*?{key}"
    )
    if not mention.search(source):
        return None
    statements = _statements(root, data, profile, lambda text: mention.search(text) is not None)
    patterns = [(kind, re.compile(p)) for kind, p in _flipper_patterns(key, reads)]
    return root, data, statements, patterns


#: The hooks that run around a test: test code, though no test. Pest's are
#: functions, PHPUnit's methods of a test class, PhpSpec's methods of a spec.
_PEST_HOOKS = frozenset({"beforeEach", "beforeAll", "afterEach", "afterAll"})
_PHPUNIT_HOOKS = frozenset({"setUp", "setUpBeforeClass", "tearDown", "tearDownAfterClass"})
_PHPSPEC_HOOKS = frozenset({"let", "letGo"})
#: The Pest functions a chain holding test code starts with.
_PEST_CALLS = frozenset({"it", "test", "describe", "uses", "pest"})
_PHP_AFTER_HOOKS = frozenset({"tearDown", "tearDownAfterClass", "afterEach", "afterAll", "letGo"})


def _php_test_code(statement: Node, data: bytes) -> bool:
    """Whether ``statement`` sits in test code: a Pest ``it``/``test``/hook
    call, or a method of a class extending a ``*TestCase`` (or ``*Test``), or of
    a PhpSpec class, that is a test or a hook. A Pennant write
    anywhere else is the application's own."""
    ancestor = statement.parent
    while ancestor is not None:
        if ancestor.type == "expression_statement" and ancestor.named_children:
            call = ancestor.named_children[0]
            callee = call.child_by_field_name("function") if call.type == "function_call_expression" else None
            if (callee is not None and _text(callee, data) in _PEST_HOOKS) or _php_test(ancestor, data) is not None:
                return True
        if ancestor.type == "method_declaration":
            name = _text(ancestor.child_by_field_name("name"), data)
            hooks = (
                _PHPSPEC_HOOKS if _in_php_spec(ancestor, data)
                else _PHPUNIT_HOOKS if _php_parent_class(ancestor, data).endswith(("TestCase", "Test"))
                and not php_pennant_tests.no_test_class(ancestor.parent.parent, data)
                else None
            )
            if hooks is not None and (name in hooks or _php_test(ancestor, data) is not None):
                return True
        ancestor = ancestor.parent
    return False


def php_pest_code(node: Node, data: bytes) -> bool:
    """Whether ``node`` sits in a closure handed to Pest anywhere in a chain:
    ``it('…', …)->group('x')``, ``uses(…)->beforeEach(…)``."""
    child, ancestor = node, node.parent
    while ancestor is not None:
        if ancestor.type in ("function_call_expression", "member_call_expression") and child.type == "arguments":
            root = ancestor
            while root is not None and root.type == "member_call_expression":
                root = root.child_by_field_name("object")
            callee = root.child_by_field_name("function") if root is not None and root.type == "function_call_expression" else None
            if callee is not None and _text(callee, data).lstrip("\\") in _PEST_HOOKS | _PEST_CALLS:
                return True
        child, ancestor = ancestor, ancestor.parent
    return False


#: The hooks that run before each test (or the class): a pin there states the
#: branch for every test it governs.
_PHP_BEFORE_HOOKS = frozenset({"setUp", "setUpBeforeClass", "beforeEach", "beforeAll", "let"})


def _php_hook_of(statement: Node, data: bytes, hooks: frozenset[str] = _PHP_BEFORE_HOOKS) -> Node | None:
    """The hook of ``hooks`` ``statement`` is pinned in, or ``None``: a Pest
    ``beforeEach``/``beforeAll`` call, or a ``setUp``/``setUpBeforeClass`` of a
    test class, with no test between them."""
    ancestor = statement.parent
    while ancestor is not None:
        if ancestor.type == "expression_statement" and ancestor.named_children:
            call = ancestor.named_children[0]
            callee = call.child_by_field_name("function") if call.type == "function_call_expression" else None
            name = _text(callee, data) if callee is not None else None
            if name in hooks & _PEST_HOOKS:
                return ancestor
            if _php_test(ancestor, data) is not None:
                return None
        if ancestor.type == "method_declaration":
            name = _text(ancestor.child_by_field_name("name"), data)
            if name in hooks - _PEST_HOOKS and _php_test_code(statement, data):
                return ancestor
            return None
        ancestor = ancestor.parent
    return None


def _php_hook_body(hook: Node) -> Node | None:
    if hook.type == "method_declaration":
        return hook.child_by_field_name("body")
    call = hook.named_children[0]
    for node in _walk(call):
        if node.type == "anonymous_function":
            return node.child_by_field_name("body")
    return None


def _php_governed_tests(hook: Node, data: bytes) -> list[Node]:
    """The tests ``hook`` runs before: those of its class, or those in the
    block a Pest hook sits in, outermost only."""
    scope = hook.parent.parent if hook.type == "method_declaration" else hook.parent
    found: list[Node] = []
    stack = list(scope.children) if scope is not None else []
    while stack:
        node = stack.pop(0)
        if node.id != hook.id and _php_test(node, data) is not None:
            found.append(node)
            continue
        stack = list(node.children) + stack
    return found


def _php_base_class(hook: Node) -> bool:
    """Whether ``hook`` is a method of an abstract class or a trait: other
    files hold the tests it runs before."""
    owner = hook.parent.parent if hook.type == "method_declaration" else None
    return owner is not None and (
        owner.type == "trait_declaration" or any(c.type == "abstract_modifier" for c in owner.children)
    )


def _php_pinned_hooks(
    statements: list[Node],
    data: bytes,
    patterns: list[tuple[str, re.Pattern[str]]],
    treatment: bool,
    branch: Callable[[Node], str],
    pin_kept: bool = False,
) -> tuple[list[Node], list[tuple[int, int, Removal]]]:
    """``(statements decided here, spans)`` for the pins that sit in a
    before-hook. A pin of the kept value goes, and the hook with it once nothing
    else is left in it. A pin of the removed value means every test the hook
    governs starts on the removed branch: those ``branch`` proves to run it go
    (:mod:`flag_cleanup.php_pennant_tests`), and the pin and the hook with them,
    unless a test is left that may still need it, or the tests are not in this
    file (an abstract base class). A hook pinning both values is left, and with
    ``pin_kept`` one pinning the kept value."""
    hooks: dict[int, tuple[Node, list[tuple[Node, bool]]]] = {}
    for statement in statements:
        hook = _php_hook_of(statement, data)
        if hook is None:
            continue
        kind, value, _ = _recognise(_text(statement, data), patterns)
        hooks.setdefault(hook.id, (hook, []))[1].append((statement, value == "true" if kind else None))
    decided: list[Node] = []
    spans: list[tuple[int, int, Removal]] = []
    deleted: list[Node] = []
    for hook, pins in hooks.values():
        decided += [s for s, _ in pins]
        values = {v for _, v in pins}
        body = _php_hook_body(hook)
        if None in values or len(values) != 1 or body is None:
            continue
        removed = values == {not treatment}
        if pin_kept and not removed:
            continue
        doomed, needed = [], removed and _php_base_class(hook)
        if removed and not needed:
            governed = {test.id: (test, branch(test)) for test in _php_governed_tests(hook, data)}
            doomed = [test for test, runs in governed.values() if runs == php_pennant_tests.OFF]
            needed = not governed or any(runs == php_pennant_tests.UNKNOWN for _, runs in governed.values())
        for test in doomed:
            if not any(test.id == d.id for d in deleted):
                deleted.append(test)
                spans.append(
                    (_with_leading_comments(test, data), test.end_byte, Removal(TEST, _php_test(test, data) or ""))
                )
        if needed:
            continue
        pin_ids = {s.id for s, _ in pins}
        rest = [
            c
            for c in body.named_children
            if c.type != "comment"
            and c.id not in pin_ids
            and not re.fullmatch(r"parent::\w+\(\s*\);?", " ".join(_text(c, data).split()))
        ]
        text = " ".join(_text(pins[0][0], data).split())
        if rest:
            spans += [(*_line_span(s, data), Removal(STUB, " ".join(_text(s, data).split()))) for s, _ in pins]
        else:
            spans.append((_with_leading_comments(hook, data), hook.end_byte, Removal(STUB, text)))
    return decided, spans


#: Laravel Pennant's facade, as a call on it starts.
_PENNANT = r"\\?(?:\w+\\)*Feature::"
#: What makes a `Feature::define` answer a literal through a closure.
_PHP_ANSWER = r"(?:static\s+)?fn\s*\([^()]*\)\s*(?::\s*\??\w+\s*)?=>\s*"


def pennant_lines(rows: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """The ``(path, text)`` rows whose text is a Pennant call, not a mock's."""
    return [row for row in rows if re.match(_PENNANT, row[1])]


def _pennant_key(root: Node, data: bytes, flag_key: str, key_texts: Iterable[str]) -> str:
    """The key as a Pennant statement can spell it. Each of ``key_texts`` is
    matched whole: ``Keys::X`` is not ``Keys::X->value``."""
    quoted = _key(flag_key, [k.name for k in key_const.key_consts(root, data, "php", flag_key)])
    spelled = "|".join(rf"{re.escape(t)}(?![\w\\]|\s*(?:->|::))" for t in sorted(key_texts, key=len, reverse=True))
    return rf"(?:{quoted}|{spelled})" if spelled else quoted


def pennant_pins_left(
    source: str, flag_key: str, treatment: bool, key_texts: Iterable[str] = (), test_file: bool = False
) -> list[tuple[int, str, str]]:
    """``(line, call, for which tests)`` for each Pennant call in ``source``'s
    test code that still sets the removed value: a ``define``, a write for one
    scope (``Feature::for($user)->deactivate('k')``), or a write
    :func:`_resolve_php` could not decide. In a ``test_file`` every line is test
    code: a helper, a trait, a hook in ``tests/Pest.php``. Their tests may fail now. One in an
    after-hook sets nothing for a test and is not told."""
    if "Feature::" not in source:
        return []
    data = source.encode("utf-8")
    root = _PROFILES["php"].parse(source, "php")
    key = _pennant_key(root, data, flag_key, key_texts)
    removed = "false" if treatment else "true"
    keys = rf"(?:{key}|\[(?:[^\[\]]*,)?\s*{key}\s*(?:,[^\[\]]*)?\])"
    writes = [rf"deactivate(?:ForEveryone)?\(\s*{keys}", rf"activate(?:ForEveryone)?\(\s*{keys}\s*,\s*false"]
    if not treatment:
        writes = [rf"activate(?:ForEveryone)?\(\s*{keys}(?:\s*,\s*true)?"]
    returned = rf"(?:static\s+)?function\s*\([^()]*\)\s*(?::\s*\??\w+\s*)?\{{\s*return\s+{removed}\s*;\s*\}}"
    pin = re.compile(
        rf"{_PENNANT}(?:{_BALANCED}->\s*)?(?:{'|'.join(writes)}|define\(\s*{key}\s*,\s*(?:(?:{_PHP_ANSWER})?{removed}|{returned}))\s*,?\s*\)"
    )
    return [
        (node.start_point[0] + 1, " ".join(_text(node, data).split()), _php_reach(node, data))
        for node in _walk(root)
        if node.type in ("scoped_call_expression", "member_call_expression")
        and pin.fullmatch(_text(node, data)) is not None
        and php_pennant_tests.pennant_call(node, data)
        and (test_file or _php_test_code(node, data))
        and not _php_runs_after(node, data)
    ]


def _php_reach(node: Node, data: bytes) -> str:
    """The tests a line of test code sets something for, unless it is its own."""
    if _php_in_hook(node, data, _PHP_BEFORE_HOOKS):
        return "every test this hook runs before"
    while node is not None and _php_test(node, data) is None:
        if node.type in ("function_definition", "method_declaration"):
            return "every test that calls it"
        node = node.parent
    return ""


def _php_runs_after(node: Node, data: bytes) -> bool:
    return _php_in_hook(node, data, _PHP_AFTER_HOOKS)


def _php_in_hook(node: Node, data: bytes, hooks: frozenset[str]) -> bool:
    """Whether ``node`` sits in one of ``hooks``, on its own or chained
    (``uses(TestCase::class)->afterEach(…)``)."""
    if _php_hook_of(node, data, hooks) is not None:
        return True
    while node is not None:
        name = node.child_by_field_name("name") if node.type == "member_call_expression" else None
        if name is not None and _text(name, data) in hooks & _PEST_HOOKS:
            return True
        node = node.parent
    return False


def _pennant_holder(statement: Node, data: bytes) -> Node | None:
    """The test ``statement`` sits in, else the before-hook."""
    node = statement.parent
    while node is not None and _php_test(node, data) is None:
        node = node.parent
    return node if node is not None else _php_hook_of(statement, data)


def _resolve_php(
    source: str,
    flag_key: str,
    treatment: bool,
    key_texts: frozenset[str] = frozenset(),
    pin_kept: bool = False,
    accessors: tuple[str, ...] = (),
) -> tuple[str, list[Removal]]:
    """:func:`resolve` for PHP. A test states its branch through Laravel
    Pennant, ``Feature::activate('k');``, or through a mock taking the real
    call (:func:`_php_mock_patterns`). A ``Feature::define``
    of the kept value goes too; one of the removed value is left, since it is
    as often a test's setting for something else as the branch it tests.

    ``key_texts`` are the key's other spellings here: a feature class
    (``Voucher::class``), a constant or enum case of another file. With
    ``pin_kept`` a read of the key outlives the run, so a statement setting the
    kept value stays."""
    pennant = re.search(r"\bFeature::(?:(?:de)?activate|define)", source) is not None
    if not pennant and not _php_mocks_a_read(source, accessors):
        return source, []
    profile = _PROFILES["php"]
    data = source.encode("utf-8")
    root = profile.parse(source, "php")
    key = _pennant_key(root, data, flag_key, key_texts)
    define = rf"{_PENNANT}define\(\s*{key}\s*,\s*(?:{_PHP_ANSWER})?(?P<value>{'true' if treatment else 'false'})\s*,?\s*\)"
    pattern = (
        STUB,
        re.compile(rf"{_PENNANT}(?P<value>activate|deactivate)(?:ForEveryone)?\(\s*{key}(?:\s*,\s*true)?\s*,?\s*\)"),
    )
    patterns = [pattern, (STUB, re.compile(define))]
    write = re.compile(rf"\bFeature::(?:de)?activate\w*\(\s*{key}")
    defined = re.compile(rf"{define}\s*;")
    tests = php_pennant_tests.Tests(data, key, treatment, _reads("php", accessors, source)) if pennant else None

    def states(statement: Node) -> bool:
        text = _text(statement, data)
        written = write.search(text) is not None
        if not written and defined.search(text) is None or not php_pennant_tests.on_facade(statement, data):
            return False
        # Beside a write of the removed value, that one decides the test.
        holder = None if written else _pennant_holder(statement, data)
        return holder is None or tests.sets_only_kept(holder)

    statements = [
        s
        for s in _statements(root, data, profile, lambda text: write.search(text) or defined.search(text))
        if states(s) and _php_test_code(s, data)
    ]
    mocks = _php_mock_patterns(_reads("php", accessors, source), key)
    doubles = [
        s
        for s in _statements(root, data, profile, lambda text: _php_mocks_a_read(text, accessors))
        if _recognise(_text(s, data), mocks)[0] is not None
    ]
    decided, extra = _php_pinned_hooks(statements, data, patterns, treatment, tests.branch, pin_kept) if statements else ([], [])
    if pin_kept:
        statements = _pennant_removed_only(statements, data, patterns, treatment)
    # What the hooks' tests hold is judged with them, not again.
    gone = [(a, b) for a, b, r in extra if r.kind == TEST]
    held = {s.id for s in decided} | {
        s.id for s in statements if any(a <= s.start_byte and s.end_byte <= b for a, b in gone)
    }
    statements = [s for s in statements if s.id not in held]
    # A test setting the removed value goes only when it is proven to run that
    # branch. Every line of one that is not stays, and is listed.
    kept_tests = {
        holder.id
        for s in statements
        if _recognise(_text(s, data), patterns)[1] == ("false" if treatment else "true")
        and (holder := _pennant_holder(s, data)) is not None
        and tests.branch(holder) != php_pennant_tests.OFF
    }
    statements = [s for s in statements if getattr(_pennant_holder(s, data), "id", None) not in kept_tests]
    doubles = [s for s in doubles if not any(a <= s.start_byte and s.end_byte <= b for a, b in gone)]
    return _apply(source, "php", profile, root, data, statements + doubles, patterns + mocks, treatment, extra)


#: What follows a call a PHP mocking library took: Prophecy's (and PhpSpec's)
#: promises and predictions, Mockery's and Phake's answers and counts.
_PHP_MOCKED = r"(?:should(?:Not)?(?:Be|HaveBeen)Called\w*|will\w*|thenReturn\w*|thenThrow\w*|thenAnswer\w*|thenCallParent|and[A-Z]\w*)"
#: A mock in a variable or a property; never ``$this``, the object a PhpSpec
#: example describes.
_PHP_HOLDER = r"\$(?:this\s*->\s*|(?!this\b))\w+"


def _php_holder_name(statement: Node, data: bytes) -> str | None:
    """The mock a statement of the test talks about."""
    match = re.search(_PHP_HOLDER, _text(statement, data))
    return "".join(match.group(0).split()) if match is not None else None


def _php_mock_patterns(reads: str, key: str) -> list[tuple[str, re.Pattern[str]]]:
    """The PHP libraries that stub by taking the REAL call, which the engine
    would fold: Prophecy, on its own or in PhpSpec
    (``$m->isOn('k')->shouldBeCalled()->willReturn(true);``), Phake
    (``Phake::when($m)->isOn('k')->thenReturn(true);``) and Mockery's
    ``allows()``/``expects()`` (``$m->allows()->isOn('k')->andReturn(true);``)."""
    read = rf"\s*->\s*(?:{reads})\s*\(\s*{key}\s*{_TAIL}"
    expected = r"(?:\s*->\s*should(?:Not)?(?:Be|HaveBeen)Called\w*\(\s*\d*\s*\))"
    counted = r"(?:\s*->\s*(?:once|twice|zeroOrMoreTimes|never|atLeast|atMost|byDefault|ordered)\(\s*\)|\s*->\s*times\(\s*\d+\s*\))"
    phake = r"\\?(?:\w+\\)*Phake\s*::\s*"
    # Said not to be called: what it would answer decides nothing.
    not_called = r"\s*->\s*should(?:Not(?:Be|HaveBeen)Called\(\s*\)|(?:Be|HaveBeen)CalledTimes\(\s*0\s*\))(?P<never>)"
    never = r"(?:\s*->\s*never\(\s*\)|(?<!atLeast\(\))\s*->\s*times\(\s*0\s*\))(?P<never>)"
    promised = r"(?:\s*->\s*willReturn\(\s*(?:true|false)\s*\))?"
    answered = r"(?:\s*->\s*andReturns?\(\s*(?:true|false)\s*\))?"
    double = rf"{_PHP_HOLDER}\s*->\s*(?:allows|expects)\(\s*\){read}"
    return [
        (kind, re.compile(pattern))
        for kind, pattern in (
            (VERIFICATION, rf"{_PHP_HOLDER}{read}{promised}{not_called}{promised}"),
            (VERIFICATION, rf"{double}{counted}*{answered}{never}{counted}*{answered}"),
            (STUB, rf"{_PHP_HOLDER}{read}{expected}*\s*->\s*willReturn\(\s*{_BOOL}\s*\){expected}*"),
            (VERIFICATION, rf"{_PHP_HOLDER}{read}{expected}+(?P<called>)"),
            (STUB, rf"{phake}when\(\s*{_PHP_HOLDER}\s*\){read}\s*->\s*thenReturn\(\s*{_BOOL}\s*\)"),
            (VERIFICATION, rf"{phake}verify\(\s*{_PHP_HOLDER}\s*,\s*{phake}(?:never\(\s*\)|times\(\s*0\s*\))\s*\){read}(?P<never>)"),
            (VERIFICATION, rf"{phake}verify\(\s*{_PHP_HOLDER}(?:\s*,{_BALANCED})?\s*\){read}(?P<called>)"),
            (
                STUB,
                rf"{double}{counted}*\s*->\s*andReturns?\(\s*{_BOOL}\s*\){counted}*",
            ),
            (VERIFICATION, rf"{double}{counted}*(?P<unanswered>)"),
            (VERIFICATION, rf"{_PHP_HOLDER}\s*->\s*shouldNotHaveReceived\(\s*\){read}{counted}*(?P<never>)"),
            (VERIFICATION, rf"{_PHP_HOLDER}\s*->\s*shouldHaveReceived\(\s*\){read}{counted}*(?P<called>)"),
        )
    ]


def php_calls_before_reads(source: str, flag_key: str, accessors: tuple[str, ...], key_texts: Iterable[str] = ()) -> set[str]:
    """The methods ``source`` calls on the way to a read of the flag:
    ``setUser`` in ``$this->manager->setUser($user)->isOn('k')``."""
    reads = re.compile(_reads("php", accessors, source))
    data = source.encode("utf-8")
    root = _PROFILES["php"].parse(source, "php")
    key = re.compile(rf"\(\s*{_pennant_key(root, data, flag_key, key_texts)}")
    found: set[str] = set()
    for node in _walk(root):
        name = node.child_by_field_name("name") if node.type == "member_call_expression" else None
        arguments = node.child_by_field_name("arguments") if name is not None else None
        if arguments is None or reads.fullmatch(_text(name, data)) is None or key.match(_text(arguments, data)) is None:
            continue
        target = node.child_by_field_name("object")
        while target is not None and target.type == "member_call_expression":
            found.add(_text(target.child_by_field_name("name"), data))
            target = target.child_by_field_name("object")
    return found


def php_predictions_left(source: str, removed: Iterable[str], methods: set[str]) -> list[tuple[int, str]]:
    """``(line, call)`` for each expectation left in ``source`` that one of
    ``methods`` is called on a mock whose stub or verification of the read is
    among the ``removed`` statements, or that hands that mock out: with the
    read gone, nothing may call it. An expectation of no call, or a Mockery
    stub without a count, cannot fail so."""
    holders = {"".join(m.group(0).split()) for text in removed if (m := re.search(_PHP_HOLDER, text)) is not None}
    if not holders or not methods:
        return []
    data = source.encode("utf-8")
    holder, names = rf"(?P<holder>{_PHP_HOLDER})\s*", "|".join(re.escape(m) for m in sorted(methods))
    named = rf"\(\s*[\"'](?:{names})[\"']"
    called = rf"->\s*(?:{names})\s*\("
    counted = r"\).*->\s*(?:once|twice|times|atLeast)\("
    expected = [
        re.compile(pattern, re.DOTALL)
        for pattern in (
            rf"{holder}{called}{_BALANCED}\).*->\s*should(?:Be|HaveBeen)Called",
            rf"{holder}->\s*(?:expects|shouldHaveReceived)\(\s*\)\s*{called}",
            rf"{holder}->\s*(?:expects|shouldHaveReceived){named}",
            rf"{holder}->\s*allows\(\s*\)\s*{called}{_BALANCED}{counted}",
            rf"{holder}->\s*(?:allows|shouldReceive){named}{counted}",
            rf"\\?(?:\w+\\)*Phake\s*::\s*verify\(\s*{holder}(?:,{_BALANCED})?\)\s*{called}",
        )
    ]
    no_call = re.compile(r"(?:\bnever|\bzeroOrMoreTimes)\(\s*\)|[tT]imes\(\s*0\s*\)")
    given = re.compile(rf"->\s*(?:willReturn|andReturns?)\(\s*(?P<holder>{_PHP_HOLDER})\s*(?:->\s*reveal\(\s*\)\s*)?\)")
    found = []
    profile = _PROFILES["php"]
    for node in _statements(profile.parse(source, "php"), data, profile, lambda text: re.search(rf"\b(?:{names})\b", text) is not None):
        if node.type != "expression_statement":
            continue
        text = _code_only(_text(node, data))
        match = next((m for p in expected if (m := p.match(text)) is not None), None)
        if match is None or no_call.search(text) is not None or not _php_test_code(node, data):
            continue
        if any("".join(m.group("holder").split()) in holders for m in (match, given.search(text)) if m is not None):
            found.append((node.start_point[0] + 1, " ".join(_text(node, data).split()).rstrip(";")))
    return found


def _php_holder(statement: Node, data: bytes) -> Node:
    """The test ``statement`` sits in, else its hook, its method or function,
    or the file."""
    holder = _pennant_holder(statement, data) or statement.parent
    while holder.parent is not None and holder.type not in ("method_declaration", "function_definition", "expression_statement"):
        holder = holder.parent
    if holder.type == "expression_statement" and _php_test(holder, data) is None and _php_hook_of(statement, data) != holder:
        while holder.parent is not None and holder.type not in ("method_declaration", "function_definition"):
            holder = holder.parent
    return holder


def php_tests_losing_mocks(
    before: str, after: str, removed: Iterable[str], flag_key: str, treatment: bool, accessors: tuple[str, ...],
    key_texts: Iterable[str], survivor: str | None,
) -> list[tuple[int, str, str]]:
    """``(line in ``after``, removed line, why)``, once for each test, hook or
    helper still in ``after`` that lost one of the ``removed`` mock lines and
    may fail for it: ``survivor`` still mentions the flag, so a read may reach
    the mock; or the mock never answered the read, so what it ran was the off
    branch."""
    data = before.encode("utf-8")
    root = _PROFILES["php"].parse(before, "php")
    key, reads = _pennant_key(root, data, flag_key, key_texts), _reads("php", accessors, before)
    patterns, gone = _php_mock_patterns(reads, key), set(removed)
    other = rf"(?!\s*{key})\s*(?:[\"']|\\?(?:\w+\\)*\w+\s*::\s*\w+\b(?!\s*\())"
    answers = r"[^;]*->\s*(?:will|then|and[A-Z])\w*\("
    answer = re.compile(
        rf"->\s*(?:{reads})\s*\((?!{other}){answers}|[\"'](?:{reads})[\"'](?![^;]*\bwith\({other}){answers}"
    )
    tests = [n for n in _walk(root) if _php_test(n, data) is not None]
    rest = bytearray(data)
    for test in tests:
        rest[test.start_byte : test.end_byte] = b" " * (test.end_byte - test.start_byte)
    shared = answer.search(_code_only(rest.decode("utf-8", "replace"))) is not None

    lost: dict[int, tuple[Node, str, str]] = {}
    for statement in _statements(root, data, _PROFILES["php"], lambda text: _php_mocks_a_read(text, accessors)):
        text = " ".join(_text(statement, data).split())
        kind, _, groups = _recognise(_text(statement, data), patterns)
        if kind is None or text not in gone:
            continue
        holder = _php_holder(statement, data)
        silent = treatment and (groups.get("unanswered") is not None or groups.get("called") is not None)
        if silent and not shared and answer.search(_code_only(_text(holder, data))) is None:
            why = "this line was removed; the mock gave the read no answer, which counted as off"
        elif survivor is not None:
            why = f"this line was removed, but {survivor} still names the flag and may need it"
        else:
            continue
        lost.setdefault(holder.id, (holder, text.rstrip(";"), why))

    def name(node: Node, source: bytes) -> str | None:
        if node.type in ("method_declaration", "function_definition"):
            return _text(node.child_by_field_name("name"), source)
        call = node.named_children[0] if node.type == "expression_statement" and node.named_children else None
        if call is None or call.type != "function_call_expression":
            return None
        return _php_test(node, source) or _text(call.child_by_field_name("function"), source)

    now = after.encode("utf-8")
    left: dict[str | None, list[Node]] = {}
    for node in _walk(_PROFILES["php"].parse(after, "php")):
        left.setdefault(name(node, now), []).append(node)
    was: dict[str | None, list[int]] = {}
    for node in _walk(root):
        was.setdefault(name(node, data), []).append(node.id)
    found = []
    for holder, text, why in lost.values():
        called = name(holder, data)
        same = left.get(called, []) if called is not None else []
        if not same:
            if _php_test(holder, data) is None:
                found.append((1, text, why))  # the file itself, or a hook deleted with it
            continue
        index = was[called].index(holder.id) if len(was[called]) == len(same) else 0
        found.append((same[index].start_point[0] + 1, text, why))
    return found


def php_reads_outside_tests(source: str, accessors: tuple[str, ...]) -> int:
    """How many calls of a read callee ``source`` makes that no test does."""
    data = source.encode("utf-8")
    reads = re.compile(_reads("php", accessors, source))
    if reads.search(source) is None:
        return 0
    return sum(
        1
        for node in _walk(_PROFILES["php"].parse(source, "php"))
        if node.type in php_pennant_tests.CALLS
        and (name := node.child_by_field_name("name") or node.child_by_field_name("function")) is not None
        and reads.fullmatch(_text(name, data)) is not None
        and not (_php_test_code(node, data) or php_pest_code(node, data))
    )


def _php_mocks_a_read(text: str, accessors: tuple[str, ...]) -> bool:
    return re.search(
        rf"->\s*(?:{_reads('php', accessors, text)})\s*\([^;]*->\s*{_PHP_MOCKED}\s*\("
        rf"|\bPhake\s*::\s*(?:when|verify)\b|->\s*(?:should(?:Not)?HaveReceived|allows|expects)\(\s*\)\s*->",
        text,
    ) is not None


def php_mocks_left(source: str, flag_key: str, accessors: tuple[str, ...], key_texts: Iterable[str] = ()) -> list[str]:
    """Each statement of ``source`` that hands a mocking library the read of
    the flag, or chains a PhpSpec matcher on it (``$this->isOn('k')->shouldBe(true)``):
    the fold would leave ``true->willReturn(true)``, which is no PHP."""
    reads = _reads("php", accessors, source)
    if not re.search(rf"->\s*(?:{reads})\s*\(", source):
        return []
    data = source.encode("utf-8")
    root = _PROFILES["php"].parse(source, "php")
    key = _pennant_key(root, data, flag_key, key_texts)
    read = re.compile(rf"(?:{reads})\s*\(\s*{key}\s*{_TAIL}")
    entry = re.compile(r"\bPhake\s*::\s*(?:when|verify)\w*\(|->\s*(?:allows|expects|shouldHaveReceived|shouldNotHaveReceived)\(\s*\)$")
    mocked = re.compile(rf"(?:{_PHP_MOCKED}|should\w+)")
    left: dict[int, str] = {}
    for node in _walk(root):
        if node.type != "member_call_expression":
            continue
        name, target, outer = node.child_by_field_name("name"), node.child_by_field_name("object"), node.parent
        if name is None or target is None or read.fullmatch(data[name.start_byte : node.end_byte].decode("utf-8")) is None:
            continue
        chained = outer.child_by_field_name("name") if outer is not None and outer.type == "member_call_expression" else None
        if entry.search(_text(target, data)) or (chained is not None and mocked.fullmatch(_text(chained, data))):
            while outer is not None and outer.type in ("member_call_expression", "scoped_call_expression"):
                node, outer = outer, outer.parent
            left[node.start_byte] = " ".join(_text(node, data).split())
    return list(left.values())


def _pennant_removed_only(
    statements: list[Node], data: bytes, patterns: list[tuple[str, re.Pattern[str]]], treatment: bool
) -> list[Node]:
    """The writes of each test or hook that sets the removed value: where only
    the kept one is set, the line stays."""
    removed = "false" if treatment else "true"

    def holder(statement: Node) -> int:
        return (_pennant_holder(statement, data) or statement).id

    holders = {holder(s) for s in statements if _recognise(_text(s, data), patterns)[1] == removed}
    return [s for s in statements if holder(s) in holders]


def _ruby_emptied_hooks(lines: list[tuple[Node, str]], data: bytes) -> list[tuple[Node, str]]:
    """``lines``, with the statements of a hook that loses them all
    replaced by the hook, which would otherwise stand empty or be cut in half
    on its own line."""
    bodies: dict[int, tuple[Node, list[tuple[Node, str]]]] = {}
    for line in lines:
        bodies.setdefault(line[0].parent.id, (line[0].parent, []))[1].append(line)
    found: list[tuple[Node, str]] = []
    for body, gone in bodies.values():
        hook = body.parent.parent if body.parent is not None else None
        statements = [c for c in body.named_children if c.type != "comment"]
        if (
            hook is not None
            and hook.type == "call"
            and _ruby_callee(hook, data) in ("before", "after", "setup", "teardown")
            and len(statements) == len(gone)
        ):
            found.append((hook, gone[0][1]))
        else:
            found += gone
    return found


def _bool_function(node: Node | None) -> str | None:
    """``"true"``/``"false"`` for ``() => <bool>``, ``jest.fn(() => <bool>)`` or
    ``vi.fn(() => <bool>)``; ``None`` for anything else."""
    if node is not None and node.type == "call_expression":
        inner = ts_arguments(node)
        if ts_callee(node) not in ("jest.fn", "vi.fn") or len(inner) != 1:
            return None
        node = inner[0]
    if node is None or node.type != "arrow_function" or any(c.type == "async" for c in node.children):
        return None
    parameters = node.child_by_field_name("parameters")
    if parameters is None or [c for c in parameters.named_children if c.type != "comment"]:
        return None
    body = node.child_by_field_name("body")
    return body.type if body is not None and body.type in ("true", "false") else None


def _run_span(first: Node, last: Node, data: bytes) -> tuple[int, int] | None:
    """A run of adjacent object entries with the comma that parts it from a
    neighbour: the one after it, plus the spaces before the next token on the
    same line; or, with none after, the one before it. ``None`` when a comment
    sits between the run and that comma, which a cut would strand."""
    after = last.next_sibling
    while after is not None and after.type == "comment":
        after = after.next_sibling
    if after is not None and after.type == ",":
        if last.next_sibling.id != after.id:
            return None
        end = after.end_byte
        while data[end : end + 1] in (b" ", b"\t"):
            end += 1
        return first.start_byte, end
    before = first.prev_sibling
    while before is not None and before.type == "comment":
        before = before.prev_sibling
    if before is not None and before.type == ",":
        if first.prev_sibling.id != before.id:
            return None
        return before.start_byte, last.end_byte
    return first.start_byte, last.end_byte


def _ts_factory(
    statement: Node, data: bytes, modules: Mapping[str, frozenset[str]], treatment: bool
) -> list[tuple[int, int, Removal]] | None:
    """A top-level module mock of a wrapper's own module, decided.

    ``None`` when the statement is not one (or names no wrapper). Otherwise
    the spans to delete: the whole call when, with the wrapper's entries gone,
    nothing but ``...jest.requireActual(<same module>)`` would be left; else
    just those entries. An empty list leaves the statement alone. That happens
    when the factory cannot be read, or an entry is not ``() => <bool>``, or it
    returns the removed value: the stub then stays, and the wrapper is refused.
    """
    call = None
    if statement.type == "expression_statement" and statement.named_children:
        call = statement.named_children[0]
    if call is None or call.type != "call_expression" or ts_callee(call) not in TS_MODULE_MOCKS:
        return None
    args = ts_arguments(call)
    specifier = ts_module_specifier(args[0]) if args else None
    names = {name for name, specifiers in modules.items() if specifier in specifiers}
    if not names:
        return None
    found = ts_factory_object(call)
    if found is None:
        return []
    entries = [c for c in found.named_children if c.type != "comment"]
    ours = [e for e in entries if ts_entry_name(e) in names]
    if not ours:
        return None
    values = {_bool_function(e.child_by_field_name("value")) if e.type == "pair" else None for e in ours}
    if values != {"true" if treatment else "false"}:
        return []
    ids = {e.id for e in ours}
    if all(ts_actual_spread(e, specifier) for e in entries if e.id not in ids):
        return [(statement.start_byte, statement.end_byte, Removal(STUB, " ".join(_text(statement, data).split())))]
    runs: list[list[Node]] = []
    for index, entry in enumerate(entries):
        if entry.id not in ids:
            continue
        if runs and index > 0 and entries[index - 1].id == runs[-1][-1].id:
            runs[-1].append(entry)
        else:
            runs.append([entry])
    spans = []
    for run in runs:
        span = _run_span(run[0], run[-1], data)
        if span is None:
            return []
        text = data[run[0].start_byte : run[-1].end_byte].decode("utf-8")
        spans.append((*span, Removal(STUB, " ".join(text.split()))))
    return spans


def _module_mock_of(statement: Node) -> Node | None:
    """The ``jest.mock``/``vi.mock`` call a top-level statement is."""
    if statement.type != "expression_statement" or not statement.named_children:
        return None
    call = statement.named_children[0]
    return call if call.type == "call_expression" and ts_callee(call) in TS_MODULE_MOCKS else None


def _cut_entries(entries: list[Node], gone: set[int], data: bytes) -> list[tuple[int, int, Removal]] | None:
    """The spans cutting the entries whose ids are in ``gone``, adjacent ones
    as one run; ``None`` when a comment between an entry and its comma makes
    a cut undecidable."""
    runs: list[list[Node]] = []
    for index, entry in enumerate(entries):
        if entry.id not in gone:
            continue
        if runs and index > 0 and entries[index - 1].id == runs[-1][-1].id:
            runs[-1].append(entry)
        else:
            runs.append([entry])
    spans = []
    for run in runs:
        span = _run_span(run[0], run[-1], data)
        if span is None:
            return None
        text = data[run[0].start_byte : run[-1].end_byte].decode("utf-8")
        spans.append((*span, Removal(STUB, " ".join(text.split()))))
    return spans


def _reference_text(entry: Node) -> str | None:
    """What an object entry hands on as a plain reference: ``k: a.b`` or
    ``k: b`` gives ``a.b`` / ``b``, and the shorthand ``k`` gives ``k``."""
    if entry.type == "shorthand_property_identifier":
        return _text_of(entry)
    value = entry.child_by_field_name("value") if entry.type == "pair" else None
    if value is None or value.type not in ("identifier", "member_expression"):
        return None
    parts = _text_of(value)
    return None if "(" in parts or "?" in parts else "".join(parts.split())


def _text_of(node: Node) -> str:
    return node.text.decode("utf-8", "replace")


def _ts_getter_mock(
    statement: Node, data: bytes, getters: Mapping[str, frozenset[tuple[str, str]]]
) -> tuple[list[tuple[int, int, Removal]], dict[str, set[str]]] | None:
    """A top-level module mock replacing a getter of a factory member's
    object (``getFlags: () => ({ isX: mocks.isX })``): the spans cutting each
    wrapper's entry from the object the getter returns, and the references
    those entries handed on, per wrapper name.

    ``None`` when the statement is not such a mock. Otherwise the pair is
    empty when a factory cannot be read, or an entry of a wrapper is not a
    plain reference (``isX: vi.fn().mockResolvedValue(true)``): the entry
    stays, and the wrapper is refused."""
    call = _module_mock_of(statement)
    if call is None:
        return None
    args = ts_arguments(call)
    specifier = ts_module_specifier(args[0]) if args else None
    mine = {name: {g for s, g in pairs if s == specifier} for name, pairs in getters.items()}
    mine = {name: found for name, found in mine.items() if found}
    if not mine:
        return None
    found = ts_factory_object(call)
    if found is None:
        return [], {}
    spans: list[tuple[int, int, Removal]] = []
    refs: dict[str, set[str]] = {}
    for entry in [c for c in found.named_children if c.type != "comment"]:
        key = ts_entry_name(entry)
        wanted = {name for name, getter in mine.items() if key in getter}
        if not wanted:
            continue
        function = entry.child_by_field_name("value") if entry.type == "pair" else entry
        inner = ts_function_object(function) if function is not None else None
        if inner is None:
            return [], {}
        members = [c for c in inner.named_children if c.type != "comment"]
        ours = [m for m in members if ts_entry_name(m) in wanted]
        for member in ours:
            ref = _reference_text(member)
            if ref is None:
                return [], {}
            refs.setdefault(ts_entry_name(member) or "", set()).add(ref)
        if len(ours) == len(members) and not any(c.type == "comment" for c in inner.named_children):
            # Nothing else is left in the object: empty it, `({})`.
            text = " ".join(data[inner.start_byte + 1 : inner.end_byte - 1].decode("utf-8").split())
            spans.append((inner.start_byte + 1, inner.end_byte - 1, Removal(STUB, text)))
            continue
        cut = _cut_entries(members, {m.id for m in ours}, data)
        if cut is None:
            return [], {}
        spans += cut
    return spans, refs


def _ts_hoisted(
    statement: Node, data: bytes, refs: Mapping[str, set[str]]
) -> list[tuple[int, int, Removal]] | None:
    """A top-level ``const mocks = vi.hoisted(() => ({ isX: vi.fn(), ... }))``
    holding the references of :func:`_ts_getter_mock`: the spans cutting each
    ``name: vi.fn()`` entry. ``None`` when the statement is not one or an
    entry is anything but a bare ``vi.fn()`` (the statement then stays a
    line of the double that nothing resolves)."""
    if statement.type != "lexical_declaration":
        return None
    spans: list[tuple[int, int, Removal]] = []
    touched = False
    for declarator in [c for c in statement.named_children if c.type == "variable_declarator"]:
        holder = declarator.child_by_field_name("name")
        value = declarator.child_by_field_name("value")
        if holder is None or holder.type != "identifier" or value is None or value.type != "call_expression":
            continue
        if ts_callee(value) not in ("vi.hoisted", "jest.hoisted"):
            continue
        arguments = ts_arguments(value)
        found = ts_function_object(arguments[0]) if len(arguments) == 1 else None
        if found is None:
            continue
        entries = [c for c in found.named_children if c.type != "comment"]
        gone: set[int] = set()
        for entry in entries:
            key = ts_entry_name(entry)
            if not key or f"{_text_of(holder)}.{key}" not in {r for found in refs.values() for r in found}:
                continue
            made = entry.child_by_field_name("value") if entry.type == "pair" else None
            if made is None or made.type != "call_expression" or ts_callee(made) not in ("vi.fn", "jest.fn") or ts_arguments(made):
                return None
            gone.add(entry.id)
        if not gone:
            continue
        if len(gone) == len(entries):
            return None
        cut = _cut_entries(entries, gone, data)
        if cut is None:
            return None
        spans += cut
        touched = True
    return spans if touched else None


def _resolve_ts_wrappers(
    source: str, language: str, treatment: bool, wrapper: WrapperStub, targets: Mapping[str, StubTargets]
) -> tuple[str, list[Removal]]:
    """:func:`resolve` for TypeScript and JavaScript keyless wrappers.

    A statement is a line of a double when it mentions a wrapper and either
    uses a mocking word or spells the wrapper other than as a call (a spy's
    string, a mock's member). A real call in a test, ``expect(f(u))``, is
    left to the fold. The decisions are :func:`_apply`'s, as for the SDK.
    """
    names = [n for n in wrapper.names if n in targets]
    if not names and not wrapper.siblings:
        return source, []
    profile = _PROFILES[language]
    data = source.encode("utf-8")
    if not names:
        # Only the wrapper's own unit tests, which go whole.
        root = profile.parse(source, language)
        return _apply(
            source, language, profile, root, data, [], [], treatment, wrapper=wrapper, siblings=wrapper.siblings
        )
    words = _alternation(names)
    word = re.compile(rf"(?<![\w$])(?:{words})(?![\w$])")
    if not word.search(source) and not wrapper.siblings:
        return source, []
    call = re.compile(rf"(?<![\w$])(?:{words})\s*\(")

    def describes(text: str) -> bool:
        mentions = len(word.findall(text))
        return mentions > 0 and (bool(_TS_DOUBLE.search(text)) or mentions > len(call.findall(text)))

    root = profile.parse(source, language)
    statements = _statements(root, data, replace(_TS, blocks=_TS_WRAPPER_BLOCKS), describes)
    patterns = [
        (kind, re.compile(pattern))
        for name in names
        if targets[name].receivers
        for kind, pattern in _ts_wrapper_patterns(
            re.escape(name),
            "|".join(_spelled(r) for r in sorted(targets[name].receivers, key=len, reverse=True)),
            targets[name].resolved,
        )
    ]
    modules = {name: targets[name].modules for name in names if targets[name].modules}
    getters = {name: targets[name].getters for name in names if targets[name].getters}
    factories: list[tuple[int, int, Removal]] = []
    claimed: list[Node] = []
    references: dict[str, set[str]] = {}
    for statement in statements:
        if statement.parent is None or statement.parent.type != "program":
            continue
        decided = _ts_factory(statement, data, modules, treatment)
        if decided is not None:
            claimed.append(statement)
            factories += decided
            continue
        taken = _ts_getter_mock(statement, data, getters) if getters else None
        if taken is not None:
            claimed.append(statement)
            factories += taken[0]
            for name, found in taken[1].items():
                references.setdefault(name, set()).update(found)
    # The references a getter's mock handed on, stubbed by name. Their
    # declaration is cut too, or the statement stays a line of the double.
    spelled_refs = ""
    if references:
        spelled_refs = "|".join(
            _spelled(r) for r in sorted({r for found in references.values() for r in found}, key=len, reverse=True)
        )
        by_ref = re.compile(rf"(?<![\w$.])(?:{spelled_refs})(?![\w$])")
        # A reference need not carry the member's name (`mockIsTools`): every
        # statement spelling one is a line of the double as well.
        statements = _statements(
            root, data, replace(_TS, blocks=_TS_WRAPPER_BLOCKS), lambda text: describes(text) or bool(by_ref.search(text))
        )
        for statement in root.named_children:
            if any(statement.id == c.id for c in claimed):
                continue
            cut = _ts_hoisted(statement, data, references)
            if cut is not None:
                claimed.append(statement)
                factories += cut
        statements = [
            s for s in statements
            if not any(c.start_byte <= s.start_byte and s.end_byte <= c.end_byte for c in claimed)
        ]
        patterns += [
            (kind, re.compile(pattern))
            for name, found in references.items()
            if name in targets
            for kind, pattern in _ts_ref_patterns(
                "|".join(_spelled(r) for r in sorted(found, key=len, reverse=True)), targets[name].resolved
            )
        ]
    # A factory's own lines (a `return {...}` in its body) are the factory's.
    statements = [
        s for s in statements
        if not any(c.start_byte <= s.start_byte and s.end_byte <= c.end_byte for c in claimed)
    ]
    resolved, removed = _apply(
        source, language, profile, root, data, statements, patterns, treatment, factories,
        wrapper=wrapper, siblings=wrapper.siblings,
    )
    if spelled_refs and removed:
        # The entry is cut, so nothing may still use the reference it handed
        # the wrapper: bar its bare `const r = vi.fn()`, every spelling that
        # is left is a stub or check this pass could not decide. Edit nothing.
        left = re.sub(
            rf"(?m)^[ \t]*(?:const|let|var)\s+(?:{spelled_refs})\s*(?::[^=\n]+)?=\s*(?:vi|jest)\s*\.\s*fn\(\s*\)\s*;?",
            "",
            resolved,
        )
        if re.search(rf"(?<![\w$.])(?:{spelled_refs})(?![\w$])", left):
            return source, []
    return resolved, removed


def _go_patterns(read: str, key: str) -> list[tuple[str, str]]:
    return _go_call_patterns(rf"(?:{read})\(\s*{key}")


#: One Go call argument: no comma outside its own brackets.
_GO_ARGUMENT = rf"(?:[^(),]|\({_BALANCED}\))+"
#: The repetition calls a gomock or mockery expectation takes around its `Return`.
_GO_EXPECTATION_CALLS = r"(?:\s*\.\s*(?:Times|MinTimes|MaxTimes|AnyTimes|Maybe|Once|Twice)\(\s*\d*\s*\))*"
#: A stub's value: a literal, or a field of a table-driven test's row (:mod:`flag_cleanup.go_table_stubs`).
_GO_VALUE = r"(?:(?P<value>true|false)|(?P<row>[A-Za-z_]\w*)\s*\.\s*(?P<field>[A-Za-z_]\w*))"


def _testify_stub(statement: Node, source: str, checkout: tuple[str, str] | None) -> bool:
    """Whether every testify-shaped ``On`` call in ``statement`` is made on a testify mock
    (:func:`flag_cleanup.go_testify.is_mock`)."""
    from flag_cleanup import go_testify

    if checkout is None:
        return False
    calls = [n for n in _walk(statement) if go_testify.method_call(n) is not None]
    return bool(calls) and all(
        go_testify.is_mock(go_testify.method_call(c)[0], checkout[1], source, checkout[0]) for c in calls
    )


def _go_read_call(accessors: tuple[str, ...], key: str, on: bool = False) -> str:
    """The read names, each opened up to the key at the position the rules read it
    there (:func:`flag_cleanup.go_handle_reads.readers_of`): ``IsEnabled(ctx, KEY``.
    With ``on``, testify's spelling of the same call: ``On("IsEnabled", ctx, KEY``."""
    from flag_cleanup import go_handle_reads  # it imports this module

    branches = []
    for at, names in go_handle_reads.readers_of(accessors).items():
        alternation = "|".join(re.escape(n) for n in sorted(names, key=len, reverse=True))
        leading = rf"(?:{_GO_ARGUMENT},\s*){{{at}}}" if at else ""
        opened = rf'On\(\s*"(?:{alternation})"\s*,\s*' if on else rf"(?:{alternation})\(\s*"
        branches.append(rf"{opened}{leading}{key}")
    return "(?:" + "|".join(branches) + ")"


def _go_call_patterns(call: str, on: str | None = None) -> list[tuple[str, str]]:
    value = rf"{_GO_EXPECTATION_CALLS}\s*\.\s*Return\(\s*{_GO_VALUE}\s*\){_GO_EXPECTATION_CALLS}"
    found = [(STUB, rf"{_MOCK}\s*\.\s*EXPECT\(\s*\)\s*\.\s*{call}{_TAIL}{value}")]
    if on is not None:
        # testify: `m.On("IsEnabled", ctx, KEY).Return(v)`, the method named in a string.
        found.append((STUB, rf"(?P<on>){_MOCK}\s*\.\s*{on}{_TAIL}{value}"))
    return found


#: A C# receiver chain, which may hold a generic call:
#: ``sutProvider.GetDependency<IFeatures>().``.
_CSHARP_CHAIN = r"(?:[\w$!?]+(?:<[\w.,\s<>\[\]?]*>)?(?:\(\s*\))?\s*\.\s*)+"
#: FakeItEasy's ``A.CallTo(() => fake.`` up to the read: the specification is
#: an expression tree over a captured fake.
_FAKEITEASY_CALL = r"\bA\s*\.\s*CallTo\(\s*\(\s*\)\s*=>\s*(?:this\s*\.\s*)?[\w]+\s*\.\s*"


def _csharp_patterns(read: str, key: str) -> list[tuple[str, str]]:
    # Moq: the read's receiver must be the lambda's own parameter, as in the
    # seed rules' expression-tree guard. Checked by `_same_parameter` below.
    lam = (
        r"(?:\(\s*(?:[\w<>.?\[\], ]+\s+)?(?P<parameter>\w+)\s*\)|(?P<bare>\w+))\s*=>\s*"
        rf"(?P<receiver>\w+)\s*\.\s*(?:{read})\(\s*{key}{_TAIL}"
    )
    return [
        # `.Verifiable()` marks the setup for a later `Verify()`: it goes with the
        # setup, the call it expects being the read the fold removes. The value
        # may be a helper's `bool` parameter, which each call of the helper
        # decides (:mod:`flag_cleanup.cs_param_pins`).
        (
            STUB,
            rf"{_MOCK}\s*\.\s*Setup\(\s*{lam}\s*\)\s*\.\s*" + _cs_returns("Returns(?:Async)?", _VALUE)
            + rf"(?:\s*\.\s*Verifiable\(\s*{_BALANCED}\))?",
        ),
        (VERIFICATION, rf"{_MOCK}\s*\.\s*Verify\(\s*{lam}\s*(?:,{_BALANCED})?\)"),
        # NSubstitute, which takes the real call.
        (
            STUB,
            rf"{_CSHARP_CHAIN}(?:{read})\(\s*{key}{_TAIL}\s*\.\s*" + _cs_returns("Returns(?:ForAnyArgs)?", _VALUE),
        ),
        (
            VERIFICATION,
            rf"(?:_\s*=\s*)?{_CSHARP_CHAIN}(?:Received\(\s*\d*\s*\)|DidNotReceive\(\s*\))\s*\.\s*"
            rf"(?:{read})\(\s*{key}{_TAIL}",
        ),
        # FakeItEasy, whose call specification captures the fake: no lambda
        # parameter to anchor on, so it is keyed on `A.CallTo` by name.
        (STUB, rf"{_FAKEITEASY_CALL}(?:{read})\(\s*{key}{_TAIL}\s*\)\s*\.\s*" + _cs_returns("Returns", _BOOL)),
        (
            VERIFICATION,
            rf"{_FAKEITEASY_CALL}(?:{read})\(\s*{key}{_TAIL}\s*\)\s*\.\s*"
            rf"(?:MustHaveHappened\w*|MustNotHaveHappened)\(\s*{_BALANCED}\)",
        ),
    ]


def cs_matched_key(key: str) -> str:
    """``key`` (a regex of the key's spellings) widened to the argument
    matchers that accept only it: Moq ``It.Is<string>(k => k == K)``,
    NSubstitute ``Arg.Is(K)`` / ``Arg.Is<string>(k => k == K)``, FakeItEasy
    ``A<string>.That.IsEqualTo(K)`` / ``.Matches(k => k == K)``. Each names
    the key as surely as the key itself does."""
    def lam(group: str) -> str:
        return (
            rf"\(\s*(?P<{group}>\w+)\s*=>\s*(?:(?P={group})\s*==\s*(?:{key})|(?:{key})\s*==\s*(?P={group}))\s*\)"
        )

    string = r"(?:<\s*string\s*>)?"
    return (
        rf"(?:{key}"
        rf"|It\s*\.\s*Is{string}\s*{lam('cs_moq')}"
        rf"|Arg\s*\.\s*(?:Compat\s*\.\s*)?Is{string}\s*(?:{lam('cs_nsub')}|\(\s*(?:{key})\s*\))"
        rf"|A\s*<\s*string\s*>\s*\.\s*That\s*\.\s*(?:IsEqualTo\s*\(\s*(?:{key})\s*\)|Matches\s*{lam('cs_fie')}))"
    )


#: An argument matcher of a mocking library, where a stub names its key.
_CS_MATCHER = r"(?:It\s*\.|Arg\s*\.|A\s*<)"


def _checkout_key_names(repo_dir: str, flag_key: str) -> frozenset[str]:
    """The names of every string constant of the checkout whose value is
    ``flag_key``, owners unchecked: what a matcher may spell the key by."""
    from flag_cleanup import source_index

    memo = source_index.run_memo("mock_stubs.checkout_key_names")
    key = (source_index.checkout_root(repo_dir), flag_key)
    if memo is not None and key in memo:
        return memo[key]
    names: set[str] = set()
    needle = f'"{flag_key}"'
    for file in source_index.files(repo_dir, (".cs",), with_ignored=True):
        try:
            text = Path(file.path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if needle not in text:
            continue
        root = _PROFILES["csharp"].parse(text, "csharp")
        names.update(k.name for k in key_const.key_consts(root, text.encode("utf-8"), "csharp", flag_key))
    result = frozenset(names)
    if memo is not None:
        memo[key] = result
    return result


def csharp_specifications_left(
    source: str,
    flag_key: str,
    accessors: tuple[str, ...],
    key_texts: frozenset[str] = frozenset(),
    names: frozenset[str] = frozenset(),
) -> list[str]:
    """Where ``source`` still describes the flag read to a mocking library in a
    shape the removal cannot fold safely, as ``line N: <what>`` strings. One
    this pass did not resolve refuses the flag.

    * ``A.CallTo(() => fake.IsEnabled(key))`` is an expression tree over a
      captured fake, so the seed rules' lambda-parameter guard does not see it,
      and folding it writes ``A.CallTo(() => true)``: it compiles, and the test
      fails when it runs.
    * A stub whose key sits inside an argument matcher (``It.Is<string>(k =>
      k == Keys.X)``) is no read the fold reaches, and left, its test runs the
      branch the removal deletes. ``names`` are the checkout's constants of
      the key (:func:`_checkout_key_names`), matched with any owner."""
    if "CallTo" not in source and not re.search(rf"\b{_CS_MATCHER}", source):
        return []
    reads = _reads("csharp", accessors, source)
    data = source.encode("utf-8")
    root = _PROFILES["csharp"].parse(source, "csharp")
    consts = [k.name for k in key_const.key_consts(root, data, "csharp", flag_key)]
    key = _key(flag_key, [*consts, *key_texts])
    found: list[str] = []
    if "CallTo" in source:
        pattern = re.compile(
            rf"\bCallTo\s*\(\s*\(\s*\)\s*=>\s*{_MOCK}\s*\.\s*(?:{reads})\s*\(\s*(?:{cs_matched_key(key)})"
        )
        found += [
            f"line {source.count(chr(10), 0, match.start()) + 1}: a FakeItEasy call specification of the read"
            for match in pattern.finditer(source)
        ]
    spelled = key + (rf"|(?<![\w.])(?:[A-Za-z_]\w*\s*\.\s*)*(?:{'|'.join(re.escape(n) for n in sorted(names))})(?!\w)" if names else "")
    matcher = re.compile(
        rf"\b(?:{reads})\s*\(\s*{_CS_MATCHER}(?:[^;]*?)(?:{spelled})"
    )
    for match in matcher.finditer(source):
        line = f"line {source.count(chr(10), 0, match.start()) + 1}: an argument matcher of the read names the key"
        if line not in found and not any(f.split(":")[0] == line.split(":")[0] for f in found):
            found.append(line)
    return found


def _same_parameter(match: re.Match[str]) -> bool:
    if "receiver" not in match.re.groupindex:
        return True
    parameter = match.group("parameter") or match.group("bare")
    return parameter == match.group("receiver")


_TS = _Profile(
    blocks=frozenset({"statement_block"}),
    patterns=_ts_patterns,
    test_name=_ts_test,
    parse=ts_syntax._parse,
    reads=_TS_FLAG_READ_CALLEES,
)

_PROFILES: dict[str, _Profile] = {
    "java": _Profile(
        frozenset({"block"}), _java_patterns, _java_test, syntax._parse, _JAVA_FLAG_READ_CALLEES
    ),
    "kt": _Profile(
        frozenset({"block", "statements"}),
        _kotlin_patterns,
        _kotlin_test,
        syntax._parse,
        _KOTLIN_FLAG_READ_CALLEES,
        frozenset({"lambda_literal"}),
    ),
    "dart": _Profile(
        frozenset({"block"}), _dart_patterns, _dart_test, syntax._parse, _DART_FLAG_READ_CALLEES
    ),
    "go": _Profile(
        frozenset({"statement_list", "block"}),
        _go_patterns,
        _go_test,
        syntax._parse,
        _GO_FLAG_READ_CALLEES,
    ),
    "csharp": _Profile(
        frozenset({"block"}),
        _csharp_patterns,
        _csharp_test,
        syntax._parse,
        # Only the synchronous read: the awaited one is the only form folded,
        # and an expression tree cannot hold an `await`, so a stub of it cannot
        # tell which form production uses.
        _CSHARP_FLAG_READ_CALLEES - {"GetBooleanValueAsync"},
    ),
    "ts": _TS,
    "tsx": _TS,
    "js": _TS,
    # A Ruby test stubs an SDK read as `receive(:bool_variation)`, never as a
    # call, so only a keyless wrapper's stubs are recognised here.
    "ruby": _Profile(
        frozenset({"body_statement", "block_body", "program"}),
        lambda read, key: [],
        _ruby_test,
        syntax._parse,
        _RUBY_FLAG_READ_CALLEES,
    ),
    "php": _Profile(
        frozenset({"compound_statement"}),
        lambda read, key: [],
        _php_test,
        syntax._parse,
        _PHP_FLAG_READ_CALLEES,
    ),
    # A Python patch is a decorator, not a statement: python_patches.
    "python": _Profile(
        frozenset({"block", "module"}),
        lambda read, key: [],
        lambda node, data: None,
        syntax._parse,
        _PYTHON_FLAG_READ_CALLEES,
    ),
}


def covers(language: str) -> bool:
    return language in _PROFILES


def _reads(language: str, accessors: tuple[str, ...], source: str) -> str:
    """The read callees of ``source``, as a regex alternation.

    Per FILE, because Kotlin's OpenFeature read is: ``getBooleanValue`` is a
    read only in a file importing ``dev.openfeature``, exactly as the sentinel
    pre-pass decides it (:func:`kotlin_sentinel.imports_openfeature`), unless
    it is a configured accessor. This pass runs BEFORE that pre-pass, so a stub
    it counted in an import-less file was deleted there, and the pre-pass found
    nothing left to refuse. Left alone, the stub still holds the same-key call,
    which the pre-pass then refuses with the file named. The callee SET stays
    the pre-pass's own object; only its use is gated.
    """
    names = _PROFILES[language].reads | (
        # A Go accessor may be spelled with its key's position (`IsEnabled[1]`).
        {rule_synthesis.plain_name(a) for a in accessors} if language == "go" else set(accessors)
    )
    of = kotlin_sentinel.OPENFEATURE_FUNCTION_NAME
    if (
        language == "kt"
        and of not in accessors
        and of in source
        and not kotlin_sentinel.imports_openfeature(
            kotlin_sentinel._parser().parse(source.encode("utf-8")).root_node
        )
    ):
        names = names - {of}
    ordered = sorted(names, key=len, reverse=True)
    return "|".join(re.escape(name) for name in ordered)


def _key(
    flag_key: str, consts: Iterable[str], jvm_source: tuple[str, str] | None = None, mockk_scope: bool = False
) -> str:
    """The key as a stub can spell it: quoted, a hoisted constant, or inside an
    equality matcher (``eq("k")``, ``gomock.Eq("k")``).

    ``jvm_source`` is ``(source, language)`` for Java and Kotlin, where ``eq``
    is a matcher only when it provably is the library's (:mod:`jvm_matchers`):
    a file's own ``eq`` is not the key's carrier."""
    spellings = [re.escape(f'"{flag_key}"'), re.escape(f"'{flag_key}'"), re.escape(f"`{flag_key}`")]
    # `(?!\w)`, not `\b`: `nameof(Flags.X)` ends in a bracket.
    spellings += [rf"\b{re.escape(name)}(?!\w)" for name in consts]
    literal = "|".join(spellings)
    if jvm_source is not None:
        matcher = jvm_matchers.eq_alternation(*jvm_source, mockk_scope=mockk_scope)
        return rf"(?:{matcher}\(\s*(?:{literal})\s*\)|(?:{literal}))"
    return rf"(?:(?:[\w$]+\.)*(?:eq|Eq)\(\s*(?:{literal})\s*\)|(?:{literal}))"


@dataclass
class _Unit:
    """The statements describing the read inside one test, or one statement
    outside any test."""

    test: Node | None
    name: str | None
    stubs: list[tuple[Node, bool]] = field(default_factory=list)
    verifications: list[Node] = field(default_factory=list)
    unprovable: bool = False
    #: Names a wrapper that stays (:attr:`WrapperStub.kept`): left whole.
    kept: bool = False
    #: C#: the values the test's fakes are built with (:attr:`WrapperStub.sibling_owners`).
    constructions: list[bool] = field(default_factory=list)
    #: C#: each of those constructions, with its value.
    built: list[tuple[Node, bool]] = field(default_factory=list)
    #: C#: the stubs among :attr:`stubs` that write a fake's knob.
    knob_writes: list[Node] = field(default_factory=list)
    #: C#: a fake whose value decides the test can be reached by code that may
    #: set its knob unseen (:func:`_escapes`), so the test cannot be decided
    #: by the removed value: neither deleted nor cut into phases.
    escapes: bool = False


#: A fake built in a shape nothing here reads.
_UNREADABLE = object()
#: A construction of anything but a test fake of this run.
_NOT_A_FAKE = object()


#: Where a name is captured: code that runs at a time the test does not choose.
_CAPTURING = frozenset({"lambda_expression", "anonymous_method_expression", "local_function_statement"})


def _knob_receivers_written(statement: Node, data: bytes, knobs: frozenset[str]) -> list[tuple[str, bool]]:
    """``(receiver, through this)`` for each knob ``statement`` writes: ``r``
    in ``r.Knob = …`` (``False``) or ``this.r.Knob = …`` (``True``); a longer
    chain (``host.Fake.Knob``) as written."""
    found: list[tuple[str, bool]] = []
    for node in _walk(statement):
        if node.type != "assignment_expression":
            continue
        left = node.child_by_field_name("left")
        if left is None or left.type != "member_access_expression":
            continue
        member = left.child_by_field_name("name")
        if member is None or _text(member, data) not in knobs:
            continue
        receiver = left.child_by_field_name("expression")
        via_this = False
        if receiver is not None and receiver.type == "member_access_expression":
            inner = receiver.child_by_field_name("expression")
            if inner is not None and inner.type in ("this", "this_expression"):
                receiver, via_this = receiver.child_by_field_name("name"), True
        found.append((_text(receiver, data) if receiver is not None else "", via_this))
    return found


def _built_type(creation: Node | None, data: bytes) -> str | None:
    """The simple name of the type ``creation`` builds: written, or for a
    target-typed ``new(…)`` the type its context declares (an arrow body or
    ``return`` of a method that is not ``async``, an explicitly typed
    declaration). ``None`` for anything else, and for a name a ``using``
    alias of the file defines, which may stand for any type."""
    if creation is None:
        return None
    if creation.type == "object_creation_expression":
        built = creation.child_by_field_name("type")
        name = re.split(r"[.:<]", _text(built, data))[-1].strip() if built is not None else None
    elif creation.type == "implicit_object_creation_expression":
        from flag_cleanup import ctor_param_csharp

        parent = creation.parent
        if parent is None or parent.type == "initializer_expression":
            return None  # a collection element: the repository may declare the collection
        name = ctor_param_csharp._target_name(creation, "")
    else:
        return None
    if name is None:
        return None
    root = creation
    while root.parent is not None:
        root = root.parent
    for node in _walk(root):
        if node.type == "using_directive":
            alias = node.child_by_field_name("name")
            if alias is not None and _text(alias, data).removeprefix("@") == name:
                return None
    return name


def _built_escapes(
    node: Node, test: Node, data: bytes, knobs: frozenset[str], profile: _Profile, test_types: frozenset[str]
) -> bool:
    """Whether a fake constructed at ``node`` inside ``test`` can be reached by
    code that may set its knob: bound to a name that :func:`_escapes`, or
    handed to anything but an object of a type no test project declares."""
    holder = node.parent
    if holder is not None and holder.type == "variable_declarator":
        name = holder.child_by_field_name("name")
        return name is None or _escapes(_text(name, data), False, node, test, data, knobs, profile, test_types)
    if holder is not None and holder.type == "assignment_expression" and _same(holder.child_by_field_name("right"), node):
        left = holder.child_by_field_name("left")
        if left is not None and left.type == "identifier":
            return _escapes(_text(left, data), False, node, test, data, knobs, profile, test_types)
    if holder is not None and holder.type == "argument":
        return not _into_code_under_test(holder, data, test_types)
    return True


def _into_code_under_test(argument: Node, data: bytes, test_types: frozenset[str]) -> bool:
    """Whether ``argument`` is passed, by value, to the construction of a type
    no test project declares: the code under test, which can only see the
    fake through its interface."""
    if any(not c.is_named and _text(c, data) in ("ref", "out", "in") for c in argument.children):
        return False
    creation = argument.parent.parent if argument.parent is not None else None
    built = _built_type(creation, data)
    return built is not None and built not in test_types


def _same(a: Node | None, b: Node) -> bool:
    return a is not None and a.start_byte == b.start_byte and a.end_byte == b.end_byte


def _escapes(
    name: str,
    via_this: bool,
    at: Node,
    test: Node,
    data: bytes,
    knobs: frozenset[str],
    profile: _Profile,
    test_types: frozenset[str],
) -> bool:
    """Whether the fake bound to ``name`` -- a local of ``test``, or a private
    field of its class (always, when reached ``via_this``) -- may have its
    knob set by code the test-double pass does not judge.

    A use is harmless when it writes the knob inside the test (each write is
    judged there) or in the class's instance constructor (it runs before the
    test body), reads the knob, or hands the fake by value to the
    construction of a type no test project declares (the code under test
    sees it only through its interface). Anything else escapes: any other
    member (a method, an extension method, a property that may return the
    fake), an argument to a call or to a test type's constructor, a capture
    by a lambda or local function, being assigned, aliased or returned. For
    a field, so does handing ``this`` anywhere, which reaches every field. A
    name bound any other way (a parameter, a property, a field that is not
    private, a static field, a field of a partial class) escapes too.

    Another test of the class is not looked at unless this one calls it: it
    never runs inside this one (a fresh instance each under xUnit, before or
    after it under a runner that shares one)."""
    scope = _binding_scope(name, via_this, test, data)
    if scope is None:
        return True
    root, declared = scope
    field = root.id != test.id
    called = {
        _text(fn, data)
        for node in _walk(test)
        if node.type == "invocation_expression"
        and (fn := node.child_by_field_name("function")) is not None
        and fn.type == "identifier"
    }
    for node in _walk(root):
        if field and node.type in ("this", "this_expression") and node.is_named:
            parent = node.parent
            if parent is None or parent.type != "member_access_expression" or not _same(
                parent.child_by_field_name("expression"), node
            ):
                return True
        if node.type != "identifier" or node.id == declared or _text(node, data) != name:
            continue
        inside = test.start_byte <= node.start_byte < test.end_byte
        if not inside:
            other, _ = _enclosing_test(node, profile, data)
            if other is not None and other.id != test.id:
                other_name = other.child_by_field_name("name")
                if other_name is None or _text(other_name, data) not in called:
                    continue
        if not _harmless_use(node, root, data, knobs, inside, test_types):
            return True
    return False


def _binding_scope(name: str, via_this: bool, test: Node, data: bytes) -> tuple[Node, int] | None:
    """``(the scope to search, the declaring identifier's id)`` for ``name``:
    the test, for one of its locals (never when reached through ``this``);
    its class, for a private, non-static field of a non-partial class;
    ``None`` otherwise."""
    if not via_this:
        for node in _walk(test):
            if node.type == "variable_declarator":
                declared = node.child_by_field_name("name")
                if declared is not None and _text(declared, data) == name:
                    return test, declared.id
    owner = test.parent
    while owner is not None and owner.type not in ("class_declaration", "struct_declaration", "record_declaration"):
        owner = owner.parent
    if owner is None or any(_text(c, data) == "partial" for c in owner.children if c.type == "modifier"):
        return None
    body = owner.child_by_field_name("body")
    for member in body.named_children if body is not None else ():
        if member.type != "field_declaration":
            continue
        words = {_text(c, data) for c in member.children if c.type == "modifier"}
        variable = next((c for c in member.named_children if c.type == "variable_declaration"), None)
        for declarator in variable.named_children if variable is not None else ():
            declared = declarator.child_by_field_name("name") if declarator.type == "variable_declarator" else None
            if declared is not None and _text(declared, data) == name:
                if words & {"public", "protected", "internal", "static"}:
                    return None
                return owner, declared.id
    return None


def _harmless_use(
    node: Node, root: Node, data: bytes, knobs: frozenset[str], inside: bool, test_types: frozenset[str]
) -> bool:
    """Whether this mention of a fake's name cannot set its knob unseen; see
    :func:`_escapes`."""
    value = node
    parent = node.parent
    if parent is not None and parent.type == "member_access_expression" and _same(parent.child_by_field_name("name"), node):
        receiver = parent.child_by_field_name("expression")
        if receiver is None or receiver.type not in ("this", "this_expression"):
            return True  # `other.name`: another object's member, not this binding
        value, parent = parent, parent.parent
    ancestor = value.parent
    in_constructor = False
    while ancestor is not None and ancestor.id != root.id:
        if ancestor.type in _CAPTURING:
            return False
        if ancestor.type == "constructor_declaration" and not any(
            _text(c, data) == "static" for c in ancestor.children if c.type == "modifier"
        ):
            in_constructor = True
        ancestor = ancestor.parent
    if parent is None:
        return False
    if parent.type == "member_access_expression" and _same(parent.child_by_field_name("expression"), value):
        member = parent.child_by_field_name("name")
        if member is None or _text(member, data) not in knobs:
            # A method, an extension method, or a member that may hand the
            # fake on (`Self => this`).
            return False
        outer = parent.parent
        written = (
            outer is not None
            and outer.type in ("assignment_expression", "prefix_unary_expression", "postfix_unary_expression")
            and (outer.type != "assignment_expression" or _same(outer.child_by_field_name("left"), parent))
        ) or (outer is not None and outer.type == "argument")
        if not written:
            return True  # a read of the knob
        # Judged as a stub in the test, or set before it by the constructor.
        return (inside or in_constructor) and (outer is None or outer.type != "argument")
    if parent.type == "argument":
        return _into_code_under_test(parent, data, test_types)
    return False


def _passed_straight_into_a_construction(node: Node) -> bool:
    """``new Svc(new Fake())``: the fake is an argument of an object
    creation and bound to no name the test could reach it by."""
    argument = node.parent
    holder = argument.parent.parent if argument is not None and argument.type == "argument" and argument.parent is not None else None
    return holder is not None and holder.type in ("object_creation_expression", "implicit_object_creation_expression")


def _construction_parameter(node: Node, owners: dict[str, tuple[str, bool]], data: bytes) -> Node | None:
    """The identifier a construction of a positional-knob fake passes as its
    one argument (``new Fake(on)``, ``new Fake(enabled: on)``), when that is
    all it passes: a helper's parameter a construction pin may make."""
    type_node = node.child_by_field_name("type")
    if type_node is None or node.child_by_field_name("initializer") is not None:
        return None
    simple = _text(type_node, data)
    if simple not in owners or not owners[simple][1]:
        return None
    arguments = node.child_by_field_name("arguments")
    passed = [a for a in arguments.named_children if a.type != "comment"] if arguments is not None else []
    if len(passed) != 1 or passed[0].type != "argument":
        return None
    label = passed[0].child_by_field_name("name")
    value = passed[0].named_children[-1] if passed[0].named_children else None
    if (label is not None and _text(label, data) != owners[simple][0]) or value is None or value.type != "identifier":
        return None
    if any(not c.is_named and _text(c, data) in ("ref", "out", "in") for c in passed[0].children):
        return None
    return value


def _construction_value(node: Node, owners: dict[str, tuple[str, bool]], data: bytes):
    """What a construction of a test fake sets its knob to: ``True``/``False``,
    ``None`` when it sets nothing (the fake keeps its default, which
    qualification proved is the kept value), :data:`_UNREADABLE` for any
    other shape; or :data:`_NOT_A_FAKE`."""
    type_node = node.child_by_field_name("type")
    if type_node is None:
        return _NOT_A_FAKE
    spelled = _text(type_node, data)
    simple = re.split(r"[.:]", spelled)[-1].split("<", 1)[0].strip()
    if simple not in owners:
        return _NOT_A_FAKE
    if spelled != simple:
        return _UNREADABLE  # qualified or generic: not the proven spelling
    knob, primary = owners[simple]
    arguments = node.child_by_field_name("arguments")
    passed = [a for a in arguments.named_children if a.type != "comment"] if arguments is not None else []
    initializer = node.child_by_field_name("initializer")
    if primary:
        if initializer is not None:
            return _UNREADABLE
        if not passed:
            return None
        if len(passed) != 1 or passed[0].type != "argument":
            return _UNREADABLE
        label = passed[0].child_by_field_name("name")
        value = passed[0].named_children[-1] if passed[0].named_children else None
        if (label is not None and _text(label, data) != knob) or value is None or value.type != "boolean_literal":
            return _UNREADABLE
        if any(not c.is_named and _text(c, data) in ("ref", "out", "in") for c in passed[0].children):
            return _UNREADABLE
        return _text(value, data) == "true"
    if passed:
        return _UNREADABLE
    if initializer is None:
        return None
    members = [c for c in initializer.named_children if c.type != "comment"]
    if len(members) != 1 or members[0].type != "assignment_expression":
        return _UNREADABLE
    left = members[0].child_by_field_name("left")
    right = members[0].child_by_field_name("right")
    operator = members[0].child_by_field_name("operator")
    if (
        left is None
        or right is None
        or left.type != "identifier"
        or _text(left, data) != knob
        or (operator is not None and _text(operator, data) != "=")
        or right.type != "boolean_literal"
    ):
        return _UNREADABLE
    return _text(right, data) == "true"


def _independent(path: str) -> bool:
    from flag_cleanup import ts_isolation

    return ts_isolation.independent(path, os.path.dirname(os.path.abspath(path)))


def resolve(
    source: str,
    language: str,
    flag_key: str,
    treatment: bool,
    accessors: tuple[str, ...] = (),
    *,
    wrapper: WrapperStub | None = None,
    receivers: frozenset[str] = frozenset(),
    knob_receivers: frozenset[str] | None = None,
    targets: Mapping[str, StubTargets] | None = None,
    checkout: tuple[str, str] | None = None,
    key_texts: frozenset[str] = frozenset(),
    removed_default: ts_tests.FlagDefault | None = None,
    receiver_types: frozenset[str] | None = None,
    receiver_root: str | None = None,
    cs_root: tuple[str, str] | None = None,
    pin_kept: bool = False,
    independent: bool = False,
    pin_keys: PinKeys | None = None,
) -> tuple[str, list[Removal]]:
    """``source`` with every decidable test-double line resolved; what went.

    With ``wrapper``, the doubles resolved are those of the named keyless
    wrappers instead of the SDK read's: on one of ``receivers`` in Java,
    Kotlin and C#, and on each name's ``targets`` in TypeScript, JavaScript,
    Ruby and Python. C# knob writes are matched on ``knob_receivers`` only, never
    on a mock's name.

    ``key_texts`` are further spellings of the key in this file: the constants
    of other files the cross-file resolution proved mean it.

    ``receiver_types`` (C#, a configured accessor's stubs): the types a stub of
    the accessor may be on (:mod:`flag_cleanup.cs_stub_receivers`); a stub on
    any other receiver, or one this cannot type, is no recognised stub.

    ``pin_kept`` (C#, the key's doubles): a stub line that would go stays,
    answering the kept literal (:func:`_pinned_stub`). PHP: a Pennant statement
    setting the kept value stays as it is.

    ``independent`` (TypeScript and JavaScript): the file is one the customer
    named in ``independent-test-files`` (:func:`ts_isolation.independent`).

    ``pin_keys`` (Python): what the key of a waffle pin holds when it is no literal.

    Pure but for ``pin_keys``, which reads the checkout: no other file is read or written. See the module docstring for the policy.
    """
    profile = _PROFILES.get(language)
    if profile is None:
        return source, []
    if wrapper is not None and language in _TS_LANGUAGES:
        from flag_cleanup import ts_member_rows

        scopes = frozenset(s for s, r in wrapper.siblings if r == ts_member_rows.EACH)
        if scopes:
            # `describe.each([...names])`: the rows of the removed members.
            source, cut = ts_member_rows.cut(source, language, frozenset(wrapper.names), scopes, independent)
            rest = replace(wrapper, siblings=frozenset(p for p in wrapper.siblings if p[1] != ts_member_rows.EACH))
            resolved, removed = _resolve_ts_wrappers(source, language, treatment, rest, targets or {})
            return resolved, ts_member_rows.removals(cut) + removed
        return _resolve_ts_wrappers(source, language, treatment, wrapper, targets or {})
    if wrapper is not None and language == "ruby":
        return _resolve_ruby_wrappers(source, language, treatment, wrapper, targets or {})
    if wrapper is None and language == "php":
        return _resolve_php(source, flag_key, treatment, key_texts, pin_kept, accessors)
    if wrapper is None and language == "ruby":
        return _resolve_flipper(source, flag_key, treatment, accessors, key_texts)
    if wrapper is None and language == "python":
        # A Django test pins the flag with waffle's `override_flag`; the SDK
        # read itself is not stubbed in a form this module reads.
        from flag_cleanup import python_overrides

        return python_overrides.resolve(
            source, flag_key, treatment, key_texts, *(checkout if checkout else (None, None)), pin_keys
        )
    if wrapper is not None and language == "python":
        from flag_cleanup import python_patches

        return python_patches.resolve(source, treatment, wrapper.names, targets or {})
    siblings = wrapper.siblings if wrapper is not None and language in _SIBLING_LANGUAGES else frozenset()
    # C# test code: helper pins, fake knobs and fake constructions.
    fakes = wrapper is not None and language == "csharp" and wrapper.test_code
    knob_names = wrapper.knobs if fakes else frozenset()
    knob_holders = (knob_receivers or frozenset()) if knob_names else frozenset()
    owners = {o: (k, p) for o, k, p in wrapper.sibling_owners} if fakes else {}
    defaults = dict(wrapper.owner_defaults) if fakes else {}
    decided: dict[tuple[int, int], bool] = {}
    setter_mention: re.Pattern[str] | None = None
    on_mention: re.Pattern[str] | None = None
    if wrapper is not None:
        if (
            language not in ("java", "kt", "csharp")
            or not (receivers or siblings or knob_holders or owners)
            or not wrapper.names
        ):
            return source, []
        reads = "|".join(re.escape(n) for n in sorted(wrapper.names, key=len, reverse=True))
        words = [*wrapper.names, *(knob_names if knob_holders else ()), *owners]
        if not re.search(r"\b(?:" + "|".join(re.escape(w) for w in words) + r")\b", source):
            return source, []
        data = source.encode("utf-8")
        root = profile.parse(source, language)
        # A C# property is read with no call.
        mention = re.compile(rf"\b(?:{reads})\b" if language == "csharp" else rf"\b(?:{reads})\s*\(")
        # With no receiver proven a wrapper here, no stub can be recognised:
        # every DSL line mentioning the member stays unprovable.
        alternation = "|".join(re.escape(r) for r in sorted(receivers, key=len, reverse=True))
        patterns = (
            [(kind, re.compile(p)) for kind, p in _wrapper_patterns(language, reads, alternation)]
            if receivers
            else []
        )
    else:
        reads = _reads(language, accessors, source)
        # `(?!\w)`, not `\b`: a Ruby accessor ends in `?`, after which `\b`
        # needs a word character and so never matches the call. A Sinon stub
        # names the read in a string, which the same search finds.
        setter_names = go_setters.declared() if language == "go" else frozenset()
        if (
            not re.search(rf"\b(?:{reads})(?!\w)", source)
            and "withArgs" not in source
            and not (setter_names and go_setters.call_pattern(setter_names).search(source))
        ):
            return source, []
        data = source.encode("utf-8")
        root = profile.parse(source, language)
        consts = [k.name for k in key_const.key_consts(root, data, language, flag_key)]
        jvm = (source, language) if language in ("java", "kt") else None
        all_consts = [*consts, *key_texts]
        key = _key(flag_key, all_consts, jvm)
        if language == "csharp":
            key = cs_matched_key(key)
        scope_key = _key(flag_key, all_consts, jvm, mockk_scope=True) if language == "kt" else key
        mention = re.compile(rf"\b(?:{reads})\s*\(\s*{scope_key}")
        go_call = _go_read_call(accessors, key) if language == "go" else None
        go_on = _go_read_call(accessors, key, on=True) if language == "go" else None
        if go_call is not None:
            # Each read name with its key where the rules read it (`IsEnabled(ctx, KEY`).
            mention = re.compile(rf"\b{go_call}")
            on_mention = re.compile(rf"\.\s*{go_on}")
        if setter_names:
            names = "|".join(re.escape(n) for n in sorted(setter_names, key=len, reverse=True))
            setter_mention = re.compile(f"(?<![\\w$])(?:{names})\\s*\\((?:[^()]|\\([^()]*\\))*?{key}")
            if "Update" in setter_names:
                # LaunchDarkly test data: `td.Update(td.Flag(H.Key()).VariationForAll(v))`.
                setter_mention = re.compile(
                    setter_mention.pattern + rf"|(?<![\w$])Update\s*\([^;\n]*?{key}\s*\.\s*Key\s*\(\s*\)"
                )
            spellings = frozenset(
                {*(f'"{flag_key}"', f"`{flag_key}`"), *("".join(c.split()) for c in consts), *("".join(t.split()) for t in key_texts)}
            )
            decided = {
                (site.statement.start_byte, site.statement.end_byte): site.value
                for site in go_setters.sites(
                    checkout[1] if checkout else "", root, spellings, checkout[0] if checkout else "", setter_names
                )
            } if checkout else {}
        built = (
            _kotlin_patterns(reads, key, scope_key)
            if language == "kt"
            else _go_call_patterns(go_call, go_on)
            if go_call is not None
            else profile.patterns(reads, key)
        )
        patterns = [(kind, re.compile(p)) for kind, p in built]
        if language in _TS_LANGUAGES:
            sinon = _sinon_patterns(reads, key, _sinon_names(source, reads))
            patterns += [(kind, re.compile(p)) for kind, p in sinon]
            mention = re.compile(rf"{mention.pattern}|\bwithArgs\(\s*{key}")
    # C#: a statement naming a fake's knob through a proven receiver is a
    # line of the double too: a write of a literal is resolved like a stub,
    # one of a `[Theory]`'s own parameter by its rows, and anything else (a
    # read, a computed value) leaves its test unprovable.
    knob_mention: re.Pattern[str] | None = None
    if knob_holders:
        holders = "|".join(re.escape(r) for r in sorted(knob_holders, key=len, reverse=True))
        knobs = "|".join(re.escape(k) for k in sorted(knob_names, key=len, reverse=True))
        holder = rf"(?:this\s*\.\s*)?(?:{holders})"
        knob_mention = re.compile(rf"(?<![\w$]){holder}\s*\.\s*(?:{knobs})\b")
        patterns.append((STUB, re.compile(rf"{holder}\s*\.\s*(?:{knobs})\s*=\s*{_VALUE}")))

    def describes(text: str) -> bool:
        if setter_mention is not None and setter_mention.search(text):
            return True
        if on_mention is not None and on_mention.search(_code_only(text)):
            return True  # testify names the method in a string, beside no DSL word
        return _describes_read(text, mention) or (knob_mention is not None and bool(knob_mention.search(text)))

    statements = _statements(root, data, profile, describes)
    if language == "csharp" and wrapper is not None:
        statements += [n for n in _constructor_bodies(root, data) if describes(_text(n, data))]
    admits = None
    if language == "csharp" and wrapper is None and receiver_types is not None and accessors:
        from flag_cleanup import cs_stub_receivers

        own = tuple(a for a in accessors if a not in profile.reads)
        reads_own = re.compile(r"\.\s*(?:" + "|".join(re.escape(a) for a in own) + r")\s*\(") if own else None

        typed: list[str] = []

        def typed_source() -> str:
            # The test file, with the files of the test classes it derives from.
            if not typed:
                typed.append(cs_stub_receivers.with_bases(source, receiver_root) if receiver_root else source)
            return typed[0]

        def admits(text: str) -> bool:
            if reads_own is None or not reads_own.search(text):
                return True  # an SDK read's double, judged as before
            kind = cs_stub_receivers.receiver_type(text, own, typed_source(), receiver_root)
            return kind is not None and kind in receiver_types

    return _apply(
        source, language, profile, root, data, statements, patterns, treatment,
        wrapper=wrapper, siblings=siblings, fakes=bool(fakes), owners=owners,
        knob_writes=patterns[-1][1] if knob_holders else None, defaults=defaults, checkout=checkout,
        decided=decided, removed_default=removed_default, flag_key=flag_key, admits=admits,
        class_pins=(
            (mention, re.compile(key), cs_root) if language == "csharp" and wrapper is None else None
        ),
        pin_kept=pin_kept,
        jvm_setup=language in ("java", "kt") and wrapper is None,
        reads=reads,
    )


def _holds_statements(node: Node, profile: _Profile, data: bytes) -> bool:
    """Whether ``node``'s named children are statements."""
    if node.type in profile.blocks:
        return True
    if node.type not in profile.lambda_blocks:
        return False
    call = node.parent.parent if node.parent is not None else None
    if call is None or call.type != "call_expression" or not call.named_children:
        return True
    callee = call.named_children[0]
    if callee.type == "call_expression" and callee.named_children:
        callee = callee.named_children[0]
    return _DSL.fullmatch(_text(callee, data)) is None


def _statements(root: Node, data: bytes, profile: _Profile, describes: Callable[[str], bool]) -> list[Node]:
    """The statements of ``profile``'s blocks that describe the read, by their
    text."""
    return [
        node
        for node in _walk(root)
        if node.is_named
        and "comment" not in node.type
        and node.parent is not None
        and _holds_statements(node.parent, profile, data)
        and describes(_text(node, data))
    ]


#: JUnit's per-test setup annotations: a stub there holds for every test of its class.
_JVM_SETUP_MARKERS = frozenset({"BeforeEach", "Before"})
#: Files outside the sources that can name a test class to run: test
#: selections, CI jobs, build scripts. Matched by suffix, or by whole name.
_CONFIG_SUFFIXES = (".ini", ".cfg", ".toml", ".yml", ".yaml", ".sh", ".json", ".mk", ".properties", ".gradle", ".kts", ".xml")
_CONFIG_NAMES = frozenset({"Makefile", "makefile", "GNUmakefile", "Justfile", "justfile", "Procfile"})
_SKIPPED_DIRS = frozenset({".git", "node_modules", ".gradle", "build", "target", ".idea"})


def _jvm_markers(node: Node, data: bytes) -> set[str]:
    """The simple names of a Java or Kotlin declaration's annotations."""
    modifiers = next((c for c in node.children if c.type == "modifiers"), None)
    if modifiers is None:
        return set()
    return {
        _simple_name(_text(c, data).lstrip("@").split("(", 1)[0])
        for c in modifiers.children
        if c.type in ("marker_annotation", "annotation")
    }


def _nested_class_of_setup(statement: Node, data: bytes) -> Node | None:
    """The JUnit 5 ``@Nested`` class whose own ``@BeforeEach`` method holds
    ``statement``, or ``None``."""
    method = statement.parent
    while method is not None and method.type not in ("method_declaration", "function_declaration"):
        if method.type in ("class_declaration", "object_declaration", "lambda_literal", "lambda_expression"):
            return None
        method = method.parent
    if method is None or not _jvm_markers(method, data) & _JVM_SETUP_MARKERS:
        return None
    body = method.parent
    owner = body.parent if body is not None and body.type == "class_body" else None
    if owner is None or owner.type != "class_declaration" or "Nested" not in _jvm_markers(owner, data):
        return None
    enclosing = owner.parent.parent if owner.parent is not None and owner.parent.type == "class_body" else None
    return owner if enclosing is not None and enclosing.type == "class_declaration" else None


def _config_files(repo_dir: str) -> list[Path]:
    """The checkout's configuration and build files that are not ignored:
    git's list, or the directory tree when it is not a git checkout."""
    from flag_cleanup import source_index

    root = Path(source_index.checkout_root(repo_dir))
    try:
        listed = subprocess.run(
            ["git", "-C", str(root), "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
            capture_output=True, check=True,
        ).stdout
        names = [root / n for n in set(listed.decode("utf-8", "surrogateescape").split("\0")) if n]
    except (OSError, subprocess.CalledProcessError):
        names = []
        for directory, subdirectories, files in os.walk(root):
            subdirectories[:] = [d for d in subdirectories if d not in _SKIPPED_DIRS]
            names += [Path(directory) / f for f in files]
    return sorted(p for p in names if p.suffix in _CONFIG_SUFFIXES or p.name in _CONFIG_NAMES)


def _class_named_elsewhere(repo_dir: str, name: str, path: str, span: tuple[int, int]) -> bool:
    """Whether anything in the checkout names test class ``name`` outside
    ``span`` of ``path``: a Java or Kotlin file at all (another nested class
    extending it, a suite listing it), or a configuration or build file (a
    test selection, a CI job). Every mention counts but another class's
    declaration of the same simple name (``class X``); one unreadable counts."""
    from flag_cleanup import source_index

    # Another class DECLARED with the same simple name (a sibling test's own
    # `@Nested class AboutToStartTests`) names a different class: only the
    # mentions that are not a declaration count.
    word = re.compile(rf"(?<![\w$])(?<!\bclass )(?<!\bobject ){re.escape(name)}(?![\w$])")
    own = str(Path(path).resolve())
    sources = [Path(f.path) for f in source_index.files(repo_dir, (".java", ".kt", ".kts"), with_ignored=True)]
    for file in sorted({*sources, *_config_files(repo_dir)}):
        try:
            text = file.read_text(encoding="utf-8")
        except FileNotFoundError:
            continue
        except (OSError, UnicodeDecodeError):
            return True
        if str(file.resolve()) == own:
            encoded = text.encode("utf-8")
            text = (encoded[: span[0]] + encoded[span[1] :]).decode("utf-8", "replace")
        if word.search(text):
            return True
    return False


def _setup_plans(
    statements: list[Node],
    profile: _Profile,
    data: bytes,
    patterns: list[tuple[str, re.Pattern[str]]],
    treatment: bool,
    checkout: tuple[str, str] | None,
    language: str,
    reads: str = "",
    flag_key: str = "",
) -> dict[int, "jvm_setup_tests.Plan"]:
    """:func:`jvm_setup_tests.plan` for this file's statements."""
    if checkout is None:
        return {}
    reach = None
    if language == "java" and reads:
        read_names = frozenset(reads.replace("\\", "").split("|"))
        repo_dir, own = checkout
        repo_cache: list[list[tuple[str, str]]] = []

        def repo_files() -> list[tuple[str, str]]:
            if not repo_cache:
                from flag_cleanup import source_index

                found: list[tuple[str, str]] = []
                for entry in source_index.files(repo_dir, (".java", ".kt", ".kts")):
                    try:
                        found.append((str(Path(entry.path).resolve()), Path(entry.path).read_text(encoding="utf-8")))
                    except (OSError, UnicodeDecodeError):
                        continue
                repo_cache.append(found)
            return repo_cache[0]

        def stubs_read(test: Node) -> bool:
            return any(
                test.start_byte <= s.start_byte < test.end_byte and kind_of(s)[0] == STUB for s in statements
            )

        def reach(owner: Node, stub_statement: Node, tests: list[Node]):
            return jvm_reach.prove(
                owner=owner, data=data, stub=stub_statement, statements=statements, tests=tests,
                stubs_read=stubs_read, read_names=read_names, flag_key=flag_key, repo_files=repo_files,
                parse=lambda text: syntax._parse(text, "java"), path=str(Path(own).resolve()),
            )

    def kind_of(statement: Node) -> tuple[str | None, str | None]:
        kind, value, _ = _recognise(_text(statement, data), patterns)
        return kind, value

    return jvm_setup_tests.plan(
        data=data,
        statements=statements,
        kind_of=kind_of,
        removed=lambda value: (value == "true") != treatment,
        enclosing_test=lambda statement: _enclosing_test(statement, profile, data)[0],
        test_name=lambda method: _any_test_name(method, data, language, profile),
        markers=lambda node: _jvm_markers(node, data),
        checkout=checkout,
        named_elsewhere=lambda name, span: _class_named_elsewhere(checkout[0], name, checkout[1], span),
        stub=STUB,
        verification=VERIFICATION,
        reach=reach,
    )


def _nested_setups(
    statements: list[Node],
    profile: _Profile,
    data: bytes,
    patterns: list[tuple[str, re.Pattern[str]]],
    treatment: bool,
    checkout: tuple[str, str] | None,
) -> dict[int, tuple[Node, str]]:
    """statement id -> ``(class, name)`` for each stub of the REMOVED value in
    a JUnit 5 ``@Nested`` class's own ``@BeforeEach``, when that class may be
    judged as one test: it runs every test of the class on the removed value,
    so the class goes whole, as a Kotlin ``context`` does. Only when nothing
    else in the checkout names the class (``checkout`` is needed for that) and
    no test inside it, nor a deeper ``@Nested`` class's setup, stubs the read
    itself: either may be about the kept value, part of it run on the removed
    one first, and is left, with the stub, to the refusal."""
    if checkout is None:
        return {}
    found: dict[int, tuple[Node, str]] = {}
    verdicts: dict[int, bool] = {}
    for statement in statements:
        test, _ = _enclosing_test(statement, profile, data)
        if test is not None:
            continue
        owner = _nested_class_of_setup(statement, data)
        if owner is None:
            continue
        kind, value, _ = _recognise(_text(statement, data), patterns)
        if kind != STUB or value is None or (value == "true") == treatment:
            continue
        if owner.id not in verdicts:
            # Every other statement of the read inside the class but its own
            # setup's: a test's, or a deeper `@Nested` class's setup (which
            # may pin the kept value for the tests under it).
            inside = [
                s for s in statements
                if s.id != statement.id and owner.start_byte <= s.start_byte < owner.end_byte
                and (_nested_class_of_setup(s, data) or owner).id != owner.id
                or (
                    s.id != statement.id and owner.start_byte <= s.start_byte < owner.end_byte
                    and _nested_class_of_setup(s, data) is None
                    and _enclosing_test(s, profile, data)[0] is not None
                )
            ]
            name = owner.child_by_field_name("name") or next((c for c in owner.children if c.type == "identifier"), None)
            verdicts[owner.id] = (
                name is not None
                and not any(_recognise(_text(s, data), patterns)[0] == STUB for s in inside)
                and not _class_named_elsewhere(checkout[0], _text(name, data), checkout[1], (owner.start_byte, owner.end_byte))
            )
        if verdicts[owner.id]:
            name = owner.child_by_field_name("name") or next(c for c in owner.children if c.type == "identifier")
            found[statement.id] = (owner, _text(name, data))
    return found


def _apply(
    source: str,
    language: str,
    profile: _Profile,
    root: Node,
    data: bytes,
    statements: list[Node],
    patterns: list[tuple[str, re.Pattern[str]]],
    treatment: bool,
    extra: Iterable[tuple[int, int, Removal]] = (),
    *,
    wrapper: WrapperStub | None = None,
    siblings: frozenset[tuple[str, str]] = frozenset(),
    fakes: bool = False,
    owners: dict[str, tuple[str, bool]] | None = None,
    knob_writes: re.Pattern[str] | None = None,
    defaults: dict[str, bool] | None = None,
    checkout: tuple[str, str] | None = None,
    decided: Mapping[tuple[int, int], bool] | None = None,
    removed_default: ts_tests.FlagDefault | None = None,
    flag_key: str = "",
    admits: Callable[[str], bool] | None = None,
    class_pins: tuple[re.Pattern[str], re.Pattern[str], tuple[str, str] | None] | None = None,
    pin_kept: bool = False,
    jvm_setup: bool = False,
    reads: str = "",
    keeps: Callable[[Node], bool] | None = None,
) -> tuple[str, list[Removal]]:
    """Decide each test or statement from its stubs and delete what goes, with
    the ``extra`` spans another recogniser already decided. ``siblings``,
    ``fakes``, ``owners`` and ``knob_writes`` (what a fake's knob write
    looks like) are C#'s, and ``siblings`` the JVM's too (see :func:`resolve`).
    ``class_pins`` (C#, the key's doubles: the read's mention, the key's
    spellings, the checkout) decides a setup's or helper's stub of the removed
    value by the tests it runs before (:mod:`flag_cleanup.cs_class_pins`).
    ``pin_kept`` (C#, the key's doubles): a stub line that would go is kept
    instead, answering the kept literal (:func:`_pinned_stub`), since a read
    of the key outlives the run. ``keeps`` (Ruby) says of a test that it may
    run with the kept value whatever its own stubs say: it is not deleted."""
    extra = list(extra)
    # A file already spelling the mark could not be told apart from a pin.
    pin_kept = pin_kept and class_pins is not None and language == "csharp" and wrapper is None and PIN_MARK not in source
    #: What :func:`_pinned_stub` kept, for the pull request body.
    pinned_rows: list[Removal] = []
    if class_pins is not None and language == "csharp" and wrapper is None:
        statements, pinned_spans, pinned_rows = _cs_class_pins(
            data, root, statements, patterns, treatment, admits, class_pins, pin_kept, flag_key
        )
        extra += pinned_spans
    # A statement holding another such statement — `it(…, () => { when(…) })`
    # — is a container, not a line of the double. Its inner lines are judged.
    inner = {s.id for s in statements}
    containers = set()
    for statement in statements:
        ancestor = statement.parent
        while ancestor is not None:
            if ancestor.id in inner:
                containers.add(ancestor.id)
            ancestor = ancestor.parent

    # A test reading the member through a sibling-typed receiver: the
    # sibling's member goes with the wrapper, so the test goes, whatever it
    # stubs. A write (`fake.IsXEnabled = true`) is not a read.
    sibling_tests: list[tuple[Node, str, str]] = []
    by_test: dict[str, set[str]] = {}
    for method, receiver in siblings:
        by_test.setdefault(method, set()).add(receiver)
    for node in _walk(root) if by_test else ():
        # A TS/JS own unit test may be parametrised (`it.each(rows)`).
        test_name = (
            ts_owned_test(node, data) if language in _TS_LANGUAGES else _any_test_name(node, data, language, profile)
        )
        names = by_test.get(test_name) if test_name is not None else None
        if not names:
            continue
        text = _text(node, data)
        receivers = {n for n in names if n}
        # `""`: a TS/JS function wrapper's own test, which calls it bare. The
        # profile proved the test is about the wrapper alone, and its title
        # is the file's only one of that name.
        bare = "" in names and language in _TS_LANGUAGES
        if not bare and (
            not receivers or not reads_through(text, csharp_receiver_read(receivers, wrapper.names, reads_only=True))
        ):
            continue
        # Deciding what STAYS: any spelling counts, qualified or not.
        # On the JVM the read is through the wrapper's own class, whose body
        # is a constant whether or not it stays: its test goes either way.
        if (
            language == "csharp"
            and wrapper.kept
            and csharp_receiver_read(names, wrapper.kept, reads_only=False).search(text)
        ):
            continue
        sibling_tests.append((node, test_name, OWN_TEST if language in _TS_LANGUAGES else SIBLING_TEST))
    # A statement naming a wrapper that stays describes a read that still
    # happens, so its whole unit -- stub, verification, test -- is left as is.
    kept_word = (
        re.compile(r"\b(?:" + "|".join(re.escape(k) for k in sorted(wrapper.kept)) + r")\b")
        if wrapper is not None and wrapper.kept
        else None
    )

    units: dict[int, _Unit] = {}
    #: A stub returning a helper's parameter, with the pin proving it.
    pins: list[tuple[Node, cs_param_pins.CsPin, _Unit]] = []
    #: A pinned construction's id -> the parameter it passes, which takes the
    #: kept literal instead of being deleted with a stub's line.
    constructed: dict[int, Node] = {}
    #: A fake's knob written with a ``[Theory]``'s own parameter, whose rows
    #: say the value (:func:`cs_param_pins.theory_write`).
    theory_writes: list[tuple[Node, cs_param_pins.TheoryRows]] = []
    #: Go: a stub returning a table row's field (:mod:`flag_cleanup.go_table_stubs`).
    table_stubs: list[tuple[Node, go_table_stubs.TableStub, _Unit]] = []
    nested = (
        _nested_setups(statements, profile, data, patterns, treatment, checkout)
        if language in ("java", "kt") and wrapper is None
        else {}
    )
    setup_plan = (
        _setup_plans(statements, profile, data, patterns, treatment, checkout, language, reads, flag_key)
        if jvm_setup and language in ("java", "kt") and wrapper is None
        else {}
    )
    for statement in nested:
        setup_plan.pop(statement, None)
    for statement in statements:
        if statement.id in containers or statement.id in setup_plan:
            continue
        test, name = nested.get(statement.id) or _enclosing_test(statement, profile, data)
        if test is None and language == "csharp" and wrapper is None:
            # A key's double in a `[Theory]`: its patterns take only a literal, which
            # holds in every row, so the method is decided as one test.
            test, name = _enclosing_parameterised_test(statement, data)
        unit_id = test.id if test is not None else statement.id
        unit = units.setdefault(unit_id, _Unit(test, name))
        if kept_word is not None and kept_word.search(_text(statement, data)):
            unit.kept = True
        kind, value, groups = _recognise(_text(statement, data), patterns)
        if kind in (STUB, VERIFICATION) and admits is not None and not admits(_text(statement, data)):
            kind = None  # on a receiver not proven a double of the accessor
        if decided and (statement.start_byte, statement.end_byte) in decided:
            # A Go test setter proven by :mod:`flag_cleanup.go_setters`.
            kind, value, groups = STUB, "true" if decided[(statement.start_byte, statement.end_byte)] else "false", {}
        if kind == STUB and language == "ruby" and _ruby_write_elsewhere(statement, data):
            kind = None
        if kind == STUB and language == "ruby" and (
            _in_ruby_after_hook(statement, data) or _ruby_trailing_reset(statement, data)
        ):
            # It runs once the test is over, so it says nothing of the branch
            # the test ran, and goes whatever that was.
            kind = VERIFICATION
        if kind == STUB and language == "php" and test is not None and any(
            _recognise(_text(other, data), patterns)[2].get("never") is not None and _php_holder_name(other, data) == _php_holder_name(statement, data)
            for other in statements
            if test.start_byte <= other.start_byte and other.end_byte <= test.end_byte
        ):
            # The test also says the read never happens, so what the mock
            # would answer decides nothing.
            kind = VERIFICATION
        if kind == STUB and language == "go" and groups.get("on") is not None and not _testify_stub(statement, source, checkout):
            # `x.On("IsEnabled", …)` on a value no testify mock: not a stub, and no line
            # this pass may delete.
            unit.unprovable = True
            continue
        if kind == STUB and language == "go" and groups.get("field") is not None:
            # `m.EXPECT().Read(…).Return(tt.field)`: each table row decides itself.
            found = go_table_stubs.find(statement, groups["row"], groups["field"])
            if found is None or unit.kept:
                unit.unprovable = True
            else:
                table_stubs.append((statement, found, unit))
            continue
        if kind == STUB and groups.get("param") is not None:
            # A knob written from a parameter is decided by a theory's rows
            # alone: a helper's knob write is not a stub pin.
            knob = knob_writes is not None and knob_writes.search(_text(statement, data)) is not None
            # The key's own stub in a private test helper (`Returns(flagEnabled)`)
            # is pinned like a wrapper's: each call of the helper decides it.
            key_pin = language == "csharp" and wrapper is None
            pin = (
                cs_param_pins.find(
                    root, data, statement, groups["param"], forwards=wrapper.forwards if wrapper is not None else frozenset()
                )
                if (fakes or key_pin) and not unit.kept and not knob
                else None
            )
            theory = (
                cs_param_pins.theory_write(statement, groups["param"], data)
                if knob and fakes and not unit.kept
                else None
            )
            if theory is not None:
                theory_writes.append((statement, theory))
            elif pin is None:
                unit.unprovable = True
            else:
                pins.append((statement, pin, unit))
        elif kind == STUB:
            unit.stubs.append((statement, value == "true"))
            if language == "csharp" and wrapper is None and test is not None and not _direct_statement(statement, test):
                # `if (on) { stub(true); }` in a test: on the other path the
                # double answers its default, which this cannot see.
                unit.unprovable = True
            if knob_writes is not None and knob_writes.search(_text(statement, data)):
                unit.knob_writes.append(statement)
                if test is not None and wrapper.flippable_owners and any(
                    "." not in receiver
                    and _escapes(receiver, via_this, statement, test, data, wrapper.knobs, profile, wrapper.test_types)
                    for receiver, via_this in _knob_receivers_written(statement, data, wrapper.knobs)
                ):
                    # Something other than this test may set the knob back.
                    unit.escapes = True
        elif kind == VERIFICATION:
            unit.verifications.append(statement)
        else:
            unit.unprovable = True
    if owners:
        for node in _walk(root):
            if node.type != "object_creation_expression":
                continue
            built = _construction_value(node, owners, data)
            if built is _NOT_A_FAKE:
                continue
            test, name = _enclosing_test(node, profile, data)
            if test is None:
                # A helper's parameter may choose it, as one chooses a stub.
                passed = _construction_parameter(node, owners, data) if built is _UNREADABLE else None
                pin = (
                    cs_param_pins.find(root, data, node, _text(passed, data), forwards=wrapper.forwards)
                    if passed is not None and fakes
                    else None
                )
                if pin is not None:
                    pins.append((node, pin, units.setdefault(node.id, _Unit(None, None))))
                    constructed[node.id] = passed
                continue  # no one test to decide; prove reports what is left
            unit = units.setdefault(test.id, _Unit(test, name))
            simple = re.split(r"[.:]", _text(node.child_by_field_name("type"), data))[-1].strip()
            if built is _UNREADABLE:
                unit.unprovable = True
            elif built is not None:
                unit.constructions.append(built)
                unit.built.append((node, built))
                if (
                    simple in wrapper.flippable_owners
                    and (simple in wrapper.settable_owners or not owners[simple][1])
                    and _built_escapes(node, test, data, wrapper.knobs, profile, wrapper.test_types)
                ):
                    # Built into a settable knob, then reachable by code that
                    # may set it back.
                    unit.escapes = True
            elif (
                defaults
                and _passed_straight_into_a_construction(node)
                and not (wrapper.flippable_owners and _built_type(node.parent.parent.parent, data) in wrapper.test_types)
            ):
                # Built as it is, at a default that is the removed value, and
                # handed straight to what the test builds, so nothing can set
                # it: the test runs the removed branch and goes, unless it
                # writes the knob anywhere, however spelled.
                simple = re.split(r"[.:]", _text(node.child_by_field_name("type"), data))[-1].strip()
                knob, primary = owners[simple]
                if not primary and defaults.get(simple, treatment) != treatment and not re.search(
                    rf"(?<![\w$@]){re.escape(knob)}\s*=(?!=)", _text(test, data)
                ):
                    unit.constructions.append(defaults[simple])

    # A group's stub of the removed value sends everything under it, so nothing
    # under it may answer otherwise: a nested stub of the kept value is a test
    # of the branch that stays, and one nothing can read may be too.
    for unit in units.values():
        if unit.test is None or all(v == treatment for _, v in unit.stubs):
            continue
        for other in units.values():
            if (
                other is not unit  # identity: units of one dict
                and other.test is not None
                and unit.test.start_byte <= other.test.start_byte
                and other.test.end_byte <= unit.test.end_byte
                and (other.unprovable or any(v == treatment for _, v in other.stubs))
            ):
                unit.unprovable = True

    sibling_ids = {test.id for test, _, _ in sibling_tests}
    doubles = [s for s in statements if s.id not in containers]
    #: ``(start, end, removal)`` of each test phase the last decision made.
    phases: list[tuple[int, int, Removal]] = []

    #: ``(call, test name)`` of each pinned call rebuilt with the kept value.
    rebuilt: list[tuple[Node, str | None]] = []
    #: The pins (by method start) one of whose calls passes the removed value
    #: only through the parameter's default: such a test never chose the
    #: value it runs with, so whether it holds with the kept one cannot be
    #: told, and the pin is not made.
    defaulted_removed: set[int] = set()

    def decide(live: list[tuple[Node, cs_param_pins.CsPin, _Unit]]):
        """``(tests, lines, pinned calls)`` with the pins in ``live`` made."""
        phases.clear()
        rebuilt.clear()
        defaulted_removed.clear()
        pinned: dict[int, list[bool]] = {}
        calls: list[tuple[cs_param_pins.CsPin, Node, bool | None, Node | None]] = []
        emptied: list[tuple[Node, str, str]] = []
        removed = "false" if treatment else "true"
        for _, pin, _ in live:
            defaulted: set[int] = set()
            for call, value in cs_param_pins.calls(root, data, pin, defaulted=defaulted) or ():
                if value == removed and call.id in defaulted and wrapper is not None:
                    # A key's own helper is decided by the default too: the
                    # test runs the removed branch as one taking it from a
                    # setup does (:mod:`flag_cleanup.cs_class_pins`).
                    defaulted_removed.add(pin.method_start)
                if value == cs_param_pins.ROWS:
                    # The theory's rows say the value: it goes when none
                    # passes the kept one, and is cut otherwise.
                    theory = cs_param_pins.theory_at(call, pin, data)
                    if theory is not None and not any(v == ("true" if treatment else "false") for _, _, v in theory.rows):
                        emptied.append((theory.method, theory.name, TEST))
                    calls.append((pin, call, None, theory.method if theory is not None else None))
                    continue
                test, name = _enclosing_test(call, profile, data)
                if test is None and language == "csharp" and wrapper is None:
                    # A literal (or the default) passed from a `[Theory]` holds
                    # in every row, as a literal stub does.
                    test, name = _enclosing_parameterised_test(call, data)
                if test is not None:
                    units.setdefault(test.id, _Unit(test, name))
                    pinned.setdefault(test.id, []).append(value == "true")
                calls.append((pin, call, value == "true", test))
        tests: list[tuple[Node, str, str]] = list(sibling_tests) + emptied
        lines: list[tuple[Node, str]] = []
        for unit in units.values():
            values = {v for _, v in unit.stubs} | set(unit.constructions)
            if unit.test is not None:
                values |= set(pinned.get(unit.test.id, ()))
            if unit.kept or (unit.test is not None and unit.test.id in sibling_ids):
                continue
            if unit.escapes and (not treatment) in values:
                # The removed value may not be the one the test runs with.
                unit.unprovable = True
            if unit.test is not None and values == {not treatment} and keeps is not None and keeps(unit.test):
                unit.unprovable = True
            if unit.test is not None and not unit.unprovable and values == {not treatment}:
                by_setter = bool(decided) and any(
                    (s.start_byte, s.end_byte) in decided for s, _ in unit.stubs
                )
                tests.append((unit.test, unit.name or "", SETTER_TEST if by_setter else TEST))
                continue
            if (
                unit.test is not None
                and not unit.unprovable
                and values == {True, False}
                and all(v == treatment or _construction_start(n, data) is not None for n, v in unit.built)
                and len(unit.built) == len(unit.constructions)
                and unit.test.id not in pinned
            ):
                if language == "go":
                    cut = go_test_phases.phases(
                        unit.test, unit.name, unit.stubs, treatment, doubles, decided or {}, go_setters.store_methods(),
                        checkout,
                    )
                    found = None if cut is None else [(a, b, Removal(TEST_PHASE, label)) for a, b, label in cut]
                else:
                    found = _phases(unit, treatment, doubles, data, checkout)
                if found is not None:
                    phases.extend(found)
                    lines += [(v, VERIFICATION) for v in unit.verifications]
                    lines += [(s, STUB) for s, value in unit.stubs if value == treatment]
                    continue
            lines += [(v, VERIFICATION) for v in unit.verifications]
            if not unit.unprovable and values == {treatment}:
                lines += [(s, STUB) for s, _ in unit.stubs]
        lines += [(statement, STUB) for statement, _, _ in live if statement.id not in constructed]
        # A theory writing its parameter to a knob: rows of the removed value
        # go, and the write with them, since every row left writes the kept one.
        for statement, theory in theory_writes:
            if any(v == ("true" if treatment else "false") for _, _, v in theory.rows):
                lines.append((statement, STUB))
            else:
                emptied_write = (theory.method, theory.name, TEST)
                if emptied_write not in tests:
                    tests.append(emptied_write)
        return tests, lines, calls

    # A pin is made whole or not at all: every call's test must go, or keep
    # its call with the kept value, the parameter gone. One that cannot
    # leaves the stub, which leaves the wrapper.
    live = list(pins)
    while True:
        tests, lines, calls = decide(live)
        deleted = [test for test, _, _ in tests]
        refused = set(defaulted_removed)
        for pin, call, value, test in calls:
            if any(t.start_byte <= call.start_byte and call.end_byte <= t.end_byte for t in deleted):
                continue
            if value is None:
                # A theory cut by its rows holds no double of its own.
                if test is None or any(test.start_byte <= s.start_byte < test.end_byte for s in doubles):
                    refused.add(pin.method_start)
                continue
            # A call passing the kept value only loses its argument, wherever
            # it is: outside any test (a `[Theory]`, a field) as well. One
            # passing the removed value needs a test to delete, and a test
            # left whole keeps its call as written.
            unit = units.get(test.id) if test is not None else None
            if value != treatment or (unit is not None and unit.kept) or (test is not None and unit is None):
                refused.add(pin.method_start)
        if not refused:
            raw = _pin_spans(root, data, live, deleted, treatment, theory_writes)
            forwarded = [span for _, pin, _ in live for span in pin.forwards]
            if raw is not None and not _overlaps(raw + forwarded, tests, lines, data):
                break
            refused = {pin.method_start for _, pin, _ in live}
        for _, pin, unit in live:
            if pin.method_start in refused:
                unit.unprovable = True
        live = [entry for entry in live if entry[1].method_start not in refused]

    if setup_plan:
        by_id = {statement.id: statement for statement in statements}
        for statement_id, found in setup_plan.items():
            lines.append((by_id[statement_id], STUB))
            for test_node, test_title in found.tests:
                if all(test_node.id != other.id for other, _, _ in tests):
                    tests.append((test_node, test_title, SETUP_TEST))

    # A test inside another deleted test (a `t.Run` subtest of a deleted
    # `TestX`) goes with its parent. As a span of its own it would overlap the
    # parent's, and cutting one shifts the other's bytes onto its neighbours.
    tests = [
        (test, name, kind)
        for test, name, kind in tests
        if not any(
            other.id != test.id
            and other.start_byte <= test.start_byte
            and test.end_byte <= other.end_byte
            for other, _, _ in tests
        )
    ]
    if language == "ruby":
        lines = _ruby_emptied_hooks(lines, data)
    if language == "kt":
        tests = _kotlin_emptied_containers(tests, data)
    rows: list[tuple[Node, str]] = []
    relied: list[str] = []
    table_fields: tuple[tuple[str, str], ...] = ()
    if language == "go" and decided:
        # The `if` a deleted setter empties goes with it, and so do the table
        # rows that relied on a default that is the removed branch.
        live_lines = [
            (line, kind)
            for line, kind in lines
            if not any(t.start_byte <= line.start_byte and line.end_byte <= t.end_byte for t, _, _ in tests)
        ]
        settled = go_defaults.settle(root, live_lines, dict(decided), treatment, flag_key, removed_default)
        lines = [entry for entry in lines if entry not in live_lines] + settled.lines
        rows, relied = settled.rows, settled.relied
        table_fields = settled.fields
    # A table-driven stub: the rows of the removed value go, the stub goes, and
    # the field is offered to `go_table_fields`. Only in a unit that is
    # otherwise silent about the read (no other stub, verification or
    # unprovable line), and never when every row would go.
    table_rows: list[tuple[Node, str]] = []
    for statement, found, unit in table_stubs:
        if sum(u is unit for _, _, u in table_stubs) > 1:  # identity: units of one dict
            continue  # two stubs of the key in one test: which one answers is the library's call
        if unit.unprovable or unit.stubs or unit.verifications or any(
            t.start_byte <= statement.start_byte and statement.end_byte <= t.end_byte for t, _, _ in tests
        ):
            continue
        doomed = [(row, label) for row, value, label in found.rows if value != treatment]
        if len(doomed) == len(found.rows):
            continue
        lines.append((statement, STUB))
        table_rows += [(r, label) for r, label in doomed if all(r.id != o.id for o, _ in table_rows)]
        table_fields = (*table_fields, (found.function, found.field))
    extra = list(extra)
    # A pin whose every call keeps its test still edits: the parameter, the
    # arguments and a construction's literal.
    if not lines and not tests and not extra and not phases and not raw and not live and not table_rows:
        return source, []
    spans: list[tuple[int, int, Removal | None]] = []
    for row, label in table_rows:
        start, end = _line_span(row, data)
        comma = re.match(rb"[ \t]*,", data[end:])
        spans.append((start, end + (comma.end() if comma else 0), Removal(TEST, label)))
    for row, label in rows:
        if any(t.start_byte <= row.start_byte and row.end_byte <= t.end_byte for t, _, _ in tests):
            continue
        start, end = _line_span(row, data)
        comma = re.match(rb"[ \t]*,", data[end:])
        spans.append((start, end + (comma.end() if comma else 0), Removal(DEFAULT_ROW, label)))
    for test, name, kind in tests:
        spans.append((_with_leading_comments(test, data), test.end_byte, Removal(kind, name)))
    spans += [p for p in phases if not any(t.start_byte <= p[0] and p[1] <= t.end_byte for t, _, _ in tests)]
    for line, kind in lines:
        if any(t.start_byte <= line.start_byte and line.end_byte <= t.end_byte for t, _, _ in tests):
            continue
        if any(start <= line.start_byte and line.end_byte <= end for start, end, _ in phases):
            continue
        text = " ".join(_text(line, data).split())
        pinned = (
            _pinned_stub(line, data, class_pins[0], treatment, flag_key, class_pins[2][0] if class_pins[2] else None)
            if pin_kept and kind == STUB
            else None
        )
        if pinned is not None:
            spans.append((line.start_byte, line.end_byte, pinned))
            pinned_rows.append(Removal(PINNED_STUB, " ".join(unpin(pinned).split())))
            continue
        spans.append((*_line_span(line, data), Removal(kind, text)))
    spans += [(start, end, None) for start, end in raw]
    kept_literal = "true" if treatment else "false"
    spans += [
        (constructed[statement.id].start_byte, constructed[statement.id].end_byte, kept_literal)
        for statement, _, _ in live
        if statement.id in constructed
    ]
    # A shared helper the parameter was passed on to builds the same fake.
    spans += [(start, end, kept_literal) for _, pin, _ in live for start, end in pin.forwards]
    spans += extra
    spans.sort(key=lambda span: (span[0], -span[1]))
    replaced: list[Removal] = []
    if language == "ruby":
        outermost = _outermost_spans(spans)
        if outermost is None:
            return source, []
        spans, replaced = ruby_cuts.settle(outermost, root, data)
        if not spans:
            return source, []
    result = source
    # Last first, so every earlier span's offsets still hold. A line and a test
    # take the same treatment: whole lines, plus the blank line that would be
    # left directly inside a brace or doubled up. A pin's parameter and
    # arguments are cut exactly.
    for start, end, removal in reversed(spans):
        if removal is None or isinstance(removal, str):
            # A cut, or a pinned construction's parameter given the kept literal.
            encoded = result.encode("utf-8")
            result = (encoded[:start] + (removal or "").encode("utf-8") + encoded[end:]).decode("utf-8")
            continue
        result = unused._delete_method(
            result, unused.Candidate(removal.text, start, end, removal.kind, removal.text)
        )
    if table_fields:
        result = go_table_fields.drop(result, table_fields)
    # This pass's own guard. Gate 1 judges the engine's rewrite of these files
    # from THIS output, not from the customer's text — its differential checks
    # read a deliberately deleted test as a fold that lost something (Go's `if`
    # initializer count, say) — so the one thing it can no longer see, whether
    # the deletion itself still parses, is asked here.
    if _parse_errors(profile.parse(result, language)) > _parse_errors(root):
        return source, []
    # One phase cut around a statement it keeps is two spans sharing ONE row,
    # so collapse by identity only: two tests deleting the same line are two
    # equal rows, and stay two.
    removals: list[Removal] = []
    for _, _, removal in spans:
        if isinstance(removal, Removal) and not any(removal is listed for listed in removals):  # identity: removals of one list
            removals.append(removal)
    removals += replaced
    removals += [Removal(RELIED_ON_DEFAULT, label) for label in relied]
    removals += pinned_rows
    return result, removals + [_pin_removal(root, data, pin, deleted) for pin in _with_chained(root, data, live)] + [
        Removal(
            TEST_ROWS,
            f"{theory.name}: {sum(v != kept for _, _, v in theory.rows)} of {len(theory.rows)} rows removed, "
            f"and parameter `{_text(theory.parameter.child_by_field_name('name'), data)}`",
        )
        for theory, kept in _cut_theories(root, data, live, deleted, treatment, theory_writes)
    ] + [
        Removal(REBUILT, f"{name or 'line'} (line {call.start_point[0] + 1})")
        for call, name in rebuilt
        if not any(t.start_byte <= call.start_byte < t.end_byte for t in deleted)
    ]


def _outermost_spans(spans: list[tuple]) -> list[tuple] | None:
    """``spans`` (sorted by start, longest first) without those another one
    holds: every source of deletions is cut once. ``None`` when two only
    partly overlap, since cutting one would move the other's bytes."""
    kept: list[tuple] = []
    for span in spans:
        if kept and span[0] < kept[-1][1]:
            if span[1] > kept[-1][1]:
                return None
            continue
        kept.append(span)
    return kept


def _cs_class_pins(
    data: bytes,
    root: Node,
    statements: list[Node],
    patterns: list[tuple[str, re.Pattern[str]]],
    treatment: bool,
    admits: Callable[[str], bool] | None,
    class_pins: tuple[re.Pattern[str], re.Pattern[str], tuple[str, str] | None],
    pin_kept: bool = False,
    flag_key: str = "",
) -> tuple[list[Node], list[tuple[int, int, Removal | str]], list[Removal]]:
    """``(statements left to judge, spans decided, stubs pinned)``: the tests
    a C# setup or helper stub of the removed value runs before, and those
    stubs, each kept answering the kept literal under ``pin_kept``
    (:func:`_pinned_stub`)."""
    from flag_cleanup import cs_class_pins

    read: list[cs_class_pins.Statement] = []
    for statement in statements:
        text = _text(statement, data)
        kind, value, groups = _recognise(text, patterns)
        if kind in (STUB, VERIFICATION) and admits is not None and not admits(text):
            kind = None
        literal = (value == "true") if kind == STUB and groups.get("param") is None and value is not None else None
        read.append(cs_class_pins.Statement(statement, kind, literal))
    mention, key, checkout = class_pins
    decided, doomed, lines = cs_class_pins.decide(
        root, data, read, treatment, mention, key, checkout,
        lambda node: _csharp_any_test(node, data),
        lambda node: _text(node.child_by_field_name("name"), data),
    )
    if not decided and not doomed:
        return statements, [], []
    spans: list[tuple[int, int, Removal | str]] = [
        (_with_leading_comments(test, data), test.end_byte, Removal(TEST, name)) for test, name in doomed
    ]
    pinned_rows: list[Removal] = []
    for line in lines:
        pinned = _pinned_stub(line, data, mention, treatment, flag_key, checkout[0] if checkout else None) if pin_kept else None
        if pinned is None:
            spans.append((*_line_span(line, data), Removal(STUB, " ".join(_text(line, data).split()))))
        else:
            spans.append((line.start_byte, line.end_byte, pinned))
            pinned_rows.append(Removal(PINNED_STUB, " ".join(unpin(pinned).split())))
    return [s for s in statements if s.id not in decided], spans, pinned_rows


#: What a test phase may not hold: a jump out of it, a label into it, or a
#: local function the rest of its block may call.
_PHASE_JUMPS = frozenset(
    {"return_statement", "yield_statement", "goto_statement", "labeled_statement", "local_function_statement"}
)
#: Scopes whose declarations stay inside them.
_PHASE_SCOPES = frozenset(
    {"block", "lambda_expression", "anonymous_method_expression", "using_statement", "for_statement",
     "foreach_statement", "catch_clause", "switch_section", "local_function_statement"}
)


def _knob_key(statement: Node, data: bytes) -> str:
    """``host.Fake.Knob`` of a knob write, whitespace dropped."""
    return "".join(_text(statement, data).split()).rsplit("=", 1)[0]


def _declared_in_block_scope(statement: Node, data: bytes) -> set[str]:
    """The names ``statement``, a statement of a block, declares into that
    block: a local's, or a pattern or ``out`` variable's outside any nested
    scope (C# gives those the enclosing block)."""
    if statement.type == "local_declaration_statement":
        return {
            _text(n, data)
            for n in _walk(statement)
            if n.type == "identifier"
            and n.parent is not None
            and (
                (n.parent.type == "variable_declarator" and n.parent.child_by_field_name("name") == n)
                or n.parent.type == "tuple_pattern"
            )
        }
    found: set[str] = set()
    stack = list(statement.children)
    while stack:
        node = stack.pop()
        if node.type in _PHASE_SCOPES:
            continue
        if node.type == "identifier" and node.parent is not None and (
            node.parent.type.endswith("_designation") or node.parent.type == "declaration_expression"
        ):
            found.add(_text(node, data))
        stack.extend(node.children)
    return found


#: Where an initializer's ``Name = value`` names a member of the object being
#: built. An array's initializer (``new[] { x = 1 }``, ``int[] a = { … }``)
#: assigns the local ``x`` instead.
_OBJECT_CREATIONS = frozenset({"object_creation_expression", "implicit_object_creation_expression"})


def _written(node: Node, data: bytes) -> set[str]:
    """Names ``node`` writes: an assignment's target, an increment's
    operand, a ``ref``/``out`` argument. An object initializer's ``Member =
    …`` (``new T { Member = … }``) sets the new object's member, which is no
    name in scope."""
    found: set[str] = set()
    for n in _walk(node):
        target = None
        if (
            n.type == "assignment_expression"
            and n.parent is not None
            and n.parent.type == "initializer_expression"
            and n.parent.parent is not None
            and n.parent.parent.type in _OBJECT_CREATIONS
        ):
            continue
        if n.type == "assignment_expression":
            target = n.child_by_field_name("left")
        elif n.type in ("postfix_unary_expression", "prefix_unary_expression") and any(
            _text(c, data) in ("++", "--") for c in n.children
        ):
            target = n.named_children[0] if n.named_children else None
        elif n.type == "argument" and any(not c.is_named and _text(c, data) in ("ref", "out") for c in n.children):
            target = n.named_children[-1] if n.named_children else None
        if target is not None and target.type == "identifier":
            found.add(_text(target, data))
    return found


def _phase_independent(test: Node, phase: list[Node], data: bytes) -> bool:
    """Whether deleting ``phase`` leaves the rest of ``test`` compiling as it
    did: no name the phase writes is read outside it (CS0165, or a changed
    value), no local declared before it is used only inside it (CS0168,
    CS0219), and an ``await`` in it is not the test's last (CS1998)."""
    start, end = phase[0].start_byte, phase[-1].end_byte

    def outside(n: Node) -> bool:
        return not (start <= n.start_byte < end)

    words = [n for n in _walk(test) if n.type == "identifier"]
    written = set().union(*(_written(c, data) for c in phase))
    if any(outside(n) and _text(n, data) in written for n in words):
        return False
    for n in words:
        parent = n.parent
        if (
            parent is not None
            and parent.type == "variable_declarator"
            and parent.child_by_field_name("name") == n
            and n.end_byte <= start
        ):
            name = _text(n, data)
            uses = [w for w in words if w != n and _text(w, data) == name]
            if uses and all(not outside(w) for w in uses):
                return False
    awaits = [n for n in _walk(test) if n.type == "await_expression"]
    return not awaits or any(outside(n) for n in awaits)


def _phases(
    unit: _Unit, treatment: bool, doubles: list[Node], data: bytes, checkout: tuple[str, str] | None = None
) -> list[tuple[int, int, Removal]] | None:
    """The spans of a C# test that run with a fake's knob at the removed
    value, when the test writes it there part-way through: each
    removed-value write is followed, in the same block and with no other
    double between, by a write of the kept value to the same
    ``host.Fake.Knob`` -- or by nothing, when it is a statement of the
    test's own body. The statements from the removed-value write up to the
    kept-value one (or the body's end) are the test's removed-value phase,
    and go; a kept-value write goes as a stub. A phase that holds a jump or
    a label, or declares a name a later statement of its block reads, is
    not deleted: ``None``, and the test stays whole."""
    if any(s.id not in {w.id for w in unit.knob_writes} for s, _ in unit.stubs):
        return None
    found: list[tuple[int, int, Removal]] = []
    order = sorted(doubles, key=lambda n: n.start_byte)
    for construction, value in unit.built:
        if value == treatment:
            continue
        cut = _construction_phase(unit, construction, treatment, order, data, checkout)
        if cut is None:
            return None
        found += cut
    for write, value in unit.stubs:
        if value == treatment:
            continue
        later = [n for n in order if n.start_byte >= write.end_byte]
        back = later[0] if later else None
        body = unit.test.child_by_field_name("body") if unit.test is not None else None
        if write.parent is None:
            return None
        if back is None or not (unit.test.start_byte <= back.start_byte < unit.test.end_byte):
            # Nothing sets it back: the rest of the test's own body runs at
            # the removed value.
            if body is None or write.parent.id != body.id:
                return None
            end = body.end_byte
        elif (
            back.parent is None
            or back.parent.id != write.parent.id
            or not any(s.id == back.id and v == treatment for s, v in unit.stubs)
            or _knob_key(back, data) != _knob_key(write, data)
        ):
            return None
        else:
            end = back.start_byte
        siblings = [c for c in write.parent.named_children if "comment" not in c.type]
        phase = [c for c in siblings if write.start_byte <= c.start_byte and c.end_byte <= end]
        after = [c for c in siblings if c.start_byte >= end]
        if any(n.type in _PHASE_JUMPS for c in phase for n in _walk(c)):
            return None
        declared = set().union(*(_declared_in_block_scope(c, data) for c in phase))
        if any(
            n.type == "identifier" and _text(n, data) in declared for c in after for n in _walk(c)
        ):
            return None
        if not _phase_independent(unit.test, phase, data):
            return None
        text = " ".join(_text(write, data).split())
        found.append((_with_leading_comments(write, data), phase[-1].end_byte, Removal(TEST_PHASE, f"{unit.name}: {text}")))
    return found or None


def _construction_start(construction: Node, data: bytes) -> tuple[Node, str, Node] | None:
    """``(statement, local, literal)`` when ``construction`` is the whole
    initializer of ``var local = new Fake(…)``, a statement of its test's
    own body, built with a ``bool`` literal: such a construction may start
    a removed-value phase (:func:`_construction_phase`)."""
    declarator = construction.parent
    while declarator is not None and declarator.type == "equals_value_clause":
        declarator = declarator.parent
    declaration = declarator.parent if declarator is not None and declarator.type == "variable_declarator" else None
    statement = declaration.parent if declaration is not None and declaration.type == "variable_declaration" else None
    if statement is None or statement.type != "local_declaration_statement" or len(
        [d for d in declaration.named_children if d.type == "variable_declarator"]
    ) != 1:
        return None
    if any(c.type == "modifier" or (not c.is_named and _text(c, data) in ("using", "await")) for c in statement.children):
        return None
    name = declarator.child_by_field_name("name")
    literal = next((n for n in _walk(construction) if n.type == "boolean_literal"), None)
    if name is None or literal is None or statement.parent is None or statement.parent.type != "block":
        return None
    method = statement.parent.parent
    if method is None or method.type != "method_declaration":
        return None
    return statement, _text(name, data), literal


def _local_value(statement: Node) -> Node | None:
    """The initializer of a one-declarator, non-``using`` local declaration."""
    declaration = next((c for c in statement.named_children if c.type == "variable_declaration"), None)
    declarators = [d for d in declaration.named_children if d.type == "variable_declarator"] if declaration else []
    if len(declarators) != 1 or any(not c.is_named and c.type in ("using", "await") for c in statement.children):
        return None
    name = declarators[0].child_by_field_name("name")
    values = [c for c in declarators[0].named_children if name is None or c.id != name.id]
    while values and values[-1].type == "equals_value_clause":
        values = list(values[-1].named_children)
    return values[-1] if values else None


#: Constant values a kept local may be built of.
_KEPT_CONSTANTS = frozenset(
    {"boolean_literal", "integer_literal", "real_literal", "character_literal", "string_literal",
     "verbatim_string_literal", "raw_string_literal", "null_literal"}
)


def _kept_building(value: Node, repo_dir: str, path: str) -> bool:
    """Whether evaluating ``value``, kept inside a cut removed-value phase,
    runs nothing that could observe the fake: a name, a constant, a static
    member of a type (``NullLogger<T>.Instance``), a value's field or
    auto-property, or a construction of a class whose constructors only
    assign (:func:`ctor_param_csharp._plain_construction`) from such
    arguments. Anything else may compute from the removed value, and then the
    rest of the test, run at the kept one, would assert something else."""
    from flag_cleanup import ctor_param_csharp
    from flag_cleanup import wrapper_csharp as wc

    kind = value.type
    if kind in _KEPT_CONSTANTS or kind == "identifier":
        return True
    if kind == "object_creation_expression":
        arguments = value.child_by_field_name("arguments")
        items = [a for a in arguments.named_children if a.type == "argument"] if arguments is not None else []
        return ctor_param_csharp._plain_construction(value, repo_dir, path) and all(
            (e := ctor_param_csharp._expression(a)) is not None and _kept_building(e, repo_dir, path) for a in items
        )
    if kind != "member_access_expression":
        return False
    receiver = value.child_by_field_name("expression")
    member = value.child_by_field_name("name")
    if receiver is None or member is None or member.type != "identifier":
        return False
    readers = wc._Readers(repo_dir)
    if receiver.type in ("generic_name", "predefined_type") or (
        receiver.type == "identifier" and wc._binding(receiver, receiver.text.decode("utf-8", "replace"), readers, path) is None
    ):
        return True  # a static member of a type: nothing reaches a fake just built plainly
    typed = wc._static_type(receiver, readers, path)
    found = wc._checkout_type(typed, readers) if typed is not None else None
    if found is None or not _kept_building(receiver, repo_dir, path):
        return False
    declaration, _ = found
    body = declaration.child_by_field_name("body")
    name = member.text.decode("utf-8", "replace")
    members = list(body.named_children) if body is not None else []
    fields = {f for m in members if m.type == "field_declaration" for f in ctor_param_csharp._field_names(m)}
    for m in members:
        if m.type == "field_declaration" and name in fields:
            return True
        if m.type == "property_declaration" and wc._name_of(m) == name:
            return ctor_param_csharp._auto_property(m) or _stored_getter(m, fields)
    return False


def _stored_getter(property_node: Node, fields: set[str]) -> bool:
    """Whether reading ``property_node`` runs nothing but a read of its own
    type's fields: its getter is one expression of those fields, constants,
    ``??`` and ``throw`` (``public T X => _x ?? throw new …;``). A throw
    yields no value, so what it builds cannot reach the kept local."""
    expression = None
    value = property_node.child_by_field_name("value")
    if value is not None and value.type == "arrow_expression_clause":
        expression = value.named_children[0] if value.named_children else None
    else:
        accessors = next((c for c in property_node.named_children if c.type == "accessor_list"), None)
        getters = [
            a for a in (accessors.named_children if accessors is not None else ())
            if a.type == "accessor_declaration" and any(not c.is_named and c.type == "get" for c in a.children)
        ]
        if len(getters) != 1:
            return False
        arrow = next((c for c in getters[0].named_children if c.type == "arrow_expression_clause"), None)
        block = next((c for c in getters[0].named_children if c.type == "block"), None)
        if arrow is not None:
            expression = arrow.named_children[0] if arrow.named_children else None
        elif block is not None:
            statements = [c for c in block.named_children if "comment" not in c.type]
            if len(statements) == 1 and statements[0].type == "return_statement":
                expression = statements[0].named_children[0] if statements[0].named_children else None
    return expression is not None and _stored_read(expression, fields)


def _stored_read(node: Node, fields: set[str]) -> bool:
    kind = node.type
    if kind in _KEPT_CONSTANTS or kind == "throw_expression":
        return True
    if kind == "identifier":
        return node.text.decode("utf-8", "replace") in fields
    if kind == "member_access_expression":
        receiver = node.child_by_field_name("expression")
        name = node.child_by_field_name("name")
        return (
            receiver is not None and receiver.type == "this_expression"
            and name is not None and name.text.decode("utf-8", "replace") in fields
        )
    if kind in ("parenthesized_expression", "postfix_unary_expression"):
        return bool(node.named_children) and _stored_read(node.named_children[0], fields)
    if kind == "binary_expression":
        operator = node.child_by_field_name("operator")
        left, right = node.child_by_field_name("left"), node.child_by_field_name("right")
        return (
            operator is not None and operator.type == "??"
            and left is not None and right is not None
            and _stored_read(left, fields) and _stored_read(right, fields)
        )
    return False


def _construction_phase(
    unit: _Unit,
    construction: Node,
    treatment: bool,
    order: list[Node],
    data: bytes,
    checkout: tuple[str, str] | None = None,
) -> list[tuple[int, int, Removal | str]] | None:
    """The edits that cut the removed-value phase a construction starts:
    ``var gate = new Fake(enabled: false); …; gate.Enabled = true;``. The
    construction takes the kept literal; the statements up to the kept-value
    write of the same local's knob go, but for a local declaration read after
    them whose initializer only builds objects (:data:`_KEPT_BUILDING`); the
    write goes as a stub. ``None`` when the shape is anything else, or what
    goes is not independent of the rest (:func:`_phase_independent`)."""
    from flag_cleanup import ctor_param_csharp

    start = _construction_start(construction, data)
    if start is None or unit.test is None or checkout is None:
        return None
    repo_dir, path = checkout
    # A fake whose construction runs code may have handed itself on already.
    if not ctor_param_csharp._plain_construction(construction, repo_dir, path):
        return None
    statement, local, literal = start
    later = [n for n in order if n.start_byte >= statement.end_byte]
    back = later[0] if later else None
    if (
        back is None
        or back.parent is None
        or back.parent.id != statement.parent.id
        or not any(s.id == back.id and v == treatment for s, v in unit.stubs)
        or not _knob_key(back, data).startswith(local + ".")
    ):
        return None
    siblings = [c for c in statement.parent.named_children if "comment" not in c.type]
    between = [c for c in siblings if statement.end_byte <= c.start_byte and c.end_byte <= back.start_byte]
    after = [c for c in siblings if c.start_byte >= back.end_byte]
    read_after = {_text(n, data) for c in after for n in _walk(c) if n.type == "identifier"}
    kept = [
        c for c in between
        if c.type == "local_declaration_statement"
        and _declared_in_block_scope(c, data) & read_after
        and (value := _local_value(c)) is not None
        and _kept_building(value, repo_dir, path)
    ]
    cut = [c for c in between if c not in kept]
    if any(n.type in _PHASE_JUMPS for c in cut for n in _walk(c)):
        return None
    declared = set().union(*(_declared_in_block_scope(c, data) for c in cut)) if cut else set()
    if any(n.type == "identifier" and _text(n, data) in declared for c in (*kept, *after) for n in _walk(c)):
        return None
    if cut and not _phase_independent(unit.test, cut, data):
        return None
    kept_literal = "true" if treatment else "false"
    text = " ".join(_text(statement, data).split())
    removal = Removal(TEST_PHASE, f"{unit.name}: {text}")
    edits: list[tuple[int, int, Removal | str]] = [(literal.start_byte, literal.end_byte, kept_literal)]
    runs: list[list[Node]] = []
    for c in cut:
        if runs and siblings.index(c) == siblings.index(runs[-1][-1]) + 1:
            runs[-1].append(c)
        else:
            runs.append([c])
    edits += [(_with_leading_comments(run[0], data), run[-1].end_byte, removal) for run in runs]
    return edits


def _with_chained(
    root: Node, data: bytes, live: list[tuple[Node, cs_param_pins.CsPin, _Unit]]
) -> list[cs_param_pins.CsPin]:
    """Each pin in ``live``, and after it each helper its calls pass the
    parameter on to (:func:`cs_param_pins.chained`), once."""
    found: list[cs_param_pins.CsPin] = []
    for _, pin, _ in live:
        for each in (pin, *cs_param_pins.chained(root, data, pin)):
            if all((p.method_start, p.parameter) != (each.method_start, each.parameter) for p in found):
                found.append(each)
    return found


def _pin_removal(root: Node, data: bytes, pin: cs_param_pins.CsPin, deleted: list[Node]) -> Removal:
    """The pull request's row for one pin: the helper as declared, and the
    calls that lost the argument. A call in a deleted test went with it, and
    one passing nothing kept its text, so neither is counted."""
    method = next(n for n in _walk(root) if n.type == "method_declaration" and n.start_byte == pin.method_start)
    listed = method.child_by_field_name("parameters")
    signature = " ".join(f"{pin.method}{_text(listed, data)}".split())
    _, *arguments = cs_param_pins.edits(root, data, pin) or [None]
    cut = sum(
        1 for start, end in arguments if not any(t.start_byte <= start and end <= t.end_byte for t in deleted)
    )
    said = (
        f"removed from {cut} call{'' if cut == 1 else 's'}" if cut else "removed; no remaining call passed it"
    )
    return Removal(PINNED_PARAMETER, f"{code_span(signature)}: parameter `{pin.parameter}` {said}")


def code_span(text: str) -> str:
    """``text`` as a markdown code span its own backticks cannot break out
    of, for a report row that carries its own markup (a pin's signature, a
    sibling's returned expression)."""
    fence = "`" * (max((len(run) for run in re.findall(r"`+", text)), default=0) + 1)
    pad = " " if text.startswith("`") or text.endswith("`") else ""
    return f"{fence}{pad}{text}{pad}{fence}"


def _cut_theories(
    root: Node,
    data: bytes,
    live: list[tuple[Node, cs_param_pins.CsPin, _Unit]],
    deleted: list[Node],
    treatment: bool,
    theory_writes: list[tuple[Node, cs_param_pins.TheoryRows]] = (),
) -> list[tuple[cs_param_pins.TheoryRows, str]]:
    """``(theory, kept literal)`` for each ``[Theory]`` a pin in ``live``, or
    a knob write of its own parameter, cuts by its rows rather than deleting
    it."""
    kept = "true" if treatment else "false"
    found = [
        (theory, kept)
        for _, theory in theory_writes
        if not any(t.start_byte <= theory.method.start_byte < t.end_byte for t in deleted)
    ]
    for _, pin, _ in live:
        for call, value in cs_param_pins.calls(root, data, pin) or ():
            if value != cs_param_pins.ROWS or any(t.start_byte <= call.start_byte < t.end_byte for t in deleted):
                continue
            theory = cs_param_pins.theory_at(call, pin, data)
            if theory is not None:
                found.append((theory, kept))
    return found


def _pin_spans(
    root: Node,
    data: bytes,
    live: list[tuple[Node, cs_param_pins.CsPin, _Unit]],
    deleted: list[Node],
    treatment: bool,
    theory_writes: list[tuple[Node, cs_param_pins.TheoryRows]] = (),
) -> list[tuple[int, int]] | None:
    """Every byte span the pins in ``live`` cut: each parameter, each
    argument outside a deleted test, and a cut theory's rows, column and
    parameter."""
    spans: list[tuple[int, int]] = []
    for theory, kept in _cut_theories(root, data, live, deleted, treatment, theory_writes):
        cut = cs_param_pins.theory_spans(theory, data, kept)
        if not cut:
            return None
        spans += cut
    for pin in _with_chained(root, data, live):
        edits = cs_param_pins.edits(root, data, pin)
        if edits is None:
            return None
        parameter, *arguments = edits
        spans.append(parameter)
        spans += [
            (start, end)
            for start, end in arguments
            if not any(t.start_byte <= start and end <= t.end_byte for t in deleted)
        ]
    return spans


def _overlaps(raw: list[tuple[int, int]], tests, lines, data: bytes) -> bool:
    """Whether a cut shares a byte -- or a deleted line's whole line -- with
    any other edit."""
    whole = [unused._expand_to_whole_lines(data, _with_leading_comments(t, data), t.end_byte) for t, _, _ in tests]
    whole += [unused._expand_to_whole_lines(data, *_line_span(n, data)) for n, _ in lines]
    ordered = sorted(raw)
    if any(a[1] > b[0] for a, b in zip(ordered, ordered[1:])):
        return True
    return any(start < e and s < end for start, end in raw for s, e in whole)


def _parse_errors(root: Node) -> int:
    """ERROR and MISSING nodes. Read off the s-expression, because a MISSING
    node tree-sitter inserts at a token boundary is not always among any
    node's ``children`` — measured: a deletion that cut a Go `func` header in
    half parsed with ``has_error`` set and not one such node reachable by a
    walk."""
    sexp = str(root)
    return sexp.count("(ERROR") + sexp.count("(MISSING")


#: Mockito's stubber openers: ``doReturn(v).when(mock).read(…)`` and the rest.
_STUBBER_OPENERS = frozenset({"doReturn", "doThrow", "doAnswer", "doNothing", "doCallRealMethod"})
_STUBBER_WHENS = {"java": frozenset({"when"}), "kt": frozenset({"`when`", "whenever"})}


def _callee_name(call: Node, language: str) -> str | None:
    """The simple name a Java ``method_invocation`` or Kotlin ``call_expression`` calls."""
    if language == "java":
        if call.type != "method_invocation":
            return None
        name = call.child_by_field_name("name")
        return name.text.decode("utf-8", "replace") if name is not None else None
    if call.type != "call_expression" or not call.named_children:
        return None
    callee = call.named_children[0]
    if callee.type == "navigation_expression" and callee.named_children:
        callee = callee.named_children[-1]
    return callee.text.decode("utf-8", "replace") if callee.type == "identifier" else None


def stubber_mock(receiver: Node | None, language: str) -> Node | None:
    """The mock a Mockito stubber hands its read to, or None.

    ``doReturn(true).when(toggles).dialogOn()`` calls ``dialogOn`` on what
    ``when(toggles)`` returns: the stubber, recording a stub of ``toggles``.
    This returns the ``toggles`` node (a name, or ``this.name``) when
    ``receiver`` is such a ``when`` (Kotlin: `` `when` `` or ``whenever``, with
    or without type arguments) on a ``do…(…)`` opener, so the read is judged
    as a call on that mock, as in ``when(toggles.dialogOn())``.
    """
    if receiver is None or language not in _STUBBER_WHENS:
        return None
    if _callee_name(receiver, language) not in _STUBBER_WHENS[language]:
        return None
    if language == "java":
        opener = receiver.child_by_field_name("object")
        arguments = receiver.child_by_field_name("arguments")
        listed = [c for c in arguments.named_children if "comment" not in c.type] if arguments is not None else []
    else:
        callee = receiver.named_children[0]
        if callee.type != "navigation_expression" or len(callee.named_children) != 2:
            return None
        opener = callee.named_children[0]
        arguments = next((c for c in receiver.named_children if c.type == "value_arguments"), None)
        listed = [c for c in arguments.named_children if c.type == "value_argument"] if arguments is not None else []
        listed = [c.named_children[0] for c in listed if len(c.named_children) == 1]
    if opener is None or _callee_name(opener, language) not in _STUBBER_OPENERS or len(listed) != 1:
        return None
    mock = listed[0]
    if mock.type == "identifier":
        return mock
    if language == "java" and mock.type == "field_access":
        target = mock.child_by_field_name("object")
        return mock if target is not None and target.type == "this" else None
    if language == "kt" and mock.type == "navigation_expression" and len(mock.named_children) == 2:
        return mock if mock.named_children[0].type == "this_expression" and mock.named_children[1].type == "identifier" else None
    return None


def in_test_double(node: Node, data: bytes, language: str) -> bool:
    """Whether ``node`` sits in a statement of a mocking DSL.

    The statement is the nearest ancestor that is a direct child of one of the
    language's statement blocks. For Kotlin a bare ``when`` is the language's
    own keyword, never Mockito's (which Kotlin spells `` `when` `` or
    ``whenever``), so it does not count there.
    """
    profile = _PROFILES.get(language)
    if profile is None:
        return False
    statement = node
    while statement.parent is not None and not _holds_statements(statement.parent, profile, data):
        statement = statement.parent
    text = _text(statement, data)
    for match in _DSL.finditer(text):
        if language == "kt" and match.group(0) == "when":
            if text[max(0, match.start() - 1) : match.start()] != "`":
                continue
        return True
    return False


def _describes_read(text: str, mention: re.Pattern[str]) -> bool:
    return bool(mention.search(text)) and bool(_DSL.search(text))


#: A string literal (kept whole), or what a stub's text may hold that changes
#: nothing about it: a comment, or a trailing comma before a ``)``.
_STUB_NOISE = re.compile(
    r"(\"\"\"[\s\S]*?\"\"\"|\"(?:\\.|[^\"\\\n])*\"|'(?:\\.|[^'\\\n])*'|`(?:\\.|[^`\\])*`)"
    r"|/\*[\s\S]*?\*/|//[^\n]*|,(?=(?:\s|/\*[\s\S]*?\*/|//[^\n]*)*\))"
)


def _code_only(text: str) -> str:
    """``text`` without its comments and trailing commas, strings untouched:
    ``whenever(/* flag */ read,\n)`` reads as ``whenever( read)``."""
    return _STUB_NOISE.sub(lambda m: m.group(1) or ("" if m.group(0) == "," else " "), text)


def _recognise(
    text: str, patterns: list[tuple[str, re.Pattern[str]]]
) -> tuple[str | None, str | None, dict[str, str | None]]:
    body = " ".join(_code_only(text).split()).rstrip()
    body = body[:-1].rstrip() if body.endswith(";") else body
    for kind, pattern in patterns:
        match = pattern.fullmatch(body)
        if match is not None and _same_parameter(match):
            groups = match.groupdict()
            value = groups.get("value")
            return kind, _PENNANT_VALUES.get(value, value), groups
    return None, None, {}


def _enclosing_test(statement: Node, profile: _Profile, data: bytes) -> tuple[Node | None, str | None]:
    ancestor = statement.parent
    while ancestor is not None:
        name = profile.test_name(ancestor, data)
        if name is not None:
            return ancestor, name
        ancestor = ancestor.parent
    return None, None


def test_around(node: Node, data: bytes, language: str) -> str | None:
    """The name of the test method ``node`` sits in, or ``None``."""
    profile = _PROFILES.get(language)
    return _enclosing_test(node, profile, data)[1] if profile is not None else None


def _constructor_bodies(root: Node, data: bytes) -> list[Node]:
    """The expression body of each C# constructor that can be deleted with
    it (``public Tests() => _gate.Setup(…).Returns(true);``): a class's one
    instance constructor, with no parameters, initializer, attribute or
    comment, in a class that is not ``partial`` and has no primary
    constructor. The class's implicit constructor then does the same, less
    that statement. :func:`_line_span` deletes the whole constructor."""
    found = []
    for ctor in _walk(root):
        if ctor.type != "constructor_declaration":
            continue
        body = ctor.child_by_field_name("body")
        if body is None or body.type != "arrow_expression_clause":
            continue
        words = {_text(c, data) for c in ctor.children if c.type == "modifier"}
        parameters = ctor.child_by_field_name("parameters")
        owner = ctor.parent.parent if ctor.parent is not None else None
        if (
            words & {"static", "extern", "unsafe"}
            or parameters is None
            or parameters.named_children
            or any(c.type in ("attribute_list", "constructor_initializer") for c in ctor.children)
            or any("comment" in n.type for n in _walk(ctor))
            or owner is None
            or owner.type != "class_declaration"
            or any(c.type == "parameter_list" for c in owner.children)
            or "partial" in {_text(c, data) for c in owner.children if c.type == "modifier"}
        ):
            continue
        others = [
            m
            for m in ctor.parent.named_children
            if m.type == "constructor_declaration"
            and m.id != ctor.id
            and "static" not in {_text(c, data) for c in m.children if c.type == "modifier"}
        ]
        expressions = [c for c in body.named_children if "comment" not in c.type]
        if not others and len(expressions) == 1:
            found.append(expressions[0])
    return found


def _line_span(line: Node, data: bytes) -> tuple[int, int]:
    """What deleting the statement ``line`` deletes: the statement, or the
    whole constructor whose expression body it is (:func:`_constructor_bodies`)."""
    if line.parent is not None and line.parent.type == "arrow_expression_clause":
        ctor = line.parent.parent
        if ctor is not None and ctor.type == "constructor_declaration":
            return _with_leading_comments(ctor, data), ctor.end_byte
    return line.start_byte, line.end_byte


def _with_leading_comments(node: Node, data: bytes) -> int:
    """Reach back over comments that touch the test: a doc comment left above
    the next member would describe the wrong test."""
    start = node.start_byte
    previous = node.prev_sibling
    while (
        previous is not None
        and "comment" in previous.type
        and data[previous.end_byte : start].count(b"\n") == 1
        and not data[previous.end_byte : start].strip()
    ):
        start = previous.start_byte
        previous = previous.prev_sibling
    return start


def _code_text(node: Node, data: bytes) -> str:
    """``node``'s text with every comment inside it cut out."""
    comments: list[tuple[int, int]] = []
    stack = [node]
    while stack:
        current = stack.pop()
        if "comment" in current.type:
            comments.append((current.start_byte, current.end_byte))
            continue
        stack.extend(current.children)
    if not comments:
        return _text(node, data)
    pieces, at = [], node.start_byte
    for start, end in sorted(comments):
        pieces.append(data[at:start])
        at = max(at, end)
    pieces.append(data[at : node.end_byte])
    return b" ".join(pieces).decode("utf-8", "replace")


def _read_count(source: str, language: str, accessors: tuple[str, ...]) -> int:
    """Reads ``source`` PERFORMS: every call of a read, less those inside a
    statement of a mocking DSL, which describe a read rather than make one."""
    profile = _PROFILES[language]
    # Ruby may call a read with no parentheses: `flags.enabled? "key"`.
    opens = r"(?:\s*\(|[ \t]+['\":A-Z])" if language == "ruby" else r"\s*\("
    call = re.compile(rf"\b(?:{_reads(language, accessors, source)}){opens}")
    total = len(call.findall(source))
    # A Ruby, Python or PHP double names a read in a symbol or a string, or
    # by another method, and Ruby's `when` is the language's.
    if not total or language in ("ruby", "python", "php"):
        return total
    data = source.encode("utf-8")
    described = [
        node
        for node in _walk(profile.parse(source, language))
        if node.is_named
        and node.parent is not None
        and _holds_statements(node.parent, profile, data)
        # Code only: a comment saying "when" or "every" describes no mock, and
        # Go's `statement_list` spans a whole body, so one in a comment hid
        # every read of the function.
        and _DSL.search(_code_text(node, data))
        and call.search(_text(node, data))
    ]
    ids = {node.id for node in described}
    outer = set()
    for node in described:
        ancestor = node.parent
        while ancestor is not None:
            if ancestor.id in ids:
                outer.add(ancestor.id)
            ancestor = ancestor.parent
    return total - sum(
        len(call.findall(_text(node, data))) for node in described if node.id not in outer
    )


def jvm_key_names(repo_dir: str, flag_key: str) -> frozenset[str]:
    """The names any Java or Kotlin file of the checkout gives the flag's key:
    a constant or property initialised to it (``const val X = "k"``,
    ``static final String X = "k"``), or an enum entry constructed with it
    (``X("k")``), each bare (``X``) and qualified by every type the file
    declares (``Flags.X``). Loose on purpose, for :func:`undecided`: it only
    widens what counts as a stub of the read, and so only what refuses."""
    from flag_cleanup import source_index

    literal = re.escape(f'"{flag_key}"')
    # `const val X = "k"`, `val X: String = "k"`, `static final String X = "k"`:
    # a declaration, never a named argument (`f(key = "k")`).
    constant = re.compile(rf"\b(?:val|var|String)\s+([A-Za-z_$][\w$]*)\s*(?::\s*String\??\s*)?=\s*{literal}")
    # An entry starts a line or follows `{`, `,` or `;`, and is capitalised: a
    # call such as `eq("k")` or `isEnabled("k")` is not one.
    entry = re.compile(rf"(?:^|[{{,;])\s*([A-Z][\w$]*)\s*\(\s*{literal}\s*[,)]", re.MULTILINE)
    # `enum class X`, `data class X`, `object X`, Java's `enum X`.
    declared = re.compile(r"\b(?:class|object|interface|enum(?!\s+class\b))\s+([A-Za-z_$][\w$]*)")
    names: set[str] = set()
    for source in source_index.files(repo_dir, (".kt", ".kts", ".java"), with_ignored=True):
        try:
            text = Path(source.path).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if f'"{flag_key}"' not in text:
            continue
        found = {m.group(1) for m in constant.finditer(text)}
        if re.search(r"\benum\b", text):
            found |= {m.group(1) for m in entry.finditer(text)}
        owners = {m.group(1) for m in declared.finditer(text)}
        names |= found | {f"{owner}.{name}" for owner in owners for name in found}
    return frozenset(names)


def _spelled_names(key_names: Iterable[str]) -> str | None:
    """A regex for :func:`jvm_key_names`: ``Owner.NAME`` (a package before it,
    a ``Companion`` between), or ``NAME`` with no qualifier, then perhaps a
    member of it (``.key``, ``.getKey()``)."""
    qualified, bare = [], []
    for name in sorted(set(key_names), key=len, reverse=True):
        if "." in name:
            owner, member = name.rsplit(".", 1)
            qualified.append(rf"{re.escape(owner)}\s*\.\s*(?:Companion\s*\.\s*)?{re.escape(member)}")
        else:
            bare.append(re.escape(name))
    forms = []
    if qualified:
        forms.append(rf"(?<![\w$])(?:[\w$]+\s*\.\s*)*(?:{'|'.join(qualified)})")
    if bare:
        forms.append(rf"(?<![\w$.])(?:{'|'.join(bare)})")
    if not forms:
        return None
    return rf"(?:{'|'.join(forms)})(?![\w$])(?:\s*\.\s*[\w$]+(?:\(\s*\))?)?"


#: Matchers that take any argument: a stub through one answers for every key.
_ANY_ARGUMENT = re.compile(
    r"(?:[\w$]+\s*\.\s*)*(?:any|anyString|anyObject|anyOrNull|isA|notNull|nullable|anyVararg|allAny)"
    r"\s*(?:<[^<>()]*>)?\s*\((?:[^()]|\([^()]*\))*\)"
)
#: A stub's literal answer, in Mockito, BDDMockito, mockito-kotlin or MockK.
_LITERAL_ANSWER = re.compile(
    r"\b(?:thenReturn|willReturn|doReturn)\s*\(\s*(?P<call>true|false)\s*\)|\b(?:returns|doReturn)\s+(?P<infix>true|false)\b"
)


def _arguments_text(call: Node, data: bytes) -> str:
    arguments = next((c for c in call.children if c.type in ("argument_list", "value_arguments")), None)
    return _text(arguments, data)[1:-1] if arguments is not None else ""


def _top_level_arguments(text: str) -> list[str]:
    parts, depth, current = [], 0, ""
    for ch in text:
        if ch in "([{<":
            depth += 1
        elif ch in ")]}>":
            depth -= 1
        if ch == "," and depth == 0:
            parts.append(current)
            current = ""
            continue
        current += ch
    if current.strip():
        parts.append(current)
    return [p.strip() for p in parts]


def _without_untrusted_eq(text: str, source: str, language: str) -> str:
    """``text`` with the argument of every ``eq(…)`` that is not provably the
    library's blanked: the repository's own ``eq`` may make another key of it."""
    trusted = re.compile(rf"{jvm_matchers.eq_alternation(source, language)}\s*\(")
    out, index = [], 0
    for match in re.finditer(r"(?<![\w$])eq\s*\(", text):
        if match.start() < index:
            continue
        start = match.start()
        # The trusted spelling may begin before `eq` (`Mockito.eq(`).
        if any(t.end() == match.end() for t in trusted.finditer(text, max(0, start - 40), match.end())):
            continue
        depth, end = 0, len(text)
        for position in range(match.end() - 1, len(text)):
            depth += {"(": 1, ")": -1}.get(text[position], 0)
            if depth == 0:
                end = position
                break
        out.append(text[index : match.end()])
        out.append(" " * (end - match.end()))
        index = end
    out.append(text[index:])
    return "".join(out)


def undecided(
    source: str,
    language: str,
    flag_key: str,
    accessors: tuple[str, ...],
    key_texts: Iterable[str] = (),
    key_names: Iterable[str] = (),
    treatment: bool | None = None,
    folded_callees: Iterable[str] = (),
    *,
    repo_dir: str | None = None,
    originals: Mapping[str, str] | None = None,
) -> str | None:
    """A Java or Kotlin mocking statement of the flag's read still in ``source``
    after the run, collapsed to one line, or ``None``.

    Asked after the engine, of a run that folded a read. This pass deletes
    every stub its literal decides, so one left is undecided: a setup method's
    stub of the removed value, a test stubbing both values, a spelling no
    recogniser reads. With a literal key the engine then folds the read inside
    it and :func:`syntax._mock_stubbed_literals` refuses; keyed any other way
    the engine leaves the read alone, and nothing else would notice that the
    test now runs the other branch.

    A statement counts when it is a mocking DSL's, holds a real call of a read
    callee (not one spelled in a string), and either spells the key ANYWHERE in
    it (an ``eq``, a matcher lambda ``argThat { it == "k" }``, an answer
    ``thenAnswer(inv -> "k".equals(…))``, a constant or an enum entry of
    :func:`jvm_key_names`), or calls the read with nothing but any-argument
    matchers and answers the literal the flag no longer has (``treatment``),
    which pins every key, this one included, to the removed branch, through a
    callee whose calls the run removed (``folded_callees``). One
    answering the kept literal still runs the branch that stays; it is only
    reported (:mod:`flag_cleanup.wildcard_stubs`). Given ``repo_dir``, a Kotlin
    MockK one whose mock provably reaches no read of this flag, in the files
    as ``originals`` holds them before the run, stays as it is written
    (:mod:`flag_cleanup.jvm_mock_consumers`).
    An ``eq`` counts only when it is the library's (:mod:`jvm_matchers`): a
    stub beside the repository's own ``eq`` may name another key, and stays,
    reported, as the pass leaves it.
    """
    profile = _PROFILES.get(language)
    if profile is None or language not in ("java", "kt"):
        return None
    reads = _reads(language, accessors, source)
    read_names = set(reads.replace("\\", "").split("|"))
    if not re.search(rf"\b(?:{reads})\s*\(", source):
        return None
    data = source.encode("utf-8")
    root = profile.parse(source, language)
    consts = [k.name for k in key_const.key_consts(root, data, language, flag_key)]
    spellings = [re.escape(f'"{flag_key}"'), *(rf"(?<![\w$.]){re.escape(c)}(?![\w$])" for c in [*consts, *key_texts])]
    named = _spelled_names(key_names)
    if named:
        spellings.append(named)
    key = re.compile("|".join(spellings))
    reading = re.compile(rf"\b(?:{reads})\s*\(")

    def describes(text: str) -> bool:
        return bool(reading.search(text)) and bool(_DSL.search(text))

    for statement in _statements(root, data, profile, describes):
        text = _text(statement, data)
        if language == "kt" and not any(
            m.group(0) != "when" or text[max(0, m.start() - 1) : m.start()] == "`" for m in _DSL.finditer(text)
        ):
            continue  # Kotlin's bare `when` is the language's own (see :func:`in_test_double`).
        calls = [
            n for n in _walk(statement)
            if n.type in ("method_invocation", "call_expression") and _callee_name(n, language) in read_names
        ]
        if not calls:
            continue
        if key.search(_without_untrusted_eq(text, source, language)):
            return " ".join(text.split())
        answer = _LITERAL_ANSWER.search(text)
        removed = None if treatment is None else ("false" if treatment else "true")
        folded = set(folded_callees)
        if answer is not None and (answer.group("call") or answer.group("infix")) == removed and any(
            _callee_name(call, language) in folded
            and (arguments := _top_level_arguments(_arguments_text(call, data)))
            and all(_ANY_ARGUMENT.fullmatch(a) for a in arguments)
            for call in calls
        ):
            if language == "kt" and repo_dir is not None:
                from flag_cleanup import jvm_mock_consumers

                if jvm_mock_consumers.stub_is_unconsumed(
                    statement, data, source, repo_dir, flag_key, frozenset(read_names), originals or {}
                ):
                    continue
            return " ".join(text.split())
    return None


def folded_a_read(before: str, after: str, language: str, accessors: tuple[str, ...]) -> bool:
    """Whether the engine's rewrite ``before`` -> ``after`` removed a read.

    Asked of the engine's own summaries, whose "before" already has this
    pass's edits in it, so a deleted stub is not mistaken for a fold. And a
    stub the pass could NOT resolve, which the engine then folds
    (``sub.BoolVariation("k", …).Returns(v)`` becomes ``true.Returns(v)``), is
    not a fold either: :func:`_read_count` leaves out every read inside a
    mocking DSL's statement. Without that, a repository whose production read
    the rules cannot match had its tests resolved on the strength of the
    engine rewriting one of its other stubs. Counted as text otherwise, which
    the differential makes safe: a mention in a string or a comment is in
    both and cancels.

    An accessor named with its key's index travels as ``name[index]``, which no
    call spells: it is counted by its plain name, or a run whose only folded
    read was through it reads as one that folded none.
    """
    if language not in _PROFILES:
        return False
    accessors = tuple(rule_synthesis.plain_name(a) for a in accessors)
    return _read_count(after, language, accessors) < _read_count(before, language, accessors)


def performs_a_read(
    source: str, language: str, flag_key: str, accessors: tuple[str, ...], key_texts: Iterable[str] = ()
) -> bool:
    """Whether ``source`` reads ``flag_key`` outside a mocking DSL: what makes
    a pass over another language's tests of it a run that folds a read.
    ``key_texts`` are further spellings of the key there (:func:`cs_key_spellings`)."""
    if language not in _PROFILES:
        return False
    call = re.compile(rf"\b(?:{_reads(language, accessors, source)})\s*\(\s*{_key(flag_key, tuple(key_texts))}")
    return call.search(source) is not None and _read_count(source, language, accessors) > 0


def _read_exact(path: str) -> str:
    """The file's text with its line endings as they are: a CRLF file read
    through universal newlines and written back would come back LF."""
    with open(path, encoding="utf-8", newline="") as handle:
        return handle.read()


def _write_exact(path: str, text: str) -> None:
    with open(path, "w", encoding="utf-8", newline="") as handle:
        handle.write(text)


def _checkout_of(path: str) -> str:
    from flag_cleanup import source_index

    return source_index.checkout_root(os.path.dirname(os.path.abspath(path)))


@dataclass
class Prepass:
    """Applies :func:`resolve` to the candidate files and owns the undo."""

    language: str
    flag_key: str
    treatment: bool
    accessors: tuple[str, ...] = ()
    #: Resolve keyless wrappers' doubles instead of the SDK read's.
    wrapper: WrapperStub | None = None
    #: path (as handed to :meth:`apply`) -> the receivers proven to be a wrapper.
    receivers: dict[str, frozenset[str]] = field(default_factory=dict)
    #: path (as handed to :meth:`apply`) -> ``(test method, receiver)`` proven
    #: typed as a sibling there (:attr:`WrapperStub.siblings`). Per file and
    #: test: a name proven in one test says nothing about it in another.
    siblings: dict[str, frozenset[tuple[str, str]]] = field(default_factory=dict)
    #: C#, path (as handed to :meth:`apply`) -> the receivers proven typed as
    #: a test fake there, whose knob writes are resolved.
    knob_receivers: dict[str, frozenset[str]] = field(default_factory=dict)
    #: C#, path -> the fakes (:attr:`WrapperStub.sibling_owners`) whose simple
    #: name is proven to mean them there.
    owners: dict[str, frozenset[tuple[str, str, bool]]] = field(default_factory=dict)
    #: C#: the paths whose project is a test project, where the pins, knobs
    #: and constructions may be resolved (:attr:`WrapperStub.test_code`).
    test_code: frozenset[str] = frozenset()
    #: path (as handed to :meth:`apply`) -> wrapper name -> where a TypeScript
    #: test may stub it there.
    targets: dict[str, dict[str, StubTargets]] = field(default_factory=dict)
    #: path (as handed to :meth:`apply`) -> the key's spellings there through
    #: a constant of another file.
    key_texts: dict[str, frozenset[str]] = field(default_factory=dict)
    #: absolute path -> the customer's text before this pass touched it.
    originals: dict[str, str] = field(default_factory=dict)
    #: absolute path -> what was deleted there.
    removals: dict[str, list[Removal]] = field(default_factory=dict)
    #: absolute path -> the text this pass left, which is what the engine saw.
    edited: dict[str, str] = field(default_factory=dict)
    #: absolute path -> the spelling :meth:`apply` was handed it by.
    spelled: dict[str, str] = field(default_factory=dict)
    #: C#: the checkout, for a public test helper's calls in any file
    #: (:mod:`flag_cleanup.cs_shared_pins`).
    repo_dir: str | None = None
    #: Go: the registry default when it is the removed branch
    #: (:mod:`flag_cleanup.go_defaults`).
    removed_default: ts_tests.FlagDefault | None = None
    #: TypeScript and JavaScript: path -> where a test double answers the
    #: accessor by key (:mod:`flag_cleanup.ts_key_stubs`); C#: where a FakeItEasy
    #: specification of the read is left (:func:`csharp_specifications_left`).
    #: The run refuses.
    unresolved: dict[str, list[str]] = field(default_factory=dict)
    #: C#, the key's doubles: keep each stub line that would go, answering the
    #: kept literal (:func:`_pinned_stub`), because a read of the key outlives
    #: the run. Hidden from the engine until :meth:`unpin`.
    pin_kept: bool = False
    #: Python: what a waffle pin's key holds when it is no literal, over the
    #: checkout (:mod:`flag_cleanup.python_pin_keys`).
    pin_keys: PinKeys | None = None
    #: The absolute paths of the files holding a stub this pass pinned.
    pinned: set[str] = field(default_factory=set)

    def apply(self, paths: list[str]) -> None:
        forwards = self._forwards(paths)
        for path in paths:
            if self.language == "php":
                php_pennant_tests.reading(path)
            try:
                source = _read_exact(path)
            except (OSError, UnicodeDecodeError):
                continue
            wrapper = self.wrapper
            knob_receivers = None
            if wrapper is not None:
                wrapper = replace(
                    wrapper,
                    siblings=self.siblings.get(path, frozenset()),
                    sibling_owners=frozenset(
                        o for o in self.owners.get(path, ()) if o in wrapper.sibling_owners
                    ),
                    owner_defaults=wrapper.owner_defaults,
                    test_code=path in self.test_code,
                    forwards=forwards,
                )
                knob_receivers = self.knob_receivers.get(path, frozenset())
            if self.wrapper is None and self.language in _TS_LANGUAGES:
                from flag_cleanup import ts_key_stubs  # circular at import time

                left = ts_key_stubs.refusals(source, self.language, self.flag_key, self.accessors, path)
                if left:
                    self.unresolved[path] = left
            receiver_types = None
            if self.language == "csharp" and wrapper is None and self.accessors:
                from flag_cleanup import cs_stub_receivers, source_index

                declared = cs_stub_receivers.declaring_types(
                    source_index.checkout_root(os.path.dirname(os.path.abspath(path))), tuple(self.accessors)
                )
                receiver_types = declared or None  # none declared: a library's accessor, judged as before
            original = source
            settled: list[Removal] = []
            if self.language == "csharp" and wrapper is None and self.accessors:
                # A theory's rows choosing what a substituted service answers,
                # in a lambda no statement holds (:mod:`flag_cleanup.cs_theory_substitutes`).
                from flag_cleanup import cs_theory_substitutes

                source, settled = cs_theory_substitutes.resolve(
                    source, self.flag_key, self.treatment, self.accessors,
                    self.key_texts.get(path, frozenset()), _checkout_of(path), self.pin_kept,
                )
                # A test whose only subject is a gate attribute the run deletes
                # (:mod:`flag_cleanup.cs_gate_tests`).
                from flag_cleanup import cs_gate_tests

                source, gone = cs_gate_tests.resolve(
                    source, self.flag_key, self.treatment, self.accessors, _checkout_of(path)
                )
                settled = [*settled, *gone]
            resolved, removed = resolve(
                source, self.language, self.flag_key, self.treatment, self.accessors,
                receiver_types=receiver_types,
                receiver_root=(
                    source_index.checkout_root(os.path.dirname(os.path.abspath(path)))
                    if receiver_types is not None
                    else None
                ),
                cs_root=(
                    (_checkout_of(path), os.path.abspath(path))
                    if self.language == "csharp" and wrapper is None
                    else None
                ),
                key_texts=self.key_texts.get(path, frozenset()),
                wrapper=wrapper,
                receivers=self.receivers.get(path, frozenset()),
                knob_receivers=knob_receivers,
                targets=self.targets.get(path),
                checkout=(self.repo_dir, os.path.abspath(path)) if self.repo_dir is not None else None,
                removed_default=self.removed_default,
                pin_kept=self.pin_kept,
                independent=wrapper is not None and self.language in _TS_LANGUAGES and _independent(path),
                pin_keys=self.pin_keys,
            )
            if self.language == "go" and wrapper is None:
                from flag_cleanup import go_testify

                left = go_testify.left(
                    resolved, path, self.repo_dir, self.flag_key, tuple(self.accessors), self.key_texts.get(path, frozenset())
                )
                # A pin of an accepted in-memory store's setter the pass could not decide.
                left += go_setters.left_store_pins(
                    resolved, self.flag_key, self.key_texts.get(path, frozenset()), tuple(self.accessors)
                )
                if left:
                    self.unresolved[path] = left
            if self.language == "csharp" and wrapper is None:
                left = csharp_specifications_left(
                    resolved, self.flag_key, tuple(self.accessors), self.key_texts.get(path, frozenset()),
                    _checkout_key_names(os.path.dirname(os.path.abspath(path)), self.flag_key),
                )
                if left:
                    self.unresolved[path] = left
            removed = settled + removed
            if not removed:
                continue
            key = os.path.abspath(path)
            if any(r.kind == PINNED_STUB for r in removed):
                self.pinned.add(key)
            self.spelled[key] = path
            self.originals[key] = original
            self.removals[key] = removed
            self.edited[key] = resolved
            _write_exact(path, resolved)
        self._apply_shared(paths)

    def _shared_helpers(
        self, paths: list[str]
    ) -> tuple[dict[str, str], dict[str, dict[str, tuple[str, bool]]]] | None:
        """``(helpers, owners)`` for :mod:`flag_cleanup.cs_shared_pins`: the
        text of each test file in ``paths`` holding a proven fake, and those
        fakes; ``None`` when there are none."""
        wrapper = self.wrapper
        if self.language != "csharp" or wrapper is None or self.repo_dir is None or not wrapper.sibling_owners:
            return None
        helpers: dict[str, str] = {}
        owners: dict[str, dict[str, tuple[str, bool]]] = {}
        for path in paths:
            if path not in self.test_code:
                continue
            proven = {o: (k, p) for o, k, p in self.owners.get(path, ()) if (o, k, p) in wrapper.sibling_owners}
            if not proven:
                continue
            key = os.path.abspath(path)
            try:
                helpers[key] = self.edited.get(key) or _read_exact(path)
            except (OSError, UnicodeDecodeError):
                continue
            owners[key] = proven
        return (helpers, owners) if helpers else None

    def _forwards(self, paths: list[str]) -> frozenset[tuple[str, str, str, int]]:
        """The public helpers a private helper's pin may pass its parameter
        on to (:func:`flag_cleanup.cs_shared_pins.forwards`)."""
        from flag_cleanup import cs_shared_pins

        shared = self._shared_helpers(paths)
        if shared is None:
            return frozenset()
        return cs_shared_pins.forwards(self.repo_dir, *shared, dict(self.edited))

    def _apply_shared(self, paths: list[str]) -> None:
        """A public test helper's pins (:mod:`flag_cleanup.cs_shared_pins`):
        its calls may be in any file of the checkout, so they are made after
        every file's own pass, and all or none."""
        from flag_cleanup import cs_shared_pins

        shared = self._shared_helpers(paths)
        if shared is None:
            return
        helpers, owners = shared
        kept = "true" if self.treatment else "false"
        plan = cs_shared_pins.plan(self.repo_dir, helpers, owners, kept, dict(self.edited))
        if plan is None:
            return
        written: dict[str, tuple[str, str]] = {}
        for key, edits in plan.edits.items():
            try:
                base = self.edited.get(key) or _read_exact(key)
            except (OSError, UnicodeDecodeError):
                return
            new = cs_shared_pins.apply(base, edits)
            if new is None:
                return
            written[key] = (base, new)
        for key, (base, new) in written.items():
            self.spelled.setdefault(key, key)
            self.originals.setdefault(key, base)
            self.edited[key] = new
            _write_exact(key, new)
        for key, rows in plan.rows.items():
            self.spelled.setdefault(key, key)
            self.removals.setdefault(key, []).extend(Removal(kind, text) for kind, text in rows)

    def reapply(self, wrapper: WrapperStub) -> None:
        """Resolve every file this pass edited again, from the text it found
        there, with ``wrapper`` instead."""
        self.wrapper = wrapper
        paths = [self.spelled.get(path, path) for path in self.originals]
        for path in list(self.originals):
            _write_exact(path, self.originals.pop(path))
            self.removals.pop(path, None)
            self.edited.pop(path, None)
        self.apply(paths)

    def restore_all(self) -> None:
        for path, source in self.originals.items():
            _write_exact(path, source)

    def unpin(self, paths: set[str]) -> None:
        """Spell every pinned stub's read in ``paths`` (absolute: the files
        any pass pinned a stub in) as the customer wrote it again, on disk and
        in this pass's record, once the engine is done: anything judging the
        result then sees the stub as it stays."""
        for record in (self.originals, self.edited):
            for path, text in record.items():
                if path in paths and PIN_MARK in text:
                    record[path] = unpin(text)
        for path in paths:
            try:
                text = _read_exact(path)
            except (OSError, UnicodeDecodeError):
                continue
            if PIN_MARK in text:
                _write_exact(path, unpin(text))

    def withdraw(self, paths: Iterable[str]) -> None:
        """Undo this pass in ``paths`` and forget it there: a file the engine
        quarantined is reported as left untouched, so it must be."""
        for path in [os.path.abspath(p) for p in paths]:
            if path in self.originals:
                _write_exact(path, self.originals.pop(path))
                self.removals.pop(path, None)
                self.edited.pop(path, None)
                self.pinned.discard(path)

    def rebase(self, summaries, rewrite: Callable) -> list:
        """Summaries whose "before" is the customer's text, plus a summary for
        every file this pass edited and the engine left alone."""
        rebased = [
            rewrite(
                s.path,
                self.originals.get(os.path.abspath(s.path), s.original_content),
                s.content,
            )
            for s in summaries
        ]
        seen = {os.path.abspath(r.path) for r in rebased}
        for path, source in self.originals.items():
            if path not in seen:
                rebased.append(rewrite(path, source, _read_exact(path)))
        return rebased

    def gate_baseline(self, path: str, original: str) -> str:
        """What Gate 1 should compare ``path``'s result against: this pass's
        output where it edited the file, else ``original``."""
        return self.edited.get(os.path.abspath(path), original)

    def report(self, repo_dir: str) -> tuple[tuple[str, str, str], ...]:
        return tuple(
            (os.path.relpath(path, repo_dir), removal.kind, removal.text)
            for path in sorted(self.removals)
            for removal in self.removals[path]
        )


def mock_descriptions(source: str, flag_key: str, accessors: tuple[str, ...]) -> list[str]:
    """Every C# statement still DESCRIBING a read of ``flag_key`` to a mock —
    a ``Setup`` or ``Verify`` this pass could not resolve — whitespace-collapsed.

    For the pull request's caveat, after the removal: these are the test lines
    whose subject is a read that no longer happens. C# only, because it is the
    one language whose leftover stubs survive the fold; everywhere else a
    leftover stub is folded into a literal and the flag is refused.
    """
    profile = _PROFILES["csharp"]
    data = source.encode("utf-8")
    root = profile.parse(source, "csharp")
    consts = [k.name for k in key_const.key_consts(root, data, "csharp", flag_key)]
    mention = re.compile(rf"\b(?:{_reads('csharp', accessors, source)})\s*\(\s*{_key(flag_key, consts)}")
    found: list[str] = []
    for node in _walk(root):
        if not node.type.endswith("statement") or node.type == "block":
            continue
        if not _describes_read(_text(node, data), mention):
            continue
        if any(
            child.type.endswith("statement") and _describes_read(_text(child, data), mention)
            for child in _walk(node)
            if child.id != node.id
        ):
            continue
        found.append(" ".join(_text(node, data).split()))
    return sorted(set(found), key=found.index)


#: A verification that the read never happens, which holds once it is folded.
#: A Moq times argument that is itself a never form.
_NEVER_TIMES = re.compile(r"^(?:global\s*::\s*)?(?:Moq\s*\.\s*)?Times\s*\.\s*Never(?:\s*\(\s*\))?$")
#: A verification of every setup (``VerifyAll()``, a bare ``Verify()``):
#: a stub of the kept value it covers asserts that the read happens.
#: Anything that may verify every setup of a double: ``VerifyAll(`` in any
#: form (a ``MockRepository``'s, or the static ``Mock.VerifyAll(a, b)``), the
#: static ``Mock.Verify(…)``, a bare ``.Verify()``, or a ``MockRepository``
#: at all (whose ``Verify()`` may run in a base class's ``Dispose``).
_VERIFY_EVERY = re.compile(
    r"\bVerifyAll\s*\(|\bMock\s*\.\s*Verify\s*\(|\.\s*Verify\s*\(\s*\)|\bMockRepository\b"
)


def verifies_every(texts: Iterable[str]) -> bool:
    """Whether any of ``texts`` (every C# file of the checkout) may verify
    every setup of a double: see :data:`_VERIFY_EVERY`. A base class
    elsewhere can verify a test's doubles, so one file is not enough."""
    return any(_VERIFY_EVERY.search(text) for text in texts)


def _verifies_never(node: Node, data: bytes, reads: str) -> bool:
    """Whether the verification ``node`` asserts that the read never
    happens: Moq's ``Verify(…, Times.Never)`` whose last argument is itself
    a never form, or NSubstitute's ``x.DidNotReceive()`` chained straight
    into the read."""
    text = " ".join(_text(node, data).split())
    if re.search(rf"\bDidNotReceive\s*\(\s*\)\s*\.\s*(?:{reads})\s*\(", text) and not re.search(
        r"[?:]\s*\w[\w.]*\s*\.\s*DidNotReceive|DidNotReceive\s*\(\s*\)\s*:", text
    ):
        return True
    for call in (n for n in _walk(node) if n.type == "invocation_expression"):
        function = call.child_by_field_name("function")
        name = function.child_by_field_name("name") if function is not None and function.type == "member_access_expression" else None
        if name is None or _text(name, data) != "Verify":
            continue
        arguments = call.child_by_field_name("arguments")
        items = [a for a in (arguments.named_children if arguments is not None else []) if a.type == "argument"]
        if len(items) >= 2 and _NEVER_TIMES.match(" ".join(_text(items[-1], data).split())):
            return True
    return False


def cs_key_names(source: str, flag_key: str) -> frozenset[str]:
    """The names a C# file declares that hold ``flag_key`` for another file to
    spell: its string constants of that value, and an enum member named the key
    (always counted: a name equal to the key is the key's spelling whatever
    declares it)."""
    names = {flag_key} if re.fullmatch(r"[A-Za-z_]\w*", flag_key) else set()
    if f'"{flag_key}"' in source:
        root = _PROFILES["csharp"].parse(source, "csharp")
        names.update(k.name for k in key_const.key_consts(root, source.encode("utf-8"), "csharp", flag_key))
    return frozenset(names)


def cs_key_spellings(source: str, names: Iterable[str]) -> frozenset[str]:
    """How ``source`` spells one of ``names`` through its owner, as the read's
    argument: ``Keys.X``, ``nameof(Flags.X)``, ``Flags.X.ToString()``.

    Read off the text, owner unchecked: it only widens what
    :func:`live_leftovers` counts as a mock line of the read, which refuses."""
    ordered = sorted(set(names), key=len, reverse=True)
    if not ordered:
        return frozenset()
    member = "|".join(re.escape(n) for n in ordered)
    spelled = re.compile(
        rf"nameof\s*\(\s*(?:[A-Za-z_]\w*\s*\.\s*)+(?:{member})\s*\)"
        rf"|(?<![\w.])(?:[A-Za-z_]\w*\s*\.\s*)+(?:{member})(?!\w)(?:\s*\.\s*ToString\s*\(\s*\))?"
    )
    return frozenset(m.group(0) for m in spelled.finditer(source))


def live_leftovers(
    source: str,
    flag_key: str,
    accessors: tuple[str, ...],
    treatment: bool,
    verified: bool | None = None,
    key_texts: Iterable[str] = (),
) -> list[str]:
    """The C# mock lines still describing a read of ``flag_key`` that may
    make a test fail once the read is folded, whitespace-collapsed.

    What :func:`mock_descriptions` lists, and an expression-bodied member's
    body (``static void V(…) => c.Verify(…);``), which holds no statement.
    Two shapes are only mentions and are left out: a stub whose whole value
    is the kept literal (its test runs the kept branch either way), and a
    verification that the read never happens (``Times.Never``,
    ``DidNotReceive()``), which still holds. Anything else -- a stub of the
    removed value, of a variable or of a lambda, a verification that the
    read does happen, a shape no pattern reads -- may choose the branch this
    removal deletes, or assert a call that is gone.

    ``key_texts`` are the key's spellings through another file's constant or
    enum member (:func:`cs_key_spellings`): a Moq expression tree is no read of
    them, so no pass resolved its line."""
    profile = _PROFILES["csharp"]
    data = source.encode("utf-8")
    root = profile.parse(source, "csharp")
    consts = [k.name for k in key_const.key_consts(root, data, "csharp", flag_key)]
    reads = _reads("csharp", accessors, source)
    key = _key(flag_key, [*consts, *key_texts])
    mention = re.compile(rf"\b(?:{reads})\s*\(\s*{key}")
    patterns = [(kind, re.compile(pattern)) for kind, pattern in _csharp_patterns(reads, key)]
    kept = "true" if treatment else "false"
    # A file that verifies every setup asserts that a kept stub is used.
    # Whether a verification of every setup may run (the caller asks the
    # whole checkout; alone, this file).
    verified = bool(_VERIFY_EVERY.search(source)) if verified is None else verified

    def holder(node: Node) -> bool:
        if node.type == "arrow_expression_clause":
            return True
        return node.type.endswith("statement") and node.type != "block"

    found: list[str] = []
    for node in _walk(root):
        if not holder(node) or not _describes_read(_text(node, data), mention):
            continue
        if any(
            holder(child) and _describes_read(_text(child, data), mention)
            for child in _walk(node)
            if child.id != node.id
        ):
            continue
        text = " ".join(_text(node, data).split())
        body = text.removeprefix("=>").strip() if node.type == "arrow_expression_clause" else text
        kind, value, _groups = _recognise(body, patterns)
        if kind == STUB and value == kept and not verified and not re.search(r"\.\s*Verifiable\s*\(", body):
            continue
        if kind == VERIFICATION and _verifies_never(node, data, reads):
            continue
        found.append(text)
    return sorted(set(found), key=found.index)
