"""Delete a Ruby, PHP or Swift test the fold left asserting the removed value.

A flag read inside an assertion folds to a literal. When that makes the
assertion one that can only fail (``expect(true).to be(false)``,
``self::assertFalse(true)``, ``XCTAssertTrue(false)``), the test was about the
branch this removal deletes (:mod:`flag_cleanup.failing_assertions`). This pass
deletes the whole test (an RSpec ``it``/``specify``/``example``/``scenario``,
a minitest ``test_…`` method or ``test "…"`` block, a PHPUnit test method, an
XCTest ``test…`` method or a Swift Testing ``@Test`` function) when, and only
when, all of these hold:

* every statement of its body is either one of the assertions the fold made
  fail, or a statement in which no test framework's assertion vocabulary
  appears (nor in a helper of the same file it calls), so the test asserted
  nothing but the flag's value;
* each of those assertions is a whole statement directly in the test's body,
  never under a condition, a loop or another block;
* deleting it leaves no helper of the file unused: a ``let``/``subject``, a
  method or a function, or a data provider that nothing else names;
* the group it is in keeps a test. An RSpec ``describe``/``context`` that
  would be left without one goes too (and so on outwards), unless it is the
  file's outermost group. A group is left without a test only when nothing
  but ``let``/``subject``/hooks, methods and comments would remain in it:
  any other call (``its``, a blockless ``it "todo"``, a custom macro) counts
  as a test. A class or type that would be left with no test keeps the
  refusal. A test inside RSpec shared examples or a shared context is never
  deleted: every group that includes them would change;
* nothing else names it. A test's name (a method's, or the one ActiveSupport
  makes from a ``test "…"`` title) appearing anywhere else in the file, as
  code, a string or a comment (``@depends``, ``#[Depends]``, ``allTests``, a
  call from another test), keeps it; so does one in any other file of the
  checkout, which the caller checks (:attr:`Outcome.names`). An overriding
  test (``override func``, ``#[Override]``) is kept too;
* it is not skipped or pending (``xit``, ``skip``, ``pending``, a skipped
  group, ``@Test(.disabled)``), and neither it nor an emptied group defines a
  constant, a class or a module, which other examples may use.

A test that asserts something else as well goes whole too, under the same
conditions but the first, when every assertion the fold made fail is one of
these (:func:`_states_the_flag`):

* a whole statement directly in the test's body, never under a condition, a
  loop or another block;
* as written, its subject was the flag's own read (a call naming the flag's
  key), and its matcher compared that read with ``true`` or ``false``: RSpec
  ``expect(<read>).to be/eq/eql/equal(true|false)``, ``be_truthy``,
  ``be_falsey`` (and their ``not_to``/``to_not`` forms), Swift Testing
  ``#expect(<read> == true|false)`` and XCTest ``XCTAssertTrue``/``False``;
* the fold wrote the literal now in its place.

Such an assertion proves the test ran in the state this removal deletes (a
stub, a setting), so what else it asserts describes that state as well and
can fail too: deleting only the line would keep a test that no longer holds.
The pull request lists each such test with the assertion that decided it
(:data:`REMOVED_STATE_MIXED_TEST`).

Otherwise nothing is edited, and the run refuses the flag naming the
assertion, as it did before. The deletion is all or nothing per file: one
assertion that cannot be resolved keeps every test of that file.

Residue, by design: a helper defined in ANOTHER file that asserts under a
name outside the vocabulary below is taken for an action, not an assertion.
A comment directly above a deleted test goes with it, except a tool
directive (``rubocop:``, ``phpcs:``, ``swiftlint:``, ``@codeCoverageIgnore``
and the like), where taking the comments stops.
"""

from __future__ import annotations

import difflib
import re
from collections import Counter
from dataclasses import dataclass

from tree_sitter import Node

from flag_cleanup import failing_assertions, ruby_made_tests
from flag_cleanup.unused import _parse

LANGUAGES = frozenset({"ruby", "php", "swift"})
#: The ``bindings`` kind of a pull-request row naming a test this pass
#: deleted, by its title.
REMOVED_STATE_TEST = "removed-state test"
#: The ``bindings`` kind of a pull-request row naming a test this pass deleted
#: although it asserted other things too: its title, a newline, and the
#: assertions of the flag's read that showed it ran in the removed state, as
#: written, joined by ``"; "``.
REMOVED_STATE_MIXED_TEST = "removed-state mixed test"

#: RSpec, minitest and ActiveSupport calls that define one test.
_RB_TESTS = frozenset({
    "it", "specify", "example", "scenario", "test",
    "fit", "fspecify", "fexample", "fscenario",
    "xit", "xspecify", "xexample", "xscenario",
})
#: Calls that define a group of tests (receiverless, or on ``RSpec``).
_RB_GROUPS = frozenset({
    "describe", "context", "feature", "experiment",
    "fdescribe", "fcontext", "ffeature", "xdescribe", "xcontext", "xfeature",
})
#: Groups whose examples run wherever they are included.
_RB_SHARED = frozenset({"shared_examples", "shared_examples_for", "shared_context"})
#: Named helpers: ``let(:x)``, ``subject(:x)``.
_RB_NAMED = frozenset({"let", "let!", "subject", "subject!"})
#: What a group may still hold and be left without a test: helpers, hooks
#: (and methods and comments). Any other call in a group is taken for a test.
_RB_GROUP_HELPERS = _RB_NAMED | frozenset({"before", "after", "around"})
#: A test or group carrying one of these (as a call, ``:skip`` or ``skip:``)
#: is skipped or pending, and is not deleted.
_RB_SKIPS = frozenset({"skip", "pending"})
#: Hooks, in a group or a class: one that skips skips the tests it wraps.
_RB_HOOKS = frozenset({
    "before", "after", "around", "prepend_before", "append_before", "prepend_after",
    "append_after", "setup", "teardown",
})
#: What a group may hold that is neither a test nor a helper: left alone in a
#: group, an example-less shell, so the deletion is refused.
_RB_NON_EXAMPLES = frozenset({
    "include_context", "shared_context", "shared_examples", "shared_examples_for",
})
#: Calls that bring in examples or a context defined elsewhere, possibly in
#: another file: whatever they hold may read any ``let`` of the group.
_RB_INCLUDES = frozenset({
    "it_behaves_like", "it_should_behave_like", "include_examples", "include_context",
})
#: The calls that name a method by a symbol: ``send(:user)`` calls ``user``.
_RB_SENDS = frozenset({"send", "public_send", "__send__", "method", "public_method"})
#: Where an identifier binds a Ruby local instead of reading one.
_RB_BINDING_PARENTS = frozenset({
    "left_assignment_list", "destructured_left_assignment", "rest_assignment",
    "exception_variable", "method_parameters", "block_parameters", "lambda_parameters",
    "optional_parameter", "keyword_parameter", "splat_parameter", "hash_splat_parameter",
    "block_parameter", "destructured_parameter", "parameters",
})
#: Scopes of Ruby locals: a block sees the locals around it, a method does not.
_RB_BLOCK_SCOPES = frozenset({"block", "do_block", "lambda"})
_RB_METHOD_SCOPES = frozenset({"method", "singleton_method"})
#: A directive that applies to the line under it alone: it goes with the test.
_NEXT_LINE_DIRECTIVE = re.compile(
    r"swiftlint:disable:next|phpcs:ignore\b|@phpstan-ignore-next-line|@psalm-suppress-next-line"
)
#: String nodes, outermost: where an in-file name check reads a test's name.
_STRINGS = {
    "ruby": frozenset({"string", "bare_string", "heredoc_body"}),
    "php": frozenset({"string", "encapsed_string", "nowdoc", "heredoc"}),
    "swift": frozenset({"line_string_literal", "multi_line_string_literal", "raw_string_literal"}),
}

#: Each test framework's assertion vocabulary, by identifier. A statement
#: naming one of these asserts something, and keeps its test.
_VOCABULARY = {
    "ruby": re.compile(
        r"^(?:expect\w*|is_expected|should\w*|assert\w*|refute\w*|must_\w+|wont_\w+|flunk"
        r"|fail\w*|raise|verify\w*|aggregate_failures|raise_error|have_received|receive\w*)[?!]?$"
    ),
    "php": re.compile(
        r"^(?:assert\w*|expect\w*|fail\w*|verify\w*|should\w*|markTest\w*|addToAssertionCount"
        r"|see\w*|dontSee\w*|cantSee\w*)$",
        re.IGNORECASE,
    ),
    "swift": re.compile(
        r"^(?:XCT\w*|expect\w*|require\w*|assert\w*|precondition\w*|fatalError|verify\w*|wait\w*|fulfill\w*"
        r"|confirmation\w*|Issue)$"
    ),
}
_NAME_NODES = {
    "ruby": frozenset({"identifier", "constant"}),
    "php": frozenset({"name"}),
    "swift": frozenset({"simple_identifier", "type_identifier"}),
}
#: A tool directive in a comment: never deleted with a test, and the walk up
#: the comments above one stops there.
_DIRECTIVE = re.compile(
    r"rubocop:|phpcs:|phpstan-|@phpstan|psalm-|@psalm|@codeCoverageIgnore|swiftlint:|swiftformat:"
    r"|periphery:|noinspection|NOSONAR|sonar|:nocov:|simplecov|steep:|sorbet|typed:",
    re.IGNORECASE,
)
#: An RSpec matcher comparing with a boolean literal: the only ones whose
#: assertion :func:`_states_the_flag` deletes from a test that keeps others.
_RB_BOOLEAN_MATCHER = re.compile(
    r"(?:be|eq|eql|equal)(?:\s*\(\s*(?:true|false)\s*\)|\s+(?:true|false))|be_truthy|be_falsey|be_falsy"
)
_RB_EXPECT_VERBS = frozenset({"to", "not_to", "to_not"})
_SWIFT_BOOLEAN_ASSERTS = frozenset({"XCTAssertTrue", "XCTAssertFalse"})
#: Where a key the flag is read by is spelled: a string's text or a symbol.
_KEY_NODES = {
    "ruby": frozenset({"string_content", "simple_symbol"}),
    "swift": frozenset({"line_str_text"}),
}

_COMMENT = {
    "ruby": re.compile(r"^[ \t]*#"),
    "php": re.compile(r"^[ \t]*(?://|#(?!\[)|/\*|\*)"),
    "swift": re.compile(r"^[ \t]*(?://|/\*|\*)"),
}


@dataclass(frozen=True)
class Outcome:
    """The rewritten source, the title of each test it deleted, and the names
    those tests had (a method's; for ActiveSupport, the method its title makes).
    A name found in any other file of the checkout keeps the file as it was:
    the caller checks that, since this sees one file."""

    content: str
    titles: tuple[str, ...]
    names: tuple[str, ...] = ()
    #: Each test deleted that asserted other things too, as ``(title, the
    #: assertions of the flag's read that showed it ran in the removed state,
    #: as written)``. Its title is not in ``titles``.
    mixed: tuple[tuple[str, tuple[str, ...]], ...] = ()


def resolve(before: str, after: str, language: str, flag_key: str | None = None) -> Outcome | None:
    """Delete the tests whose only assertions the fold made fail, and from a
    test that asserts more, those assertions alone; ``None`` when ``after``
    holds no such assertion or any of them cannot be resolved soundly (the
    caller then refuses, naming it). ``flag_key`` is the key the flag is read
    by: without it, only whole tests go."""
    if language not in LANGUAGES or before == after:
        return None
    pattern = failing_assertions._COMPILED.get(language)
    if pattern is None:
        return None
    norm = lambda text: " ".join(text.split())  # noqa: E731
    old = Counter(norm(m.group(0)) for m in pattern.finditer(before))
    matches = list(pattern.finditer(after))
    if not matches:
        return None
    # Only a literal the run wrote: a failing assertion the customer already
    # had makes every one with its text ambiguous, so none is touched.
    if any(old.get(norm(m.group(0))) for m in matches):
        return None
    data = after.encode("utf-8")
    root = _parse(after, language)
    if root.has_error:
        return None
    statements: list[Node] = []
    for match in matches:
        start = len(after[: match.start()].encode("utf-8"))
        end = start + len(match.group(0).encode("utf-8"))
        statement = _statement(root, start, end, language, data)
        if statement is None:
            return None
        statements.append(statement)
    tests: dict[int, Node] = {}
    failing_of: dict[int, list[Node]] = {}
    for statement in statements:
        test = _test_of(statement, language)
        if test is None:
            return None
        tests[test.id] = test
        failing_of.setdefault(test.id, []).append(statement)
    failing_ids = {s.id for s in statements}
    helpers = _helpers(root, language)
    whole: list[Node] = []
    # (test, the failing statement, the statement as written) for each
    # assertion deleted from a test that asserts more.
    # A test that asserts other things too: (test, the failing statement, the
    # statement as written) for each assertion that shows it ran in the
    # removed state.
    lines: list[tuple[Node, Node, Node]] = []
    originals = None
    for test in tests.values():
        if _kept_regardless(test, language):
            return None
        whole.append(test)
        if _asserts_only(test, failing_ids, language, helpers, data):
            continue
        # It asserts more, and goes whole all the same, but only when each
        # assertion the fold made fail is the flag's own read compared with a
        # literal: that proves the test ran in the removed state, so what else
        # it asserts describes that state too.
        if not flag_key or language not in _KEY_NODES:
            return None
        if originals is None:
            originals = _Originals(before, after, language)
        for statement in failing_of[test.id]:
            written = originals.of(statement)
            if written is None or not _states_the_flag(written, statement, language, flag_key):
                return None
            lines.append((test, statement, written))
    ranges = _expand(whole, language)
    if ranges is None:
        return None
    if language == "ruby" and any(_defines_constant(r) for r in ranges):
        return None
    if _strands(root, ranges, language) or _strands_written(root, ranges, lines, language):
        return None
    content = _delete(after, ranges, language)
    if content is None:
        return None
    reparsed = _parse(content, language)
    if reparsed.has_error or failing_assertions.failing(before, content, language):
        return None
    ordered = sorted(whole, key=lambda n: n.start_byte)
    names = tuple(dict.fromkeys(n for t in ordered if (n := _test_name(t, language))))
    # Named anywhere else in the file's code: an identifier, a string that is
    # not a test's title, a PHPUnit `@depends`. `allTests`, a call from a test.
    if any(_named_in_file(reparsed, name, language) for name in names):
        return None
    quoted: dict[int, list[str]] = {}
    for test, _, written in sorted(lines, key=lambda line: line[1].start_byte):
        quoted.setdefault(test.id, []).append(norm(written.text.decode("utf-8")))
    titles = tuple(_title(t, language, ranges) for t in ordered if t.id not in quoted)
    mixed = tuple((_title(t, language, ranges), tuple(quoted[t.id])) for t in ordered if t.id in quoted)
    return Outcome(content, titles, names, mixed)


# --- a test that asserts other things too ------------------------------------


class _Originals:
    """Each statement of ``after`` the fold changed, as ``before`` wrote it.

    Lines are aligned as a diff aligns them. The statement's lines must fall in
    one changed block, which maps them line for line, or holds that statement
    alone on both sides; the lines it maps to must be one whole statement
    directly in a body. Anything else has no original."""

    def __init__(self, before: str, after: str, language: str) -> None:
        self._language = language
        self._root = _parse(before, language)
        self._rows = before.split("\n")
        matcher = difflib.SequenceMatcher(None, self._rows, after.split("\n"), autojunk=False)
        self._blocks = [op for op in matcher.get_opcodes() if op[0] != "equal"]

    def of(self, statement: Node) -> Node | None:
        if self._root.has_error:
            return None
        first, last = statement.start_point[0], statement.end_point[0]
        for tag, i1, i2, j1, j2 in self._blocks:
            if not (j1 <= first and last < j2):
                continue
            if tag != "replace":
                return None
            if i2 - i1 == j2 - j1:
                return self._at_rows(i1 + first - j1, i1 + last - j1)
            if (first, last) == (j1, j2 - 1):
                return self._at_rows(i1, i2 - 1)
            return None
        return None

    def _at_rows(self, first: int, last: int) -> Node | None:
        """The statement directly in a body that is all of rows ``first`` to
        ``last``, beside nothing but blanks."""
        for node in _walk(self._root):
            if node.start_point[0] > last or node.end_point[0] < first:
                continue
            if (
                node.start_point[0] == first
                and node.end_point[0] == last
                and node.parent is not None
                and _is_body(node.parent, self._language)
                and node.type != "comment"
            ):
                head = self._rows[first].encode("utf-8")[: node.start_point[1]]
                tail = self._rows[last].encode("utf-8")[node.end_point[1] :]
                return node if not head.strip() and not tail.strip() else None
        return None


def _states_the_flag(written: Node, failing: Node, language: str, flag_key: str) -> bool:
    """Whether ``written`` asserted the flag's own read against a literal, and
    ``failing`` is the same assertion with the fold's literal in its place."""
    norm = lambda node: " ".join(node.text.decode("utf-8").split())  # noqa: E731
    if language == "ruby":
        was, now = _rb_expectation(written), _rb_expectation(failing)
        if was is None or now is None:
            return False
        (read, verb, matcher), (literal, verb_now, matcher_now) = was, now
        return (
            verb == verb_now
            and norm(matcher) == norm(matcher_now)
            and _RB_BOOLEAN_MATCHER.fullmatch(norm(matcher)) is not None
            and literal.type in ("true", "false")
            and read.type == "call"
            and _spells_key(read, language, flag_key)
        )
    was, now = _swift_assertion(written), _swift_assertion(failing)
    if was is None or now is None:
        return False
    (name, arguments), (name_now, arguments_now) = was, now
    if name != name_now or len(arguments) != len(arguments_now) or not arguments:
        return False
    if [norm(a) for a in arguments[1:]] != [norm(a) for a in arguments_now[1:]]:
        return False
    literal = _sole_expression(arguments_now[0])
    if literal is None or literal.type != "boolean_literal":
        return False
    subject = _sole_expression(arguments[0])
    if subject is None:
        return False
    if name == "expect":
        # `#expect(<read> == true)`, the literal on either side; the fold
        # writes the comparison's value.
        if subject.type != "equality_expression" or b"==" not in [c.text for c in subject.children]:
            return False
        sides = [c for c in subject.named_children]
        if len(sides) != 2:
            return False
        literals = [c for c in sides if c.type == "boolean_literal"]
        if len(literals) != 1:
            return False
        subject = next(c for c in sides if c.type != "boolean_literal")
    return subject.type == "call_expression" and _spells_key(subject, language, flag_key)


def _strands_written(root: Node, removed: list[Node], lines: list[tuple[Node, Node, Node]], language: str) -> bool:
    """Whether a helper of the file that an assertion as written named (the
    flag read's receiver, a ``let``) is named by nothing left. The fold took
    the read out of the statement, so the rewritten text no longer shows it."""
    helpers = _helpers(root, language)
    used = None
    for _, statement, written in lines:
        for name in _names(written, language) & helpers.keys():
            definitions = helpers[name]
            if language == "ruby" and any(_call_name(d) in _RB_NAMED for d in definitions):
                holding = [
                    d for d in definitions
                    if _call_name(d) in _RB_NAMED and (scope := _let_scope(d)) is not None and _inside(statement, [scope])
                ]
                if not holding:
                    return True
                let = max(holding, key=lambda d: _let_scope(d).start_byte)
                if not _let_read(_let_scope(let), name, let, definitions, removed):
                    return True
                continue
            if used is None:
                used = _uses(root, removed, helpers, language)
            if name not in used:
                return True
    return False


def _rb_expectation(statement: Node) -> tuple[Node, str, Node] | None:
    """``expect(<subject>).<verb> <matcher>`` as ``(subject, verb, matcher)``:
    one argument each, no block anywhere on the chain."""
    if statement.type != "call" or statement.child_by_field_name("block") is not None:
        return None
    verb = statement.child_by_field_name("method")
    receiver = statement.child_by_field_name("receiver")
    arguments = statement.child_by_field_name("arguments")
    if verb is None or verb.text.decode("utf-8") not in _RB_EXPECT_VERBS or receiver is None or arguments is None:
        return None
    if receiver.type != "call" or receiver.child_by_field_name("receiver") is not None:
        return None
    if receiver.child_by_field_name("block") is not None:
        return None
    method = receiver.child_by_field_name("method")
    inner = receiver.child_by_field_name("arguments")
    if method is None or method.text != b"expect" or inner is None or len(inner.named_children) != 1:
        return None
    if len(arguments.named_children) != 1:
        return None
    return inner.named_children[0], verb.text.decode("utf-8"), arguments.named_children[0]


def _swift_assertion(statement: Node) -> tuple[str, list[Node]] | None:
    """``#expect(…)`` or ``XCTAssertTrue/False(…)`` as ``(name, arguments)``,
    ``name`` without the ``#``; no trailing closure."""
    if statement.type == "macro_invocation":
        name = next((c for c in statement.named_children if c.type == "simple_identifier"), None)
        if name is None or name.text != b"expect":
            return None
    elif statement.type == "call_expression":
        name = statement.named_children[0] if statement.named_children else None
        if name is None or name.type != "simple_identifier" or name.text.decode("utf-8") not in _SWIFT_BOOLEAN_ASSERTS:
            return None
    else:
        return None
    suffix = next((c for c in statement.named_children if c.type == "call_suffix"), None)
    if suffix is None or any(c.type == "lambda_literal" for c in suffix.named_children):
        return None
    arguments = next((c for c in suffix.named_children if c.type == "value_arguments"), None)
    if arguments is None:
        return None
    return name.text.decode("utf-8"), [c for c in arguments.named_children if c.type == "value_argument"]


def _sole_expression(argument: Node) -> Node | None:
    """An unlabelled argument's expression."""
    if argument.child_by_field_name("name") is not None:
        return None
    children = [c for c in argument.named_children if c.type != "comment"]
    return children[0] if len(children) == 1 else None


def _spells_key(node: Node, language: str, flag_key: str) -> bool:
    """Whether ``node`` holds the flag's key as a string's text or a symbol."""
    kinds = _KEY_NODES[language]
    for child in _walk(node):
        if child.type in kinds:
            text = child.text.decode("utf-8")
            if (text[1:] if child.type == "simple_symbol" else text) == flag_key:
                return True
    return False


def _word(name: str) -> re.Pattern[str]:
    """``name`` as a whole word: not inside a longer identifier."""
    return re.compile(rf"(?<![\w$]){re.escape(name)}(?!\w)")


def _named_in_file(root: Node, name: str, language: str) -> bool:
    """Whether the file (``root``, the rewritten source) still names a test
    called ``name``: an identifier or a Ruby symbol spelling it, a string
    holding it as a word, or a PHPUnit ``@depends`` naming it. Never a comment
    (prose that happens to say "off") and never a test's or group's title (a
    title saying "off in staging" does not call a test ``off``)."""
    word = _word(name)
    names = _NAME_NODES[language]
    strings = _STRINGS[language]
    stack = [root]
    while stack:
        node = stack.pop()
        if node.type in strings:
            if not _is_title(node, language) and word.search(node.text.decode("utf-8")):
                return True
            continue
        if node.type == "comment":
            if language == "php" and re.search(
                rf"@depends\s+(?:[\w\\]+::)?{re.escape(name)}\b", node.text.decode("utf-8")
            ):
                return True
            continue
        text = node.text.decode("utf-8") if node.type in names or node.type == "simple_symbol" else None
        if text is not None and (text == name or (node.type == "simple_symbol" and text[1:] == name)):
            return True
        stack.extend(node.children)
    return False


def _is_title(string: Node, language: str) -> bool:
    """Whether ``string`` is a test's or a group's title: a Ruby test or group
    call's first argument, the argument of Swift's ``@Test``/``@Suite``, or of
    PHPUnit's ``#[TestDox]``."""
    if language == "ruby":
        arguments = string.parent
        call = arguments.parent if arguments is not None else None
        if arguments is None or arguments.type != "argument_list" or call is None:
            return False
        name = _call_name(call)
        first = arguments.named_children[0] if arguments.named_children else None
        return first is not None and first.id == string.id and name in (_RB_TESTS | _RB_GROUPS | _RB_SHARED)
    current = string.parent
    while current is not None and current.type not in ("attribute", "class_body", "source_file", "program"):
        current = current.parent
    if current is None or current.type != "attribute":
        return False
    text = current.text.decode("utf-8")
    if language == "swift":
        return text.startswith(("@Test", "@Suite"))
    return _php_attribute_name(current) == "TestDox"


# --- locating ---------------------------------------------------------------


def _statement(root: Node, start: int, end: int, language: str, data: bytes) -> Node | None:
    """The statement the match at ``[start, end)`` is, whole, or ``None``."""
    node = root.descendant_for_byte_range(start, end)
    while node is not None and not (node.start_byte <= start and node.end_byte >= end):
        node = node.parent
    while node is not None and node.parent is not None and not _is_body(node.parent, language):
        node = node.parent
    if node is None or node.parent is None:
        return None
    text = data[node.start_byte : node.end_byte].decode("utf-8")
    if language == "php":
        if node.type != "expression_statement":
            return None
        text = text.rstrip().removesuffix(";")
    if " ".join(text.split()) != " ".join(data[start:end].decode("utf-8").split()):
        return None
    return node


def _is_body(node: Node, language: str) -> bool:
    if language == "ruby":
        return node.type in ("body_statement", "block_body", "program")
    if language == "php":
        return node.type in ("compound_statement", "program", "declaration_list")
    return node.type in ("statements", "source_file", "class_body")


def _call_name(node: Node) -> str | None:
    """A receiverless Ruby call's method name (or one on ``RSpec``)."""
    if node.type != "call":
        return None
    method = node.child_by_field_name("method")
    if method is None:
        return None
    receiver = node.child_by_field_name("receiver")
    if receiver is not None and receiver.text != b"RSpec":
        return None
    return method.text.decode("utf-8")


def _test_of(statement: Node, language: str) -> Node | None:
    """The test whose body holds ``statement`` directly."""
    body = statement.parent
    owner = body.parent if body is not None else None
    if owner is None:
        return None
    if language == "ruby":
        if owner.type in ("do_block", "block") and owner.parent is not None:
            call = owner.parent
            if call.child_by_field_name("block") is not None and call.child_by_field_name("block").id == owner.id:
                name = _call_name(call)
                if (name in _RB_TESTS or _is_rb_made_test(call)) and not _shared(call):
                    return call
            return None
        if owner.type == "method" and _is_rb_test_method(owner):
            return owner
        return None
    if language == "php":
        if owner.type == "method_declaration" and _is_php_test(owner):
            return owner
        return None
    if body.type == "statements" and owner.type == "function_body":
        function = owner.parent
        if function is not None and function.type == "function_declaration" and _is_swift_test(function):
            return function
    return None


def _is_rb_made_test(call: Node) -> bool:
    """``define_method(:test_a) do`` directly in a class."""
    return _in_class(call) and ruby_made_tests.name_of(call) is not None


def _is_rb_test_method(method: Node) -> bool:
    name = method.child_by_field_name("name")
    return (
        name is not None
        and name.text.decode("utf-8").startswith("test_")
        and method.parent is not None
        and method.parent.type == "body_statement"
        and method.parent.parent is not None
        and method.parent.parent.type == "class"
    )


def _shared(node: Node) -> bool:
    current = node.parent
    while current is not None:
        if _call_name(current) in _RB_SHARED:
            return True
        current = current.parent
    return False


def _php_annotations(method: Node) -> str:
    """The docblock just above a PHP method, if any."""
    previous = method.prev_named_sibling
    if previous is not None and previous.type == "comment":
        return previous.text.decode("utf-8")
    return ""


def _php_attributes(method: Node) -> list[Node]:
    attributes = method.child_by_field_name("attributes")
    if attributes is None:
        return []
    return [n for n in _walk(attributes) if n.type == "attribute"]


def _php_attribute_name(attribute: Node) -> str:
    name = next((c for c in attribute.named_children if c.type in ("name", "qualified_name")), None)
    return name.text.decode("utf-8").rsplit("\\", 1)[-1] if name is not None else ""


def _is_php_test(method: Node) -> bool:
    if method.parent is None or method.parent.type != "declaration_list":
        return False
    name = method.child_by_field_name("name")
    if name is not None and name.text.decode("utf-8").startswith("test"):
        return True
    if any(_php_attribute_name(a) == "Test" for a in _php_attributes(method)):
        return True
    return re.search(r"@test\b", _php_annotations(method)) is not None


def _swift_attributes(function: Node) -> list[str]:
    names = []
    for child in function.children:
        if child.type != "modifiers":
            continue
        for attribute in child.named_children:
            if attribute.type == "attribute":
                kind = next((c for c in attribute.named_children if c.type == "user_type"), None)
                if kind is not None:
                    names.append(kind.text.decode("utf-8"))
    return names


def _is_swift_test(function: Node) -> bool:
    if function.parent is None or function.parent.type not in ("class_body", "source_file"):
        return False
    if "Test" in _swift_attributes(function):
        return True
    if function.parent.type == "source_file":
        return False
    name = function.child_by_field_name("name")
    return name is not None and name.text.decode("utf-8").startswith("test")


def _is_test(node: Node, language: str) -> bool:
    if language == "ruby":
        if node.type == "method":
            return _is_rb_test_method(node)
        return (_call_name(node) in _RB_TESTS or _is_rb_made_test(node)) and node.child_by_field_name("block") is not None
    if language == "php":
        return node.type == "method_declaration" and _is_php_test(node)
    return node.type == "function_declaration" and _is_swift_test(node)


def _kept_regardless(test: Node, language: str) -> bool:
    """A test never deleted: skipped or pending, or overriding (or carrying
    an attribute that names) another test of the same name."""
    if language == "ruby":
        current = test
        while current is not None:
            name = _call_name(current)
            if name is not None and (name in _RB_TESTS or name in _RB_GROUPS):
                if name.startswith("x") or _skips(current.child_by_field_name("arguments")):
                    return True
            if (name in _RB_GROUPS or current.type == "class") and _hooks_skip(current):
                return True
            current = current.parent
        holder = test.child_by_field_name("block") if test.type == "call" else test.child_by_field_name("body")
        return _skips(holder)
    if language == "php":
        if any(_php_attribute_name(a) in ("Override", "Group") for a in _php_attributes(test)):
            return True
        if re.search(r"@group\b", _php_annotations(test)):
            return True
        owner = _owner_type(test)
        if owner is None:
            return True
        attributes = owner.child_by_field_name("attributes")
        if attributes is not None and any(
            _php_attribute_name(a) == "Group" for a in _walk(attributes) if a.type == "attribute"
        ):
            return True
        if re.search(r"@group\b", _php_annotations(owner)):
            return True
        return _php_hooks_skip(test.parent)
    if _swift_skipped(test):
        return True
    for child in test.children:
        if child.type == "modifiers" and any(
            m.type == "member_modifier" and m.text == b"override" for m in child.named_children
        ):
            return True
    current = test.parent
    while current is not None:
        if current.type in ("class_declaration", "protocol_declaration") and _swift_skipped(current):
            return True
        if current.type == "class_body" and _swift_hooks_skip(current):
            return True
        current = current.parent
    return False


def _swift_skipped(declaration: Node) -> bool:
    """Whether a Swift test or type carries an ``.enabled(…)`` or ``.disabled``
    trait: run only under a condition, or not at all."""
    for child in declaration.children:
        if child.type != "modifiers":
            continue
        for attribute in child.named_children:
            if attribute.type == "attribute" and re.search(rb"\.(?:disabled|enabled)\b", attribute.text):
                return True
    return False


def _swift_hooks_skip(body: Node) -> bool:
    """Whether an XCTest class's ``setUp`` skips its tests (``XCTSkip``)."""
    for member in body.named_children:
        if member.type != "function_declaration":
            continue
        name = member.child_by_field_name("name")
        if name is not None and name.text.decode("utf-8").startswith("setUp") and b"XCTSkip" in member.text:
            return True
    return False


def _owner_type(method: Node) -> Node | None:
    """The PHP class (or trait) declaring ``method``."""
    body = method.parent
    owner = body.parent if body is not None else None
    if owner is not None and owner.type in ("class_declaration", "trait_declaration"):
        return owner
    return None


def _php_hooks_skip(body: Node | None) -> bool:
    """Whether a PHPUnit class's ``setUp``/``setUpBeforeClass`` (or a ``#[Before]``
    method) marks its tests skipped or incomplete."""
    if body is None:
        return False
    for member in body.named_children:
        if member.type != "method_declaration":
            continue
        name = member.child_by_field_name("name")
        hook = (name is not None and name.text.decode("utf-8") in ("setUp", "setUpBeforeClass")) or any(
            _php_attribute_name(a) in ("Before", "BeforeClass") for a in _php_attributes(member)
        )
        if hook and re.search(rb"markTest(?:Skipped|Incomplete)", member.text):
            return True
    return False


def _hooks_skip(owner: Node) -> bool:
    """Whether a group's (or a test class's) hook skips or pends its tests:
    ``before { skip "flaky" }``, ``def setup; skip; end``."""
    if owner.type == "class":
        body = owner.child_by_field_name("body")
    else:
        block = owner.child_by_field_name("block")
        body = block.child_by_field_name("body") if block is not None else None
    if body is None:
        return False
    for child in body.named_children:
        if _call_name(child) in _RB_HOOKS and _skips(child.child_by_field_name("block")):
            return True
        if child.type == "method":
            name = child.child_by_field_name("name")
            if name is not None and name.text.decode("utf-8") in _RB_HOOKS and _skips(child.child_by_field_name("body")):
                return True
    return False


def _skips(node: Node | None) -> bool:
    """Whether ``node`` calls ``skip``/``pending`` or passes ``:skip``/``skip:``."""
    if node is None:
        return False
    for current in _walk(node):
        text = current.text.decode("utf-8")
        if current.type in ("identifier", "hash_key_symbol") and text in _RB_SKIPS:
            return True
        if current.type == "simple_symbol" and text[1:] in _RB_SKIPS:
            return True
    return False


def _defines_constant(node: Node) -> bool:
    """Whether ``node`` defines a constant, a class or a module, which code
    outside it may use (Ruby gives them no block scope)."""
    for current in _walk(node):
        if current.type in ("class", "module", "singleton_class"):
            return True
        if current.type in ("assignment", "operator_assignment"):
            left = current.child_by_field_name("left")
            if left is not None and left.type in ("constant", "scope_resolution"):
                return True
    return False


def _test_name(test: Node, language: str) -> str | None:
    """The name a test is called by: a method's, or the one ActiveSupport
    makes from a ``test "…"`` title (``test_`` and the title, blanks as
    ``_``). An RSpec example has none."""
    if language == "ruby" and test.type == "call":
        if _call_name(test) == "test" and _in_class(test):
            title = _own_title(test, language)
            return "test_" + re.sub(r"\s+", "_", title) if title else None
        return ruby_made_tests.name_of(test)
    name = test.child_by_field_name("name")
    return name.text.decode("utf-8") if name is not None else None


# --- what the test asserts --------------------------------------------------


def _walk(node: Node):
    stack = [node]
    while stack:
        current = stack.pop()
        yield current
        stack.extend(reversed(current.children))


def _body_statements(test: Node, language: str) -> list[Node]:
    if language == "ruby":
        holder = test.child_by_field_name("block") if test.type == "call" else test
        body = holder.child_by_field_name("body") if holder is not None else None
    elif language == "php":
        body = test.child_by_field_name("body")
    else:
        function_body = test.child_by_field_name("body")
        body = next((c for c in function_body.named_children if c.type == "statements"), None) if function_body else None
        if function_body is not None and body is None:
            return [c for c in function_body.named_children if c.type != "comment"]
    if body is None:
        return []
    return [c for c in body.named_children if c.type != "comment"]


def _helpers(root: Node, language: str) -> dict[str, list[Node]]:
    """Every helper the file defines, by name: its definition nodes."""
    found: dict[str, list[Node]] = {}
    for node in _walk(root):
        name = _helper_name(node, language)
        if name:
            found.setdefault(name, []).append(node)
    return found


def _helper_name(node: Node, language: str) -> str | None:
    if language == "ruby":
        if node.type in ("method", "singleton_method") and not _is_rb_test_method(node):
            name = node.child_by_field_name("name")
            return name.text.decode("utf-8") if name is not None else None
        if _call_name(node) in _RB_NAMED:
            arguments = node.child_by_field_name("arguments")
            first = arguments.named_children[0] if arguments is not None and arguments.named_children else None
            if first is not None and first.type == "simple_symbol":
                return first.text.decode("utf-8")[1:]
            if first is None and _call_name(node) in ("subject", "subject!"):
                return "subject"
        return None
    if language == "php":
        if node.type == "method_declaration" and not _is_php_test(node):
            name = node.child_by_field_name("name")
            return name.text.decode("utf-8") if name is not None else None
        return None
    if node.type == "function_declaration" and not _is_swift_test(node):
        name = node.child_by_field_name("name")
        return name.text.decode("utf-8") if name is not None else None
    if node.type == "property_declaration" and node.parent is not None and node.parent.type in ("class_body", "source_file"):
        pattern = node.child_by_field_name("name")
        identifier = pattern.child_by_field_name("bound_identifier") if pattern is not None else None
        return identifier.text.decode("utf-8") if identifier is not None else None
    return None


def _names(node: Node, language: str) -> set[str]:
    kinds = _NAME_NODES[language]
    return {n.text.decode("utf-8") for n in _walk(node) if n.type in kinds}


def _asserts(node: Node, language: str, helpers: dict[str, list[Node]], seen: set[str]) -> bool:
    """Whether ``node`` names an assertion, itself or through a helper of the file."""
    vocabulary = _VOCABULARY[language]
    for name in _names(node, language):
        if vocabulary.match(name):
            return True
        if name in helpers and name not in seen:
            seen.add(name)
            if any(_asserts(definition, language, helpers, seen) for definition in helpers[name]):
                return True
    return False


def _asserts_only(test: Node, failing_ids: set[int], language: str, helpers, data: bytes) -> bool:
    statements = _body_statements(test, language)
    if not any(s.id in failing_ids for s in statements):
        return False
    for statement in statements:
        if statement.id in failing_ids:
            continue
        if _asserts(statement, language, helpers, set()):
            return False
    return True


# --- what goes --------------------------------------------------------------


def _group_of(node: Node) -> Node | None:
    """The RSpec group call whose block holds ``node`` directly, or ``None``."""
    body = node.parent
    block = body.parent if body is not None else None
    call = block.parent if block is not None else None
    if call is None or block.type not in ("do_block", "block"):
        return None
    if _call_name(call) in _RB_GROUPS:
        return call
    return None


def _holds_tests(node: Node, removed: list[Node], language: str) -> bool:
    """Whether ``node`` still holds a test (or, in RSpec, an inclusion of
    shared examples) once ``removed`` is gone."""
    if language == "ruby" and _call_name(node) in _RB_GROUPS:
        return _group_holds_more(node, removed)
    for child in _walk(node):
        if any(r.start_byte <= child.start_byte and child.end_byte <= r.end_byte for r in removed):
            continue
        if _is_test(child, language) or (language == "ruby" and _call_name(child) in _RB_INCLUDES):
            return True
    return False


def _group_holds_more(group: Node, removed: list[Node]) -> bool:
    """Whether an RSpec group keeps an example once ``removed`` is gone: any
    receiverless call but a helper, a hook or a shared definition (``its``, a
    blockless ``it "todo"``, a custom macro, a nested group) is taken for one,
    since there is no knowing what it defines."""
    return _group_remainder(group, removed) == "examples"


def _group_remainder(group: Node, removed: list[Node]) -> str:
    """What an RSpec group holds once ``removed`` is gone: ``"examples"`` (see
    :func:`_group_holds_more`); else ``"other"`` when something but helpers,
    hooks, methods and comments stays (``include_context``, a constant, a global,
    ``Object.const_set``), which would be left an example-less shell; else
    ``"helpers"``, and the group goes with its last test."""
    block = group.child_by_field_name("block")
    body = block.child_by_field_name("body") if block is not None else None
    if body is None:
        return "helpers"
    other = False
    for child in body.named_children:
        if any(r.start_byte <= child.start_byte and child.end_byte <= r.end_byte for r in removed):
            continue
        if child.type in ("comment", "method", "singleton_method", "empty_statement"):
            continue
        name = _call_name(child)
        if name in _RB_GROUP_HELPERS or name in _RB_HOOKS:
            continue
        if name is None or name in _RB_NON_EXAMPLES:
            other = True
            continue
        return "examples"
    return "other" if other else "helpers"


def _in_class(node: Node) -> bool:
    """Whether a Ruby test is a member of a class: a minitest ``test_…``
    method, or an ActiveSupport ``test "…" do`` block."""
    body = node.parent
    return body is not None and body.type == "body_statement" and body.parent is not None and body.parent.type == "class"


def _expand(tests: list[Node], language: str) -> list[Node] | None:
    """The nodes to delete: the tests, and each RSpec group they empty."""
    removed = list(tests)
    if language == "ruby":
        changed = True
        while changed:
            changed = False
            for node in list(removed):
                if _in_class(node):
                    continue
                group = _group_of(node)
                if group is None:
                    # At the top of the file, or inside something that is not
                    # a group (a loop, a helper's block).
                    return None
                if any(r.id == group.id for r in removed):
                    continue
                remainder = _group_remainder(group, removed)
                if remainder == "examples":
                    continue
                if remainder == "other":
                    # A group left holding no example but other code.
                    return None
                parent = group.parent
                if parent is None or parent.type == "program" or _group_of(group) is None:
                    # The file's outermost group, or one inside something that
                    # is not a group: never emptied away.
                    return None
                removed = [r for r in removed if not (group.start_byte <= r.start_byte and r.end_byte <= group.end_byte)]
                removed.append(group)
                changed = True
                break
    # A class or type must keep a test.
    containers: dict[int, Node] = {}
    for node in removed:
        if language == "ruby" and not _in_class(node):
            continue
        container = node.parent
        if container is not None:
            containers[container.id] = container
    for container in containers.values():
        if not _holds_tests(container, removed, language):
            return None
    return removed


def _strands(root: Node, removed: list[Node], language: str) -> bool:
    """Whether deleting ``removed`` leaves a helper of the file unnamed."""
    named_inside: set[str] = set()
    for node in removed:
        named_inside |= _names(node, language)
        if language == "php":
            # A data provider is named by a string.
            named_inside |= set(re.findall(r"[A-Za-z_]\w*", _php_annotations(node)))
            for attribute in _php_attributes(node):
                named_inside |= set(re.findall(r"[A-Za-z_]\w*", attribute.text.decode("utf-8")))
    helpers = _helpers(root, language)
    candidates = {name for name in named_inside if name in helpers}
    if not candidates:
        return False
    named_elsewhere = _uses(root, removed, helpers, language)
    for name in candidates:
        definitions = helpers[name]
        if all(_inside(d, removed) for d in definitions):
            continue
        if language == "ruby" and any(_call_name(d) in _RB_NAMED for d in definitions):
            if _let_stranded(name, definitions, removed):
                return True
            continue
        if name not in named_elsewhere:
            return True
    return False


def _let_stranded(name: str, definitions: list[Node], removed: list[Node]) -> bool:
    """Whether the ``let``/``subject`` a deleted test named is read by nothing
    left. The one a test reads is the innermost definition whose group holds
    it, and a read is the bare name inside that group and the groups nested in
    it (:func:`_let_read`). Unresolved (no such definition, or one outside a
    group) counts as stranded."""
    for node in removed:
        if not any(n.text == name.encode("utf-8") for n in _walk(node) if n.type in ("identifier", "simple_symbol", "hash_key_symbol")):
            continue
        holding = [
            d for d in definitions
            if _call_name(d) in _RB_NAMED and (scope := _let_scope(d)) is not None and _inside(node, [scope])
        ]
        if not holding:
            return True
        let = max(holding, key=lambda d: d.start_byte if (sc := _let_scope(d)) is None else sc.start_byte)
        if _inside(let, removed) or not _let_read(_let_scope(let), name, let, definitions, removed):
            return True
    return False


def _let_scope(let: Node) -> Node | None:
    """The block of the group a ``let``/``subject`` is defined in."""
    group = _group_of(let)
    return group.child_by_field_name("block") if group is not None else None


def _let_read(scope: Node, name: str, let: Node, definitions: list[Node], removed: list[Node]) -> bool:
    """Whether code in ``scope`` outside ``removed`` reads the ``let`` called
    ``name``: the bare name, or a call to it with no receiver, not shadowed by a
    local or a parameter; a hash shorthand ``name:``; ``send(:name)`` and the
    like; and, for a ``subject``, ``subject``, ``is_expected`` or a bare
    ``should``. Never an assignment's target, a parameter, a method's name, a
    method called on a receiver, or a symbol handed to any other call
    (``build(:user)``). Read too, as there is no seeing past them: shared
    examples or a context brought in anywhere in ``scope`` (:data:`_RB_INCLUDES`,
    which may live in another file), and a nested definition of the same name
    (``let(:user) { super().tap … }`` calls this one)."""
    subject = _call_name(let) in ("subject", "subject!")
    others = {d.id for d in definitions if d.id != let.id and _call_name(d) in _RB_NAMED}
    stack = [scope]
    while stack:
        node = stack.pop()
        if _inside(node, removed) or node.id == let.id:
            continue
        if node.id in others or _call_name(node) in _RB_INCLUDES:
            return True
        if _reads(node, name, subject):
            return True
        stack.extend(node.children)
    return False


def _reads(node: Node, name: str, subject: bool) -> bool:
    text = node.text.decode("utf-8")
    parent = node.parent
    if node.type == "simple_symbol":
        if text[1:] != name or parent is None or parent.type != "argument_list":
            return False
        call = parent.parent
        return call is not None and parent.named_children[0].id == node.id and _call_name(call) in _RB_SENDS
    if node.type == "hash_key_symbol":
        return (
            text == name and parent is not None and parent.type == "pair"
            and parent.child_by_field_name("value") is None and not _shadowed(node, name)
        )
    if node.type != "identifier":
        return False
    if text != name and not (subject and text in ("subject", "is_expected", "should", "should_not")):
        return False
    if parent is None:
        return True
    if parent.type in _RB_BINDING_PARENTS:
        return False
    if parent.type in ("assignment", "operator_assignment") and parent.child_by_field_name("left") == node:
        return False
    if parent.type in _RB_METHOD_SCOPES and parent.child_by_field_name("name") == node:
        return False
    if parent.type == "call" and parent.child_by_field_name("method") == node:
        receiver = parent.child_by_field_name("receiver")
        if receiver is not None and receiver.text != b"self":
            return False
        if text in ("should", "should_not") and receiver is not None:
            return False
    if parent.type == "call" and parent.child_by_field_name("receiver") == node and text in ("should", "should_not"):
        return False
    return not _shadowed(node, text)


def _shadowed(read: Node, name: str) -> bool:
    """Whether a Ruby local or parameter called ``name`` is in scope at ``read``:
    bound earlier in a block around it (or in the method around it, which sees
    nothing further out), or a parameter of either."""
    current = read.parent
    while current is not None:
        if current.type in _RB_BLOCK_SCOPES or current.type in _RB_METHOD_SCOPES:
            if _binds(current, name, read):
                return True
            if current.type in _RB_METHOD_SCOPES:
                return False
        current = current.parent
    return False


def _binds(scope: Node, name: str, read: Node) -> bool:
    """Whether ``scope`` binds ``name`` before ``read``: a parameter, or a local
    assigned in ``scope`` itself (not in a block or method nested in it, unless
    that one holds ``read`` too, which its own level checks)."""
    parameters = scope.child_by_field_name("parameters")
    if parameters is not None and any(
        n.type == "identifier" and n.text.decode("utf-8") == name for n in _walk(parameters)
    ):
        return True
    stack = [c for c in scope.children if c.type not in ("block_parameters", "method_parameters", "lambda_parameters")]
    while stack:
        node = stack.pop()
        if node.start_byte >= read.start_byte:
            continue
        if node.type in _RB_BLOCK_SCOPES or node.type in _RB_METHOD_SCOPES:
            continue
        if node.type == "identifier" and node.text.decode("utf-8") == name and node.parent is not None:
            parent = node.parent
            if parent.type in _RB_BINDING_PARENTS and parent.type not in (
                "method_parameters", "block_parameters", "lambda_parameters", "parameters"
            ):
                return True
            if parent.type in ("assignment", "operator_assignment") and parent.child_by_field_name("left") == node:
                return True
            if parent.type == "for" and parent.child_by_field_name("pattern") == node:
                return True
        stack.extend(node.children)
    return False


def _inside(node: Node, spans: list[Node]) -> bool:
    return any(s.start_byte <= node.start_byte and node.end_byte <= s.end_byte for s in spans)


def _uses(root: Node, removed: list[Node], helpers: dict[str, list[Node]], language: str) -> set[str]:
    """The names code outside ``removed`` uses: identifier and symbol nodes,
    never a string or a comment, and never inside a definition of the same
    name (a helper does not keep itself; ``build(:order)`` in ``let(:order)``
    is the factory, not the helper). A PHPUnit data provider is named by a
    kept test's ``@dataProvider`` or ``#[DataProvider]``, which count."""
    kinds = _NAME_NODES[language]
    used: set[str] = set()
    stack = [root]
    while stack:
        node = stack.pop()
        if _inside(node, removed):
            continue
        name = None
        if node.type in kinds:
            name = node.text.decode("utf-8")
        elif language == "ruby" and node.type == "simple_symbol":
            name = node.text.decode("utf-8")[1:]
        elif language == "php" and node.type == "method_declaration" and _is_php_test(node):
            used |= set(re.findall(r"@dataProvider\s+([A-Za-z_]\w*)", _php_annotations(node)))
            for attribute in _php_attributes(node):
                if _php_attribute_name(attribute) == "DataProvider":
                    used |= set(re.findall(r"['\"]([A-Za-z_]\w*)['\"]", attribute.text.decode("utf-8")))
        if name is not None and not _inside(node, helpers.get(name, [])):
            used.add(name)
        stack.extend(node.children)
    return used


def _delete(source: str, removed: list[Node], language: str) -> str | None:
    """``source`` without the lines of each node in ``removed``, with the
    comments directly above it and one blank line beside it."""
    # Rows as tree-sitter counts them: split at `\n` only.
    lines = re.findall(r"[^\n]*\n|[^\n]+$", source)
    drop: set[int] = set()
    comment = _COMMENT[language]
    for node in sorted(removed, key=lambda n: n.start_byte):
        first, last = node.start_point[0], node.end_point[0]
        head = lines[first].encode("utf-8")[: node.start_point[1]]
        tail = lines[last].encode("utf-8")[node.end_point[1] :]
        if head.strip() or tail.strip():
            return None
        taken = first
        while taken > 0 and comment.match(lines[taken - 1]) and (taken - 1) not in drop:
            if _DIRECTIVE.search(lines[taken - 1]):
                # One for the line under it alone goes with the test; any other
                # applies past it and stays.
                if taken == first and _NEXT_LINE_DIRECTIVE.search(lines[taken - 1]):
                    taken -= 1
                break
            taken -= 1
        if taken < first and _splits_block_comment(lines[taken:first]):
            # The walk stopped inside a block comment (a directive in it).
            return None
        first = taken
        drop.update(range(first, last + 1))
        before_blank = first > 0 and not lines[first - 1].strip()
        after_index = last + 1
        after_blank = after_index < len(lines) and not lines[after_index].strip()
        closes = after_index >= len(lines) or re.match(r"^[ \t]*(?:end\b|\})", lines[after_index]) is not None
        if before_blank and (after_blank or closes):
            drop.add(first - 1)
        elif after_blank:
            drop.add(after_index)
    return "".join(line for index, line in enumerate(lines) if index not in drop)


def _splits_block_comment(lines: list[str]) -> bool:
    """Whether the comment ``lines`` close a block comment they do not open."""
    text = "".join(lines)
    return text.count("*/") > text.count("/*")


def _title(test: Node, language: str, removed: list[Node]) -> str:
    """The test's title, naming the outermost group it emptied, if any."""
    title = _own_title(test, language)
    groups = [r for r in removed if r.id != test.id and r.start_byte <= test.start_byte and test.end_byte <= r.end_byte]
    if groups:
        group = min(groups, key=lambda g: g.start_byte)
        return f'{title} (and the group "{_own_title(group, language)}" it left empty)'
    return title


def _own_title(test: Node, language: str) -> str:
    if language == "ruby" and (made := ruby_made_tests.name_of(test)) is not None:
        return made
    if language == "ruby" and test.type == "call":
        arguments = test.child_by_field_name("arguments")
        first = arguments.named_children[0] if arguments is not None and arguments.named_children else None
        if first is not None and first.type == "string":
            return first.text.decode("utf-8")[1:-1]
        return test.text.decode("utf-8").split("\n", 1)[0].strip()
    if language == "swift":
        for child in test.children:
            if child.type != "modifiers":
                continue
            for attribute in child.named_children:
                literal = next((c for c in attribute.named_children if c.type == "line_string_literal"), None)
                if literal is not None and attribute.text.decode("utf-8").startswith("@Test"):
                    return literal.text.decode("utf-8")[1:-1]
    name = test.child_by_field_name("name")
    return name.text.decode("utf-8") if name is not None else ""
