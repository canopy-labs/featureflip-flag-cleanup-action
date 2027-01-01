"""C# verifications of the flag's accessor that match ANY key.

A verification that names the key (``mock.Verify(f => f.IsEnabled("k"))``)
is resolved with the key's other test-double lines (:mod:`flag_cleanup.mock_stubs`).
One whose key argument is an argument matcher, or anything this cannot tell
is another key, counts the folded read as surely as any other call of the
accessor:

* Moq ``mock.Verify(f => f.IsEnabled(It.IsAny<string>()), Times.AtLeastOnce())``,
  ``It.Is<string>(…)``;
* NSubstitute ``features.Received().IsEnabled(Arg.Any<string>())``,
  ``Arg.Is<string>(…)``, ``features.ReceivedWithAnyArgs(1).IsEnabled(default)``;
* FakeItEasy ``A.CallTo(() => features.IsEnabled(A<string>._)).MustHaveHappened()``,
  ``A<string>.Ignored``, ``A<string>.That…``, ``.WithAnyArguments()``.

The fold deletes a call of the accessor, so a verification that the
accessor was called (at least once, exactly ``n`` times) may stop holding.
Resolve or refuse, closed by construction:

* the run deletes no read of the accessor with this key: nothing to do;
* no call of the accessor with any other key (or one this cannot read) is
  left ANYWHERE in the checkout (a C# file, a Razor component or view): the
  verification can only have counted reads the run deletes, so it is deleted
  like a verification of the key;
* otherwise whether it still holds cannot be told, and the flag is refused.

A verification that only bounds the count from above (``Times.Never``,
``Times.AtMost…``, ``DidNotReceive…``, ``MustNotHaveHappened``) holds the
more surely for a call fewer, and stays.

A test may expect a verification to FAIL (``Assert.Throws``, a ``try`` that
catches it, an ``[ExpectedException]``), and one that fails no longer once
deleted turns that test red. So a verification is deleted only where that
cannot be, by a closed whitelist (:func:`_whole_statement`,
:class:`_Expectations`), every point of which must hold:

* it is a statement of its own, alone on its lines, directly in the body
  block of a method, nested in nothing (no ``try``, ``using``, ``if``, loop,
  lambda, local function or preprocessor region);
* the method carries a test attribute and no attribute but ``[Fact]``,
  ``[Theory]``, ``[Test]``, ``[TestCase]``, ``[TestMethod]``,
  ``[DataTestMethod]``, ``[InlineData]`` and ``[DataRow]``, none of which
  the checkout declares as a type or a ``using`` alias;
* the method is not ``override``, ``virtual``, ``abstract``, ``new`` or
  ``partial``, and its class is not ``partial`` nor derived from a class the
  checkout declares;
* its name is spelled nowhere else in the checkout (another test calling
  it, ``nameof``, a string);
* no C# file of its project names an exception a failed verification
  throws (``ReceivedCallsException``, ``MockException``,
  ``ExpectationException``, or a ``using`` alias of one) or an API that
  expects code to throw (``Assert.Throws…``, ``Assert.Catch…``, NUnit's
  ``Throws.…``, ``Record.Exception…``, ``Should().Throw…``);
* evaluating it runs no code the test may read afterwards
  (:func:`_side_effect_free`): the count, the matchers and Moq's ``Times``
  are literals, constants, ``default``, ``Arg.Any``/``It.IsAny``/``A<T>._``,
  ``Times.X`` of literals or constants, ``Arg.Is`` of one, or an
  ``Arg.Is``/``It.Is``/``That.Matches`` lambda of ``==``/``!=``/``&&``/``||``/``!``
  over its parameter, literals and constants, or a ``string`` test of its
  parameter against literals. A matcher that records the keys it saw, or a
  count computed by a call, would no longer run.

Any other verification refuses.

Other counts of the calls refuse whenever this flag's reads of the accessor
go: any C# file of the checkout reading the calls a double received
without naming the accessor (NSubstitute's ``ReceivedCalls()``, Moq's
``Invocations``, FakeItEasy's ``Fake.GetCalls``, asserted directly or through
FluentAssertions), which then counts one fewer; a call in ``Received.InOrder``; an any-key Moq setup that a
``VerifyAll()`` (or ``Verifiable()`` with ``Verify()``, a ``MockRepository``,
an undeclared base class) may check, in another file too (:mod:`flag_cleanup.cs_moq_reach`); and any other any-key answer, a
Moq setup's too, unless it is ONE value written in the same statement (a literal, or a parameter or
local written ``bool``) whose result is neither kept nor chained on (a
callback, a method group or a later ``AndDoes`` may keep a count the test
asserts).
"""

from __future__ import annotations

import functools
import os
import re
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass, replace
from pathlib import Path

from tree_sitter import Node

from flag_cleanup import mock_stubs, source_index, unused

#: Moq's members whose lambda only describes a call: a setup describes one to
#: answer, so its read is no call.
_MOQ_SETUPS = frozenset({"Setup", "SetupGet", "SetupSequence", "SetupProperty", "SetupSet"})
_MOQ_VERIFIES = frozenset({"Verify", "VerifyGet"})
#: NSubstitute's verification prefixes: a call made through one is counted, not made.
_NSUB_RECEIVED = frozenset({"Received", "ReceivedWithAnyArgs", "DidNotReceive", "DidNotReceiveWithAnyArgs"})
#: NSubstitute's answers: the call they follow configures the substitute.
_NSUB_ANSWERS = frozenset(
    {"Returns", "ReturnsForAnyArgs", "ReturnsNull", "ReturnsNullForAnyArgs", "Throws", "ThrowsAsync",
     "ThrowsForAnyArgs", "ThrowsAsyncForAnyArgs", "ReturnsForAll", "AndDoes"}
)
#: FakeItEasy's configurations of a ``A.CallTo`` specification.
_FIE_CONFIGURES = frozenset(
    {"Returns", "ReturnsLazily", "ReturnsNextFromSequence", "Throws", "ThrowsAsync", "Invokes", "DoesNothing",
     "CallsBaseMethod", "CallsWrappedMethod", "AssignsOutAndRefParameters", "AssignsOutAndRefParametersLazily",
     "Once", "Twice", "NumberOfTimes", "WhenArgumentsMatch", "WithReturnType", "Where"}
)
_UPPER_TIMES = re.compile(r"\bTimes\s*\.\s*(?:Never|AtMost(?:Once)?)\b|\bTimes\s*\.\s*Exactly\s*\(\s*0\s*\)")
_STRING_LITERAL = re.compile(r'@?"(?:[^"\\]|\\.)*"')
_DECLARED_STRING = re.compile(
    r'\b(?:const\s+string|static\s+readonly\s+string)\s+@?([A-Za-z_]\w*)\s*=\s*@?"((?:[^"\\]|\\.)*)"\s*;'
)


@dataclass(frozen=True)
class _Verification:
    path: str
    accessor: str
    #: The statement that is the whole verification, when deleting it leaves
    #: nothing else undone; ``None`` when it is not one.
    statement: Node | None
    text: str
    line: int
    #: Why it cannot be deleted though it is a statement of its own, if so.
    why: str | None = None


def apply(
    stub_pass: mock_stubs.Prepass,
    repo_dir: str,
    flag_key: str,
    accessors: tuple[str, ...],
    key_texts: dict[str, frozenset[str]],
    to_run: list[tuple[str, str, int, str, str]],
) -> dict[str, list[str]]:
    """Delete, in every C# file of the checkout, the verifications of a call
    of ``accessors`` with any key that only the reads this run folds can have
    satisfied, recording each edit in ``stub_pass``; the ones it cannot
    decide, as ``{path: ["line N: …"]}``, for the run to refuse. A Moq setup
    that a ``VerifyAll()`` in another file may check goes into ``to_run``, as
    ``(path, text read, line index, statement, why)``, for the pull request to
    list."""
    from flag_cleanup import cs_moq_reach, cs_moq_tests, git_ops

    names = sorted({a.rsplit(".", 1)[-1] for a in accessors if a}, key=len, reverse=True)
    if not names:
        return {}
    root = source_index.checkout_root(repo_dir)
    word = re.compile(r"\b(?:" + "|".join(re.escape(n) for n in names) + r")\b")
    texts: dict[str, str] = {}
    views: list[tuple[str, str]] = []
    for file in source_index.files(root, (".cs", ".razor", ".cshtml"), with_ignored=True):
        path = os.path.abspath(str(file.path))
        try:
            text = mock_stubs._read_exact(path)
        except (OSError, UnicodeDecodeError):
            continue
        if not word.search(text):
            continue
        if path.endswith(".cs"):
            texts[path] = text
        else:
            views.append((path, text))
    if not texts:
        return {}
    this_names = set(mock_stubs._checkout_key_names(root, flag_key))
    spelled = {f'"{flag_key}"', f'@"{flag_key}"', *(t for ts in key_texts.values() for t in ts)}
    others = _declared_strings(root, flag_key)
    key_regex = "|".join(re.escape(s) for s in sorted(spelled, key=len, reverse=True))
    matched_key = re.compile(mock_stubs.cs_matched_key(key_regex))

    def classify(argument: str) -> str:
        argument = re.sub(r"^\s*@?\w+\s*:\s*(?!:)", "", argument).strip()
        last = re.sub(r"\(\s*\)$", "", argument).rsplit(".", 1)[-1].lstrip("@")
        if argument in spelled or last in this_names or matched_key.fullmatch(argument):
            return "this"
        if _STRING_LITERAL.fullmatch(argument):
            return "other"
        if re.fullmatch(r"(?:@?[A-Za-z_]\w*\s*\.\s*)*@?[A-Za-z_]\w*", argument) and last in others:
            return "other"
        return "unknown"

    consts = _declared_consts(root)
    reads_this: set[str] = set()
    #: The declared types of the receivers of this flag's reads (None: one cannot be told).
    read_types: set[str] | None = set()
    survivors: dict[str, str] = {}
    verifications: list[_Verification] = []
    bases = _BaseChain(root)
    expectations = _Expectations(root)

    @functools.cache
    def tests() -> cs_moq_tests.Tests:
        return cs_moq_tests.Tests(expectations.texts(), root)

    #: ``(path, accessor, line, text, why)``: what refuses whenever this flag's reads of the accessor go.
    held: list[tuple[str, str, int, str, str]] = []
    #: Moq setups for any key that nothing in their own file or bases verifies: ``(path, accessor, call, text, bytes)``.
    setups: list[tuple[str, str, Node, str, bytes]] = []
    for path, text in sorted(texts.items()):
        data = text.encode("utf-8")
        tree = mock_stubs._PROFILES["csharp"].parse(text, "csharp")
        expects_failure = expectations.expects_failure(path)
        for call in _calls(tree, data, names):
            accessor = _callee(call, data)
            arguments = _arguments(call, data)
            kind, holder, upper, any_args, how = _context(call, data)
            # The key is the first argument; one naming this key anywhere makes it this key's.
            keyed = (
                "unknown" if not arguments
                else "this" if any(classify(a) == "this" for a in arguments)
                else classify(arguments[0])
            )
            if keyed == "unknown" and arguments and (rows := tests().row_keys(path, call)):
                # A `[Theory]`'s parameter whose every row is a literal: none this flag's.
                keyed = "other" if all(classify(row) == "other" for row in rows) else "unknown"
            if kind == "read":
                if keyed == "this":
                    reads_this.add(accessor)
                    typed = _read_type(call, data)
                    if typed is None or typed in _OBJECT:
                        read_types = None
                    elif read_types is not None:
                        read_types.add(typed)
                else:
                    survivors.setdefault(accessor, f"{_relative(path, root)}:{call.start_point[0] + 1}")
                continue
            if kind == "stub":
                # An answer for any key: one that runs code may keep a count the
                # test asserts; a Moq setup a `VerifyAll()` checks fails once the
                # last call goes.
                if keyed != "unknown" and not any_args:
                    continue
                why = None
                if how == "callback":
                    why = "answers it by running code, which may count the call this removal deletes"
                elif how == "moq" and bases.verifies_all(text, call, data, lambda: tests().verified_by_others(path, call)):
                    why = "is a Moq setup a `VerifyAll()` or `Verify()` of its mock may check, which fails once the last call goes"
                elif how == "unplain":
                    why = (
                        "answers it with something other than one literal written in the same statement, or its "
                        "setup is kept or chained on, so whether it counts the call this removal deletes cannot be told"
                    )
                if why is None and how == "moq":
                    setups.append((path, accessor, call, " ".join(_text(_statement_of(holder), data).split()), data))
                if why is not None:
                    statement = _statement_of(holder)
                    held.append((path, accessor, call.start_point[0] + 1, " ".join(_text(statement, data).split()), why))
                continue
            if how == "inorder":
                if keyed != "other":
                    held.append(
                        (path, accessor, holder.start_point[0] + 1, " ".join(_text(_statement_of(holder), data).split()),
                         "is part of an ordered verification (`Received.InOrder`), which cannot be cut")
                    )
                continue
            if upper or (keyed != "unknown" and not any_args):
                continue
            statement = None if expects_failure else _whole_statement(holder, data, expectations)
            shown = statement if statement is not None else holder
            why = None
            if statement is not None and not _side_effect_free(holder, data, set(names), consts):
                why = (
                    "an argument of it (the count, a matcher or `Times`) may run code the test then reads, "
                    "so it cannot be deleted"
                )
            verifications.append(
                _Verification(
                    path, accessor, statement, " ".join(_text(shown, data).split()), holder.start_point[0] + 1, why
                )
            )
    # A view's calls, read off the text: one spelling this key is the flag's
    # (deleting a verification that counted it never fails a test); any other
    # may be counted.
    this_word = re.compile(
        "|".join([re.escape(s) for s in spelled] + [rf"\b{re.escape(n)}\b" for n in sorted(this_names)])
    )
    for path, text in views:
        for at, line in enumerate(text.splitlines(), 1):
            for found in word.finditer(line):
                if not re.match(r"\s*(?:<[^<>]*>\s*)?\(", line[found.end():]):
                    continue
                if this_word.search(_parenthesised(line, line.index("(", found.end()))):
                    reads_this.add(found.group(0))
                else:
                    survivors.setdefault(found.group(0), f"{_relative(path, root)}:{at}")
    unresolved: dict[str, list[str]] = {}
    deletions: dict[str, list[_Verification]] = {}
    for path, accessor, line, shown, why in held:
        if accessor in reads_this:
            unresolved.setdefault(path, []).append(f"line {line}: `{shown}` {why}")
    reach = cs_moq_reach.Reach(expectations.texts(), root) if any(s[1] in reads_this for s in setups) else None
    for path, accessor, call, shown, data in setups:
        if reach is None or accessor not in reads_this:
            continue
        why = reach.why(path, call, data)
        if why is not None:
            unresolved.setdefault(path, []).append(f"line {call.start_point[0] + 1}: `{shown}` {why}")
        elif where := reach.may_check(path, call, data):
            setup = call
            while not (setup.type == "invocation_expression" and _callee(setup, data) in _MOQ_SETUPS):
                setup = setup.parent
            statement = _statement_of(setup)
            file, shown_as, line = where
            to_run.append((
                path, texts[path], statement.start_point[0], " ".join(_text(statement, data).split()),
                (file, expectations.texts()[file], line, shown_as),
            ))
    if reads_this:
        # A count of every call a double received names no accessor: it
        # counts the reads this removal deletes unless its double cannot be
        # one of an accessor's type (:class:`_Doubles`).
        doubles = _Doubles(expectations.texts(), read_types, frozenset(reads_this))
        for path, text in sorted(expectations.texts().items()):
            if not path.endswith(".cs") or not _COUNTS_CALLS.search(text):
                continue
            tree = mock_stubs._PROFILES["csharp"].parse(text, "csharp")
            data = text.encode("utf-8")
            for found in _COUNTS_CALLS.finditer(text):
                at = len(text[: found.start()].encode("utf-8"))
                if doubles.unrelated(tree, data, at, path):
                    continue
                line = text.count("\n", 0, found.start()) + 1
                shown = " ".join(text.splitlines()[line - 1].split())
                unresolved.setdefault(path, []).append(
                    f"line {line}: `{shown}` counts the calls a test double received without naming the accessor "
                    "(`ReceivedCalls()`, `Invocations`, `Fake.GetCalls`), so it may count the read this removal "
                    "deletes"
                )
    for found in verifications:
        if found.accessor not in reads_this:
            continue
        survivor = survivors.get(found.accessor)
        if survivor is not None or found.statement is None or found.why is not None:
            why = (
                f"{survivor} still calls `{found.accessor}`, so whether it still holds cannot be told"
                if survivor is not None
                else found.why
                if found.why is not None
                else (
                    "it is not a statement of its own directly in a test method's body (it is nested in a block, "
                    "a lambda or a helper, shares its line, or the test or its file may expect a verification to "
                    "fail), so it cannot be deleted"
                )
            )
            unresolved.setdefault(found.path, []).append(
                f"line {found.line}: `{found.text}` verifies a call of `{found.accessor}` with any key, which may "
                f"count the read this removal deletes; {why}"
            )
            continue
        deletions.setdefault(found.path, []).append(found)
    editable = {os.path.abspath(str(f.path)) for f in source_index.files(root, (".cs",), with_ignored=False)}
    for path, found in deletions.items():
        if path not in editable:
            unresolved.setdefault(path, []).extend(
                f"line {v.line}: `{v.text}` verifies a call of `{v.accessor}` with any key, which may count the "
                "read this removal deletes, in a file the run does not edit"
                for v in found
            )
    if unresolved:
        return unresolved
    for path, found in sorted(deletions.items()):
        text = texts[path]
        result = text
        for verification in sorted(found, key=lambda v: v.statement.start_byte, reverse=True):
            statement = verification.statement
            result = unused._delete_method(
                result,
                unused.Candidate(
                    verification.text, statement.start_byte, statement.end_byte, mock_stubs.VERIFICATION,
                    verification.text,
                ),
            )
        git_ops.before_writing([path])
        stub_pass.spelled[path] = path
        stub_pass.originals[path] = text
        stub_pass.removals[path] = [mock_stubs.Removal(mock_stubs.VERIFICATION, v.text) for v in found]
        stub_pass.edited[path] = result
        mock_stubs._write_exact(path, result)
    return {}


def _calls(tree: Node, data: bytes, names: list[str]):
    stack = [tree]
    while stack:
        node = stack.pop()
        stack.extend(node.children)
        if node.type == "invocation_expression" and _callee(node, data) in names:
            yield node


def _callee(call: Node, data: bytes) -> str | None:
    function = call.child_by_field_name("function")
    if function is None:
        return None
    if function.type == "member_access_expression":
        function = function.child_by_field_name("name")
    if function is not None and function.type == "generic_name":
        function = next((c for c in function.named_children if c.type == "identifier"), None)
    if function is None or function.type != "identifier":
        return None
    return _text(function, data).lstrip("@")


def _arguments(call: Node, data: bytes) -> list[str]:
    arguments = call.child_by_field_name("arguments")
    if arguments is None:
        return []
    return [_text(a, data) for a in arguments.named_children if a.type == "argument"]


def _member(invocation: Node, data: bytes) -> str | None:
    return _callee(invocation, data) if invocation is not None and invocation.type == "invocation_expression" else None


def _chain_above(node: Node, data: bytes) -> tuple[list[str], Node]:
    """The members called on ``node`` in a chain (``x.A().B()``), and the
    chain's outermost call."""
    members: list[str] = []
    top = node
    while (
        top.parent is not None
        and top.parent.type == "member_access_expression"
        and top.parent.child_by_field_name("expression") is not None
        and top.parent.child_by_field_name("expression").id == top.id
        and top.parent.parent is not None
        and top.parent.parent.type == "invocation_expression"
    ):
        top = top.parent.parent
        members.append(_callee(top, data) or "")
    return members, top


#: Members whose lambda or body ends the walk for an enclosing description.
_MEMBERS = frozenset(
    {"method_declaration", "constructor_declaration", "destructor_declaration", "operator_declaration",
     "conversion_operator_declaration", "accessor_declaration", "property_declaration", "indexer_declaration",
     "field_declaration", "event_declaration", "class_declaration", "struct_declaration", "record_declaration"}
)


def _lambda_invocation(node: Node, data: bytes) -> tuple[str | None, Node | None]:
    """The member a lambda is handed to as an argument, and that call."""
    argument = node.parent
    if argument is None or argument.type != "argument" or argument.parent is None:
        return None, None
    invocation = argument.parent.parent
    return _member(invocation, data), invocation


def _context(call: Node, data: bytes) -> tuple[str, Node, bool, bool, str | None]:
    """``(kind, holder, upper, any_args, how)`` of a call of the accessor:
    ``kind`` is ``stub`` (a description of a call to answer), ``verify`` (one
    counted; ``holder`` is the whole verification, ``upper`` whether it only
    bounds the count from above, ``any_args`` whether it ignores the
    arguments) or ``read`` (a call). ``how``: ``inorder`` for a call in a
    ``Received.InOrder`` lambda; ``callback`` for a stub whose answer runs code
    (a count kept by the test); ``moq`` for a Moq setup."""
    # NSubstitute's `Received.InOrder(() => …)`: every call in it, at any depth, is counted.
    node = call.parent
    while node is not None and node.type not in _MEMBERS:
        if node.type in ("lambda_expression", "anonymous_method_expression"):
            member, invocation = _lambda_invocation(node, data)
            if member == "InOrder":
                return "verify", invocation, False, False, "inorder"
        node = node.parent
    function = call.child_by_field_name("function")
    receiver = function.child_by_field_name("expression") if function is not None and function.type == "member_access_expression" else None
    # NSubstitute: `features.Received(1).IsEnabled(…)`.
    prefix = _member(receiver, data)
    if prefix in _NSUB_RECEIVED:
        args = _arguments(receiver, data)
        upper = prefix.startswith("DidNotReceive") or (bool(args) and args[0].strip() == "0")
        return "verify", call, upper, prefix.endswith("WithAnyArgs"), None
    members, top = _chain_above(call, data)
    if members and members[0] in _NSUB_ANSWERS:
        runs = "AndDoes" in members or "=>" in " ".join(_arguments(top, data)) or _answers_with_code(call, data)
        plain = members[0] in ("Returns", "ReturnsForAnyArgs") and len(members) == 1 and _one_literal_statement(top, data)
        how = "callback" if runs else None if plain else "unplain"
        return "stub", call, False, any(m.endswith("ForAnyArgs") for m in members), how
    # A lambda describing the call: Moq's, FakeItEasy's, NSubstitute's `When`.
    node = call.parent
    while node is not None and not node.type.endswith("_statement") and node.type not in (
        "method_declaration", "constructor_declaration", "arrow_expression_clause",
    ):
        if node.type in ("lambda_expression", "anonymous_method_expression"):
            member, invocation = _lambda_invocation(node, data)
            if member == "When":
                return "stub", call, False, False, "callback"  # NSubstitute's `When(…).Do(…)`
            if member in _MOQ_SETUPS:
                above, top = _chain_above(invocation, data)
                runs = "Callback" in above or "=>" in " ".join(
                    a for m, a in _chain_arguments(invocation, data) if m.startswith("Returns")
                )
                # One value written in the same statement, nothing kept to
                # chain on later: a separate `setup.Callback(…)` or a method
                # group (`Returns(Count)`) may count the call.
                plain = above in (["Returns"], ["ReturnsAsync"]) and _one_literal_statement(top, data)
                return "stub", call, False, False, "callback" if runs else "moq" if plain else "unplain"
            if member in _MOQ_VERIFIES:
                times = " ".join(_arguments(invocation, data)[1:])
                return "verify", invocation, bool(_UPPER_TIMES.search(times)), False, None
            if member == "CallTo":
                above, top = _chain_above(invocation, data)
                if any(m.startswith("MustNotHaveHappened") for m in above):
                    return "verify", top, True, False, None
                if any(m.startswith("MustHaveHappened") for m in above):
                    return "verify", top, False, "WithAnyArguments" in above, None
                if above and all(m in _FIE_CONFIGURES or m == "WithAnyArguments" for m in above):
                    runs = any(m in ("Invokes", "ReturnsLazily") for m in above)
                    plain = above == ["Returns"] and _one_literal_statement(top, data)
                    how = "callback" if runs else None if plain else "unplain"
                    return "stub", call, False, "WithAnyArguments" in above, how
                # Held, or chained to what this does not know: counted as a verification it cannot delete.
                return "verify", invocation, False, "WithAnyArguments" in above, None
            break  # a lambda that runs the call: a read
        node = node.parent
    return "read", call, False, False, None


_LITERALS = frozenset(
    {"boolean_literal", "null_literal", "integer_literal", "real_literal", "string_literal", "character_literal",
     "verbatim_string_literal", "raw_string_literal"}
)


_BOOL_TYPES = frozenset({"bool", "bool?", "Boolean", "Boolean?", "System.Boolean", "System.Boolean?"})


def _one_literal_statement(answer: Node, data: bytes) -> bool:
    """Whether ``answer`` (the last call of an answer chain) takes ONE value
    and is the whole of an expression statement (or of a ``void`` member's
    ``=>`` body): nothing keeps its value to
    chain a callback on later, and no method group or computation answers.
    The value is a literal, or a name the enclosing member declares exactly
    once, as a parameter or local written ``bool`` (a ``[Theory]``'s row
    value): a ``bool`` is never a delegate, so no code runs to answer."""
    arguments = answer.child_by_field_name("arguments")
    given = [a for a in arguments.named_children if a.type == "argument"] if arguments is not None else []
    if len(given) != 1 or len(given[0].named_children) != 1:
        return False
    value = given[0].named_children[0]
    if value.type not in _LITERALS and not (value.type == "identifier" and _bool_name(value, data)):
        return False
    parent = answer.parent
    if parent is not None and parent.type == "expression_statement":
        return True
    # `void M(I f) => f.IsEnabled(…).Returns(true);`: the body of a member
    # returning nothing, so its value goes nowhere either. A lambda's body
    # may be returned to its caller and is not taken.
    if parent is None or parent.type != "arrow_expression_clause":
        return False
    member = parent.parent
    returns = member.child_by_field_name("returns" if member.type == "method_declaration" else "type") if member is not None else None
    return (
        member is not None
        and member.type in ("method_declaration", "local_function_statement")
        and returns is not None
        and data[returns.start_byte:returns.end_byte] == b"void"
    )


def _bool_name(name: Node, data: bytes) -> bool:
    """Whether the member enclosing ``name`` declares it exactly once, as a
    parameter or a local whose written type is ``bool``."""
    member = name.parent
    while member is not None and member.type not in (
        "method_declaration", "constructor_declaration", "local_function_statement", "accessor_declaration",
    ):
        member = member.parent
    if member is None:
        return False
    spelled = _text(name, data)
    types: list[str] = []
    stack = [member]
    while stack:
        node = stack.pop()
        stack.extend(node.children)
        if node.type == "parameter":
            named = node.child_by_field_name("name")
            if named is not None and _text(named, data) == spelled:
                written = node.child_by_field_name("type")
                types.append(_text(written, data) if written is not None else "")
        elif node.type == "variable_declaration":
            written = node.child_by_field_name("type")
            for declarator in (c for c in node.named_children if c.type == "variable_declarator"):
                named = declarator.child_by_field_name("name") or next(
                    (c for c in declarator.named_children if c.type == "identifier"), None
                )
                if named is not None and _text(named, data) == spelled:
                    types.append(_text(written, data) if written is not None else "")
        elif node.type in ("lambda_expression", "local_function_statement", "foreach_statement",
                           "declaration_pattern", "catch_declaration") and node.id != member.id:
            # Another binder of the name would shadow it: counted as a declaration of no type.
            if spelled in {_text(c, data) for c in node.named_children if c.type == "identifier"}:
                types.append("")
    return len(types) == 1 and re.sub(r"\s+", "", types[0]) in _BOOL_TYPES


def _answers_with_code(call: Node, data: bytes) -> bool:
    """An NSubstitute answer chain handed a lambda anywhere (`Returns(x => …)`)."""
    return any("=>" in a or "delegate" in a for _m, a in _chain_arguments(call, data))


def _chain_arguments(node: Node, data: bytes) -> list[tuple[str, str]]:
    """``(member, argument text)`` of each call chained on ``node``."""
    found: list[tuple[str, str]] = []
    top = node
    while (
        top.parent is not None
        and top.parent.type == "member_access_expression"
        and top.parent.parent is not None
        and top.parent.parent.type == "invocation_expression"
    ):
        top = top.parent.parent
        found.append((_callee(top, data) or "", " ".join(_arguments(top, data))))
    return found


#: What a test catches a failed verification by: a file naming one may expect
#: any verification in it to fail, wherever it stands.
_FAILED_VERIFICATIONS = ("ReceivedCallsException", "MockException", "ExpectationException")
_CATCHES = (
    r"\bAssert\s*\.\s*(?:Throws|ThrowsAsync|ThrowsAny|ThrowsAnyAsync|ThrowsException|ThrowsExceptionAsync"
    r"|ThrowsExactly|ThrowsExactlyAsync|Catch|CatchAsync)\b"
    r"|\bThrows\s*\.\s*\w"
    r"|\bRecord\s*\.\s*Exception(?:Async)?\b"
    r"|\bShould\s*\(\s*\)\s*\.\s*(?:Throw|ThrowAsync|ThrowExactly|ThrowExactlyAsync)\b"
)
#: Counts of a double's calls that name no accessor.
_COUNTS_CALLS = re.compile(r"\bReceivedCalls\s*\(|\.\s*Invocations\b|\bGetCalls\s*\(")
#: The attributes marking a test method (xUnit, NUnit, MSTest), by simple name.
_TEST_ATTRIBUTES = frozenset({"Fact", "Theory", "Test", "TestCase", "TestMethod", "DataTestMethod"})
#: Every attribute a method whose verification goes may carry: the test
#: markers and the rows of a data-driven test. Anything else (an alias, a
#: custom attribute, an expected exception) may expect the test to fail.
_ALLOWED_ATTRIBUTES = _TEST_ATTRIBUTES | {"InlineData", "DataRow"}


_TYPE_HEAD = re.compile(
    r"\b(class|interface|record|struct)\s+@?(\w+)\s*(?:<[^<>{};]*>)?\s*(?:\([^(){};]*\))?\s*"
    r"(?::\s*([^{;]*?))?\s*(?:\bwhere\b[^{;]*)?[{;]"
)
#: Calls whose type argument is the type of the double they return.
_CREATES = frozenset({"For", "ForPartsOf", "Fake", "GetDependency", "Of"})
_OBJECT = frozenset({"object", "Object", "dynamic"})
#: Marks, in :meth:`_Doubles._may_derive`'s ``seen``, a name already read
#: through an alias (no identifier spells it).
_DEALIASED = "<alias>"


_USING = re.compile(r"^[\s\ufeff]*(global\s+)?using\s+(?!static\b)(?!@?\w+\s*=)([\w.]+)\s*;", re.M)


#: Namespace roots of the platform and of the general test libraries: none
#: of their types derives from a type of an application's packages.
_FOUNDATION = ("System", "Microsoft", "Xunit", "NUnit", "NSubstitute", "Moq", "FakeItEasy", "AutoFixture",
               "FluentAssertions", "Shouldly")


def _platform(namespace: str) -> bool:
    return any(namespace == root or namespace.startswith(root + ".") for root in _FOUNDATION)


_ALIAS = re.compile(r"using\s+(?:static\s+)?@?(\w+)\s*=\s*([^;]+?)\s*;")
_GLOBAL_BEFORE = re.compile(r"global\s*$")


def _aliases(text: str) -> tuple[dict[str, str], dict[str, str]]:
    """The file's ``using X = T;`` aliases and its ``global using X = T;``
    ones, read anywhere in the text (one in a string or comment only adds)."""
    local: dict[str, str] = {}
    shared: dict[str, str] = {}
    for found in _ALIAS.finditer(text):
        if found.start() and (text[found.start() - 1].isalnum() or text[found.start() - 1] in "_.@"):
            continue
        is_global = _GLOBAL_BEFORE.search(text, max(0, found.start() - 16), found.start()) is not None
        (shared if is_global else local)[found.group(1)] = found.group(2)
    return local, shared


def _file_facts(text: str) -> tuple[set[str], set[str], list[tuple[str, set[str], set[str]]], bool, list[str],
                                    tuple[dict[str, str], dict[str, str]]]:
    """What :class:`_Doubles` reads of one file: the namespaces it declares,
    its global ``using``s, its types with the names inside their bases' type
    arguments and their bases (as spelled), whether
    it makes a double by a non-generic ``Substitute.For(…)``, the types Moq's
    ``As<Y>`` or FakeItEasy's ``Implements`` add to a double, and its
    aliases (:func:`_aliases`)."""
    declared = [
        (name, set(re.findall(r"\w+", " ".join(re.findall(r"<([^{;]*)>", bases)))), {
            re.sub(r"\s+", "", b).split("<", 1)[0].replace("global::", "")
            for b in re.sub(r"<[^<>]*>", "", re.sub(r"<[^<>]*>", "", re.sub(r"\([^()]*\)", "", bases))).split(",")
            if b.strip()
        })
        for _kind, name, bases in _TYPE_HEAD.findall(text)
    ]
    wide = [
        (found.group(1) or found.group(2) or found.group(3)).replace("global::", "")
        for found in re.finditer(r"\.\s*As\s*<\s*([\w.]+)|\bImplements\s*(?:<\s*([\w.]+)|\(\s*typeof\s*\(\s*([\w.]+))", text)
    ]
    return (
        set(re.findall(r"(?<![\w.])namespace\s+([\w.]+)", text)),
        {m.group(2) for m in _USING.finditer(text) if m.group(1)},
        declared,
        re.search(r"\bSubstitute\s*\.\s*(?:For|ForPartsOf)\s*\(", text) is not None,
        wide,
        _aliases(text),
    )


class _LockGraph:
    """The packages a project's NuGet lock file (``packages.lock.json``)
    resolves and what each depends on, every target framework together."""

    def __init__(self, packages: dict[str, set[str]]) -> None:
        self._packages = packages

    @classmethod
    def read(cls, project: str) -> _LockGraph | None:
        import json

        try:
            data = json.loads(Path(project, "packages.lock.json").read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            return None
        packages: dict[str, set[str]] = {}
        frameworks = data.get("dependencies") if isinstance(data, dict) else None
        if not isinstance(frameworks, dict):
            return None
        for resolved in frameworks.values():
            if not isinstance(resolved, dict):
                return None
            for package, entry in resolved.items():
                if not isinstance(entry, dict):
                    return None
                if entry.get("type") == "Project":
                    continue
                packages.setdefault(package.casefold(), set()).update(
                    d.casefold() for d in (entry.get("dependencies") or {})
                )
        return cls(packages)

    def holders(self, namespace: str) -> set[str]:
        """The packages that may hold ``namespace``: each whose ID is it or a
        dotted prefix of it."""
        folded = namespace.casefold()
        return {p for p in self._packages if folded == p or folded.startswith(p + ".")}

    def reaches(self, package: str, targets: set[str]) -> bool:
        seen: set[str] = set()
        queue = [package]
        while queue:
            current = queue.pop()
            if current in targets:
                return True
            if current in seen:
                continue
            seen.add(current)
            queue.extend(self._packages.get(current, ()))
        return False


def _msbuild_sdks(root: str) -> set[str] | None:
    """The MSBuild SDKs the checkout's project files and ``global.json``
    declare explicitly (``<Project Sdk="…">``, ``<Sdk Name="…">``,
    ``<Import Sdk="…">``, ``msbuild-sdks``), case-folded; ``None`` when one
    cannot be read."""
    import json

    found: set[str] = set()
    for source in source_index.files(root, (".csproj", ".props", ".targets"), with_ignored=True):
        try:
            text = Path(source.path).read_text(encoding="utf-8-sig", errors="replace")
        except OSError:
            return None
        for spelled in re.findall(r"""\bSdk\s*=\s*["']([^"']*)["']""", text):
            found |= {part.split("/", 1)[0].strip().casefold() for part in spelled.split(";") if part.strip()}
        found |= {n.casefold() for n in re.findall(r"""<Sdk\b[^>]*\bName\s*=\s*["']([^"']+)["']""", text)}
    folders = {os.path.normpath(root)}
    for source in source_index.files(root, (".csproj",), with_ignored=True):
        folder = os.path.dirname(str(source.path))
        while folder.startswith(os.path.normpath(root)) and folder not in folders:
            folders.add(folder)
            folder = os.path.dirname(folder)
    for folder in sorted(folders):
        candidate = Path(folder, "global.json")
        if not candidate.is_file():
            continue
        try:
            data = json.loads(candidate.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            return None
        sdks = data.get("msbuild-sdks") if isinstance(data, dict) else None
        if isinstance(sdks, dict):
            found |= {k.casefold() for k in sdks}
    return found


_LOCKED_PROPERTY = re.compile(r"<RestoreLockedMode\b[^>]*>\s*true\s*</RestoreLockedMode\s*>", re.IGNORECASE)
_LOCKED_RUN = re.compile(
    r"dotnet\s+(?:restore|build)\b[^\n]*(?:--locked-mode\b|[-/]p(?:roperty)?:RestoreLockedMode=true\b)", re.IGNORECASE
)


def _ci_locks(root: str) -> bool:
    """Whether a CI workflow of the checkout runs ``dotnet restore`` or
    ``dotnet build`` in locked mode."""
    workflows = Path(root, ".github", "workflows")
    candidates = sorted(workflows.glob("*.y*ml")) if workflows.is_dir() else []
    candidates += [Path(root, n) for n in ("azure-pipelines.yml", ".gitlab-ci.yml") if Path(root, n).is_file()]
    for candidate in candidates:
        try:
            text = candidate.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if _LOCKED_RUN.search(re.sub(r"\\\s*\n\s*", " ", text)):
            return True
    return False


#: Asked by :func:`_bound_creations` whether a field's only write in the
#: checkout is its declaration's initializer; unset, it never is.
_ONLY_INITIALIZED: ContextVar[Callable[[str, Node, bytes], bool] | None] = ContextVar(
    "only_initialized", default=None
)


class _Doubles:
    """Whether a count of every call a double received may count a read of
    an accessor this removal deletes.

    Closed. ``D`` is the declared type of each deleted read's receiver (the
    enclosing type for an unqualified or ``this.`` call); a read whose
    receiver's type cannot be told leaves every count counted.

    A count that only looks at calls of other names counts none
    (:func:`_name_filter`), unless the checkout declares an accessor as an
    extension method, whose body may call members of any name.

    Otherwise the counted object is traced, in its file, to the doubles it
    may be (:func:`_creations`: ``Substitute.For<X…>()``, ``ForPartsOf<X>``,
    ``A.Fake<X>``, ``GetDependency<X>``, ``Mock.Of<X>``, Moq's ``new
    Mock<X>()``, through locals, fields, the class's methods' returns, tuples,
    switch arms and a private method's arguments; a field only when nothing
    in the checkout but its initializer may write it, :func:`_writes_field`).
    ``using`` aliases (file, global and MSBuild ones) are read as what they
    stand for, in creations and base lists alike; one an accessor's name
    aliases joins the accessors, and one that cannot be read relates
    everything. A double implements exactly
    its types and their bases, so it may be an accessor's object only when one
    of its types may derive from ``D`` or be ``D`` (:meth:`_may_derive`):

    * a type of the checkout: when its bases, walked, reach ``D`` or one that
      may;
    * a type of the platform or a general test library (:data:`_FOUNDATION`):
      never, while ``D`` is outside them (the checkout declares it, or the
      namespaces every file spelling it imports or qualifies it with are all
      outside them). A name not qualified is one of these when every
      namespace that may hold it is (the file's ``using``s, the checkout's
      global ones and MSBuild ``<Using>`` items), or when another file of the
      same project spells it importing only such namespaces, every one of
      which this file imports itself: the name is in exactly one of them, and
      a second home among this file's imports would not compile;
    * any other (a package's) type: only when the package that may hold it
      depends on the one that may hold ``D``, read from the project's NuGet
      lock file (``packages.lock.json`` beside its one ``.csproj``), trusted
      only when restore is locked (``RestoreLockedMode`` in the project,
      ``Directory.Build.props`` or ``Directory.Packages.props``, or a CI
      workflow restoring with ``--locked-mode``): a lock restore does not
      check may be stale. The packages that may hold a namespace are those
      whose ID is it or a dotted prefix of it. ``D``'s home is known only
      when a listed ID, or an MSBuild SDK the checkout declares
      (``<Sdk Name>``, ``Sdk="…"``, ``global.json`` ``msbuild-sdks``), maps
      its namespace; an SDK's no lock file lists, so nothing depends on it.
      With ``D``'s home unknown, a namespace no listed package holds, or a
      project without a trusted lock file, a package type may derive from
      ``D``.

    An object that cannot be traced falls back to its declared type ``T``
    (:func:`_static_type`, ``GetRequiredService<T>``/``GetService<T>``
    included), related to ``D`` in both directions: equal, among the other's
    bases, or either walk meeting a base the checkout does not declare while
    the other type is not the checkout's either. ``object``/``dynamic`` are
    always related. Even unrelated, ``T`` may be ``D`` too in one object made
    elsewhere (DI, a fixture, a parameter), so the count stays counted
    unless ``T`` is the checkout's (no package type implements it), no
    checkout type reaches both (:meth:`_both_types`: bases, their type
    arguments, every part of a partial type, a base an alias hides) and no
    double anywhere is made of several types one of which may derive from
    ``D`` (:meth:`_several_types`). Moq's ``.As<Y>()``, FakeItEasy's ``Implements``, or a
    non-generic ``Substitute.For(…)`` anywhere with a ``Y`` that may derive
    from ``D`` leaves every count counted.

    Residual risk: a double made by an API not listed or by reflection; a
    package type in one of the checkout's namespaces, or in a namespace
    unlike its package's ID; a type of ``D``'s name in a namespace the SDK
    imports implicitly; an accessor that is a package's extension method
    calling a member of a name a count filters to."""

    def __init__(self, texts: dict[str, str], accessor_types: set[str] | None,
                 accessor_names: frozenset[str] = frozenset()) -> None:
        from flag_cleanup import cross_file_csharp

        self._names = accessor_names
        self._extension: bool | None = None

        self._decls: dict[str, list[tuple[set[str], str]]] = {}
        self._aliases: dict[str, dict[str, str]] = {}
        self._global_aliases: dict[str, str] = {}
        #: The names inside each checkout type's bases' type arguments.
        self._arguments: dict[str, set[str]] = {}
        self._both: dict[str, bool] = {}
        self._several: bool | None = None
        self._aside: dict[tuple[str, bool], bool] = {}
        self._namespaces: set[str] = set()
        self._global: set[str] = set()
        self._everything = accessor_types is None
        widened: list[tuple[str, str]] = []
        cs = {path: text for path, text in texts.items() if path.endswith(".cs")}
        memo = source_index.run_memo("cs_matcher_verifications.double_facts")
        for path, text in cs.items():
            kept = memo.get(path) if memo is not None else None
            facts = kept[1] if kept is not None and kept[0] == text else _file_facts(text)
            if memo is not None:
                memo[path] = (text, facts)
            namespaces, global_usings, declared, untyped, wide, (local, shared) = facts
            self._namespaces |= namespaces
            self._global |= global_usings
            self._aliases[path] = local
            self._global_aliases.update(shared)
            for name, arguments, bases in declared:
                self._decls.setdefault(name, []).append((bases, path))
                self._arguments.setdefault(name, set()).update(arguments or ())
            self._everything |= untyped
            widened += [(name, path) for name in wide]
        root = source_index.checkout_root(next(iter(texts), ".")) if texts else "."
        items, readable = cross_file_csharp.msbuild_usings(root)
        self._everything |= not readable
        self._global |= {u.target for u in items if u.kind == "namespace" and u.target}
        for item in items:
            if item.kind == "alias" and item.alias:
                self._global_aliases[item.alias] = item.target or "?"
        self._texts = cs
        self._all_texts = texts
        self._root = root
        self._locks: dict[str, _LockGraph | None] = {}
        self._sdks: set[str] | None | bool = False
        self._ci_locked: bool | None = None
        self._accessors = set(accessor_types or ())
        # An accessor type spelled through an alias is also its target.
        for accessor in list(self._accessors):
            for target in self._alias_targets(accessor):
                if target is None:
                    self._everything = True
                else:
                    self._accessors.add(target.rpartition(".")[2])
        #: Each accessor type's possible home namespaces (``None``: the checkout's).
        self._homes = {d: self._accessor_homes(d) for d in self._accessors}
        self._outside = {
            d: homes is None or (bool(homes) and not any(_platform(n) for n in homes)) for d, homes in self._homes.items()
        }
        if any(self._may_derive(name, path) for name, path in widened):
            self._everything = True

    # --- namespaces -------------------------------------------------------

    def _scope(self, path: str) -> set[str]:
        text = self._texts.get(path, "")
        return {m.group(2) for m in _USING.finditer(text)} | self._global

    def _own(self, path: str) -> set[str]:
        """The namespaces ``path`` imports itself."""
        return {m.group(2) for m in _USING.finditer(self._texts.get(path, ""))}

    def _alias_targets(self, name: str) -> list[str | None]:
        """What an alias called ``name`` stands for, in any file (``None``
        for a target that is not a plain dotted name)."""
        found = [a.get(name) for a in self._aliases.values()] + [self._global_aliases.get(name)]
        return [_plain_target(t) for t in found if t is not None]

    def _dealias(self, spelled: str, path: str) -> str | None:
        """``spelled`` with an alias it starts with, in ``path`` or global,
        replaced by its target; ``None`` when that target is not a plain
        dotted name."""
        first, dot, rest = spelled.partition(".")
        target = self._aliases.get(path, {}).get(first, self._global_aliases.get(first))
        if target is None:
            return spelled
        plain = _plain_target(target)
        return None if plain is None else plain + dot + rest

    def _resolved_to_platform(self, name: str, path: str) -> bool:
        """Whether ``name``, spelled in ``path`` and declared nowhere in the
        checkout, is a platform type by the namespaces another file of the same
        project imports: one whose possible homes are all the platform's holds
        it in exactly one of them, and when ``path`` imports each of those
        itself (or shares it as the project's), a second home among its own
        imports would not compile."""
        project = self._project(path)
        if project is None:
            return False
        own = self._own(path)
        word = re.compile(rf"(?<![\w.]){re.escape(name)}(?!\w)")
        for other, text in self._texts.items():
            if other == path or name not in text or self._project(other) != project:
                continue
            code = re.sub(r"/\*.*?\*/|//[^\n]*", "", text, flags=re.S)
            if not word.search(code) or re.search(rf"\busing\s+{re.escape(name)}\s*=", code):
                continue
            imported = self._own(other) - self._namespaces
            if all(_platform(n) for n in imported | (self._global - self._namespaces)) and imported <= own:
                return True
        return False

    def _accessor_homes(self, accessor: str) -> set[str] | None:
        """The namespaces that may hold the accessor type ``accessor``:
        ``None`` when the checkout declares it, else the namespaces every file
        spelling it (comments aside) brings in, by its own ``using``s or by
        qualifying it (empty: unknown)."""
        if accessor in self._decls:
            return None
        word = re.compile(rf"(?<![\w.]){re.escape(accessor)}(?!\w)")
        qualified = re.compile(rf"(?<![\w.])((?:global::)?[\w.]+)\s*\.\s*{re.escape(accessor)}(?!\w)")
        homes: set[str] | None = None
        for text in self._texts.values():
            if accessor not in text:
                continue
            code = re.sub(r"/\*.*?\*/|//[^\n]*", "", text, flags=re.S)
            spelled = {q.replace("global::", "") for q in qualified.findall(code)}
            if word.search(code):
                spelled |= {m.group(2) for m in _USING.finditer(code) if not m.group(1)} - self._namespaces
            elif not spelled:
                continue
            homes = spelled if homes is None else homes & spelled
        return homes or set()

    # --- packages ---------------------------------------------------------

    def _project(self, path: str) -> str | None:
        """The directory of the one project file nearest above ``path``."""
        folder = os.path.dirname(path)
        while True:
            try:
                projects = [n for n in os.listdir(folder) if n.endswith(".csproj")]
            except OSError:
                return None
            if len(projects) == 1:
                return folder
            if projects or os.path.normpath(folder) == os.path.normpath(self._root):
                return None
            parent = os.path.dirname(folder)
            if parent == folder:
                return None
            folder = parent

    def _lock(self, path: str) -> _LockGraph | None:
        """The NuGet lock file of ``path``'s project, or ``None``: also when
        restore is not locked, so the file may be stale (:meth:`_locked`)."""
        project = self._project(path)
        if project is None:
            return None
        if project not in self._locks:
            self._locks[project] = _LockGraph.read(project) if self._locked(project) else None
        return self._locks[project]

    def _locked(self, project: str) -> bool:
        """Whether restore of ``project`` fails on a lock file that no longer
        matches: ``RestoreLockedMode`` true in its project file or a
        ``Directory.Build.props``/``Directory.Packages.props`` at or above it,
        or a CI workflow restoring or building with ``--locked-mode``."""
        folder = project
        while True:
            try:
                names = os.listdir(folder)
            except OSError:
                names = []
            for name in names:
                if name.endswith(".csproj") and folder == project or name in (
                    "Directory.Build.props", "Directory.Packages.props"
                ):
                    try:
                        text = Path(folder, name).read_text(encoding="utf-8-sig", errors="replace")
                    except OSError:
                        continue
                    if _LOCKED_PROPERTY.search(text):
                        return True
            if os.path.normpath(folder) == os.path.normpath(self._root):
                break
            parent = os.path.dirname(folder)
            if parent == folder:
                break
            folder = parent
        if self._ci_locked is None:
            self._ci_locked = _ci_locks(self._root)
        return self._ci_locked

    def _home_known(self, home: str, graph: _LockGraph) -> bool:
        """Whether ``home`` (an accessor type's namespace) belongs to a
        package the lock file lists, or to an MSBuild SDK the checkout
        declares, by an ID that is it or a dotted prefix of it."""
        if graph.holders(home):
            return True
        if self._sdks is False:
            self._sdks = _msbuild_sdks(self._root)
        folded = home.casefold()
        return self._sdks is not None and any(folded == s or folded.startswith(s + ".") for s in self._sdks)

    def _package_may_derive(self, name: str, qualifier: str, path: str) -> bool:
        """Whether ``name`` (qualified by ``qualifier``, if not empty), spelled
        in ``path`` and not the checkout's, may derive from an accessor's
        type."""
        if not all(self._outside.values()):
            return True
        if qualifier:
            # A qualified name is read from the global namespace, the enclosing
            # ones (the checkout's) or an alias (which no package holds).
            if re.search(rf"\busing\s+{re.escape(qualifier.split('.', 1)[0])}\s*=", self._texts.get(path, "")):
                return True
            others = set() if _platform(qualifier) else {qualifier}
        elif self._resolved_to_platform(name, path):
            return False
        else:
            others = {n for n in self._scope(path) if n not in self._namespaces and not _platform(n)}
        if not others:
            return False
        graph = self._lock(path)
        if graph is None:
            return True
        targets: set[str] = set()
        for homes in self._homes.values():
            for home in homes or ():
                if not self._home_known(home, graph):
                    return True
                targets |= graph.holders(home)
        for namespace in others:
            holders = graph.holders(namespace)
            if not holders or any(graph.reaches(p, targets) for p in holders):
                return True
        return False

    # --- types ------------------------------------------------------------

    def _may_derive(self, spelled: str, path: str, seen: frozenset[str] = frozenset()) -> bool:
        """Whether a double of the type ``spelled`` (maybe qualified) in
        ``path`` may also be an object of an accessor's type ``D``. An alias
        is read as its target, and as the name itself (a type of the
        enclosing namespace wins over an alias); one standing for anything
        but a plain dotted name may."""
        if _DEALIASED in seen:
            seen = seen - {_DEALIASED}  # a target is never read through another alias
        else:
            target = self._dealias(spelled, path)
            if target is None:
                return True
            if target != spelled and self._may_derive(target, path, seen | {_DEALIASED}):
                return True
        qualifier, _, name = spelled.rpartition(".")
        if name in self._accessors:
            return True
        if name in seen:
            return False
        foreign = bool(qualifier) and not any(n == qualifier or n.endswith("." + qualifier) for n in self._namespaces)
        if name not in self._decls or foreign:
            return self._package_may_derive(name, qualifier, path)
        for bases, declared in self._decls[name]:
            for base in bases:
                if base in _OBJECT:
                    continue
                if self._may_derive(base, declared, seen | {name}):
                    return True
        return False

    def _supers(self, name: str) -> tuple[set[str], bool]:
        found: set[str] = set()
        unknown = name not in self._decls and name not in _OBJECT
        queue = [name]
        while queue:
            for spelled_bases, path in self._decls.get(queue.pop(), ()):
                bases: set[str] = set()
                for spelled in spelled_bases:
                    target = self._dealias(spelled, path)
                    if target is None:
                        unknown = True
                        continue
                    bases |= {spelled.rsplit(".", 1)[-1], target.rsplit(".", 1)[-1]}
                for base in bases:
                    if base in found or base in _OBJECT:
                        continue
                    found.add(base)
                    if base in self._decls:
                        queue.append(base)
                    else:
                        unknown = True
        return found, unknown

    def _related(self, typed: str, accessor: str) -> bool:
        if typed == accessor or typed in _OBJECT:
            return True
        up, up_unknown = self._supers(typed)
        down, down_unknown = self._supers(accessor)
        if accessor in up or typed in down:
            return True
        return (up_unknown and accessor not in self._decls) or (down_unknown and typed not in self._decls)

    def _extension_accessor(self) -> bool:
        """Whether the checkout declares an accessor as an extension method,
        whose body may call members of any name on the double."""
        if self._extension is None:
            pattern = re.compile(
                r"\b(?:" + "|".join(map(re.escape, sorted(self._names))) + r")\s*(?:<[^<>()]*>)?\s*\(\s*this\b"
            ) if self._names else None
            self._extension = pattern is not None and any(pattern.search(t) for t in self._texts.values())
        return self._extension

    def unrelated(self, root: Node, data: bytes, at: int, path: str) -> bool:
        """Whether the count at byte ``at`` of ``path`` counts a double that is
        never one of an accessor's type, or only calls of other names."""
        node = root.descendant_for_byte_range(at, at + 1)
        while node is not None and node.type != "member_access_expression":
            node = node.parent
        if node is None:
            return False
        name = _tx(node.child_by_field_name("name"), data)
        receiver = node.child_by_field_name("expression")
        moq = name == "Invocations"
        if name == "GetCalls":
            call = node.parent
            if _tx(receiver, data) != "Fake" or call is None or call.type != "invocation_expression":
                return False
            given = [a for a in call.child_by_field_name("arguments").named_children if a.type == "argument"]
            receiver = given[0].named_children[-1] if len(given) == 1 and given[0].named_children else None
        elif name not in ("ReceivedCalls", "Invocations"):
            return False
        sequence = node.parent if name == "ReceivedCalls" or name == "GetCalls" else node
        if sequence is not None and (name == "Invocations" or sequence.type == "invocation_expression"):
            names = _name_filter(sequence, data)
            if names is not None and not names & self._names and not self._extension_accessor():
                return True
        if self._everything:
            return False
        token = _ONLY_INITIALIZED.set(lambda name, declarator, data: self._only_initialized(name, declarator, data, path))
        try:
            made = _creations(receiver, data, moq, ())
        finally:
            _ONLY_INITIALIZED.reset(token)
        if made is not None:
            return not any(self._may_derive(t, path) for types in made for t in types)
        typed = _static_type(receiver, data, moq)
        if typed is None:
            return False
        target = self._dealias(typed, path)
        if target is None:
            return False
        names = {typed, target.rsplit(".", 1)[-1]}
        if any(self._related(t, d) for t in names for d in self._accessors):
            return False
        return self._only_its_type(names)

    def _only_its_type(self, names: set[str]) -> bool:
        """Whether an object declared ``typed`` that no creation was traced to
        is surely not also of an accessor's type: ``names`` (as spelled and
        as resolved) name a type of the checkout (no package type can implement it), no type of the checkout
        may be both (:meth:`_both_types`), and no double is made of several
        types one of which may derive from an accessor's (:meth:`_several_types`).
        Moq's ``As``, FakeItEasy's ``Implements`` and an untyped
        ``Substitute.For`` already leave every count counted."""
        ours = sorted(t for t in names if t in self._decls)
        if not ours:
            return False
        return not self._several_types() and not any(self._both_types(t) for t in ours)

    def _both_types(self, typed: str) -> bool:
        """Whether a type of the checkout may be ``typed`` and an accessor's
        type at once: it reaches ``typed`` through its bases or their type
        arguments (every part of a partial type, aliases read through), or
        has a base an alias hides, and it may derive from an accessor's type."""
        if typed not in self._both:
            derived: dict[str, set[str]] = {}
            unresolved: set[str] = set()
            for name, parts in self._decls.items():
                for bases, path in parts:
                    for spelled in bases:
                        target = self._dealias(spelled, path)
                        if target is None:
                            unresolved.add(name)
                            continue
                        for base in {spelled.rsplit(".", 1)[-1], target.rsplit(".", 1)[-1]}:
                            derived.setdefault(base, set()).add(name)
                for argument in self._arguments.get(name, ()):
                    derived.setdefault(argument, set()).add(name)
            reaching, queue = set(unresolved), [typed]
            while queue:
                for name in derived.get(queue.pop(), ()):
                    if name not in reaching:
                        reaching.add(name)
                        queue.append(name)
            self._both[typed] = any(
                self._may_derive(name, path) for name in sorted(reaching) for _bases, path in self._decls[name][:1]
            )
        return self._both[typed]

    def _several_types(self) -> bool:
        """Whether some double of the checkout is made of several types
        (``Substitute.For<X, Y>``, ``ForPartsOf<X, Y>``), one of which may
        derive from an accessor's type."""
        if self._several is None:
            self._several = False
            creation = re.compile(r"\b(?:For|ForPartsOf)\s*<")
            for path, text in self._texts.items():
                for found in creation.finditer(text):
                    depth, part, parts = 1, "", []
                    for ch in text[found.end(): found.end() + 600]:
                        depth += (ch == "<") - (ch == ">")
                        if depth == 0:
                            break
                        if ch == "," and depth == 1:
                            parts.append(part)
                            part = ""
                        else:
                            part += ch
                    else:
                        self._several = True  # cannot be read: may be several
                        return True
                    parts.append(part)
                    spelled = [re.sub(r"\s+|<.*", "", p, flags=re.S).replace("global::", "") for p in parts]
                    if len(spelled) > 1 and any(t and self._may_derive(t, path) for t in spelled):
                        self._several = True
                        return True
        return self._several

    def _written_aside(self, name: str, hidden: bool) -> bool:
        """Whether code may write the field ``name`` by a way no assignment
        spells (:func:`_writes_field` cannot see it): in a file that may call
        ``System.Runtime.CompilerServices.Unsafe`` (it names ``Unsafe``, or a
        global ``using`` brings it to every file) or declares an
        ``[UnsafeAccessor]``, and also names ``name``; or through a reflection
        lookup of fields (:data:`_REFLECTED`) whose name is ``name`` as a
        literal or a ``nameof``, computed, or absent, and which may return a
        non-public one when the field is ``hidden`` (not ``public``): its binding
        flags spell ``NonPublic`` or are not all spelled, or the lookup always
        includes them (:data:`_ALWAYS_NON_PUBLIC`). A lookup of properties
        only never returns a field, and an expression tree's field access
        writes nothing unless some file builds an assignment or a binding."""
        key = (name, hidden)
        if key not in self._aside:
            word = re.compile(rf"(?<![\w@])@?{re.escape(name)}(?!\w)")
            texts = [t for p, t in self._all_texts.items() if p.endswith((".cs", ".razor", ".cshtml"))]
            every = any(_GLOBAL_UNSAFE.search(t) for t in texts)
            trees = any("Expression" in t and _TREE_WRITES.search(t) for t in texts)
            written = False
            for text in texts:
                if (every or re.search(r"(?<![\w@])Unsafe(?:Accessor)?(?!\w)", text)) and word.search(text):
                    written = True
                    break
                for found in _REFLECTED.finditer(text):
                    argument = _reflected_name(text, found.end())
                    if argument is not None and argument != name:
                        continue
                    lookup = found.group()
                    if lookup in _TREE_ACCESSORS and not trees:
                        continue
                    if not hidden or lookup in _ALWAYS_NON_PUBLIC or _may_be_non_public(
                        text, found.end(), lookup in _SINGULAR
                    ):
                        written = True
                        break
                if written:
                    break
            self._aside[key] = written
        return self._aside[key]

    def _only_initialized(self, name: str, declarator: Node, data: bytes, path: str) -> bool:
        """Whether the field ``name`` declared at ``declarator`` in ``path``
        is written nowhere in the checkout but by that declaration's
        initializer (:func:`_writes_field`, in every C# file; a Razor file
        naming it next to ``=``, ``++``/``--``, ``ref``/``out`` or a
        deconstruction may)."""
        if not any(c.type != "identifier" for c in declarator.named_children):
            return False
        ours = _enclosing_type(declarator)
        if ours is None:
            return False
        modifiers = {c.text.decode() for c in (declarator.parent.parent.children if declarator.parent and declarator.parent.parent else ())
                     if c.type == "modifier"}
        if self._written_aside(name, "public" not in modifiers):
            return False
        word = re.escape(name)
        maybe = re.compile(
            rf"(?<![\w@])@?{word}\s*(?:\?\?|<<|>>>?|[-+*/%&|^])?=(?![=>])"
            rf"|(?:\+\+|--)\s*(?:[\w.]+\.)?@?{word}\b|(?<![\w@])@?{word}\s*(?:\+\+|--)"
            rf"|\b(?:ref|out)\s+(?:[\w.]+\.)?@?{word}\b"
        )
        inside = re.compile(rf"(?<![\w@])@?{word}(?!\w)")
        for other, text in self._all_texts.items():
            if not other.endswith((".cs", ".razor", ".cshtml")) or name not in text:
                continue
            hit = maybe.search(text) is not None or any(
                (opened := _opening(text, closing.start())) is not None and inside.search(text, opened, closing.start())
                for closing in re.finditer(r"\)\s*=(?![=>])", text)
            )
            if not hit:
                continue
            if not other.endswith(".cs"):
                return False
            root = mock_stubs._PROFILES["csharp"].parse(text, "csharp")
            if _writes_field(root, text.encode(), name, ours.start_byte if other == path else None):
                return False
        return True


_CREATING = frozenset({"For", "ForPartsOf", "Fake", "GetDependency", "Of"})
#: LINQ calls whose answer depends only on the elements their predicate
#: accepts (``All`` is not one: a call the predicate rejects decides it).
_FILTERING = frozenset({
    "Any", "Count", "LongCount", "Where", "Single", "SingleOrDefault", "First", "FirstOrDefault", "Last",
    "LastOrDefault",
})


def _name_filter(sequence: Node, data: bytes) -> set[str] | None:
    """The method names a count's calls are filtered to, or ``None``.

    ``sequence`` (``x.ReceivedCalls()``, ``m.Invocations``,
    ``Fake.GetCalls(x)``) must be consumed directly by one of
    :data:`_FILTERING` whose only argument is a lambda ``c => <names>``:
    ``c.GetMethodInfo().Name`` or ``c.Method.Name`` compared by ``is A or
    B…`` or ``== A || == B…``, each name a plain string literal or a
    ``nameof``. Whatever follows a ``Where`` sees only those calls."""
    access = sequence.parent
    if access is None or access.type != "member_access_expression" or access.child_by_field_name("expression") != sequence:
        return None
    if _tx(access.child_by_field_name("name"), data) not in _FILTERING:
        return None
    call = access.parent
    if call is None or call.type != "invocation_expression" or call.child_by_field_name("function") != access:
        return None
    given = [a for a in call.child_by_field_name("arguments").named_children if a.type == "argument"]
    if len(given) != 1 or len(given[0].named_children) != 1 or given[0].named_children[0].type != "lambda_expression":
        return None
    lambda_ = given[0].named_children[0]
    parameters = lambda_.child_by_field_name("parameters")
    if parameters is None:
        parameters = next((c for c in lambda_.named_children if c.type in ("implicit_parameter", "parameter_list")), None)
    if parameters is None:
        return None
    if parameters.type == "implicit_parameter":
        parameter = _tx(parameters, data)
    else:
        listed = [p for p in parameters.named_children if p.type == "parameter"]
        if len(listed) != 1:
            return None
        parameter = _tx(listed[0].child_by_field_name("name"), data)
    body = lambda_.child_by_field_name("body") or lambda_.named_children[-1]
    return _filtered_names(body, parameter, data)


def _is_call_name(node: Node | None, parameter: str, data: bytes) -> bool:
    """``c.GetMethodInfo().Name`` or ``c.Method.Name`` of the parameter ``c``."""
    while node is not None and node.type == "parenthesized_expression" and node.named_children:
        node = node.named_children[0]
    if node is None or node.type != "member_access_expression" or _tx(node.child_by_field_name("name"), data) != "Name":
        return False
    inner = node.child_by_field_name("expression")
    if inner is not None and inner.type == "invocation_expression":
        arguments = inner.child_by_field_name("arguments")
        if arguments is not None and arguments.named_children:
            return False
        inner = inner.child_by_field_name("function")
        member = "GetMethodInfo"
    else:
        member = "Method"
    return (
        inner is not None and inner.type == "member_access_expression"
        and _tx(inner.child_by_field_name("name"), data) == member
        and _tx(inner.child_by_field_name("expression"), data) == parameter
        and inner.child_by_field_name("expression").type == "identifier"
    )


def _constant_name(node: Node | None, data: bytes) -> str | None:
    while node is not None and node.type in ("parenthesized_expression", "constant_pattern", "parenthesized_pattern") \
            and node.named_children:
        node = node.named_children[0]
    if node is None:
        return None
    if node.type == "string_literal":
        parts = node.named_children
        if len(parts) == 1 and parts[0].type == "string_literal_content":
            return _tx(parts[0], data)
        return None
    if node.type == "invocation_expression" and _tx(node.child_by_field_name("function"), data) == "nameof":
        given = [a for a in node.child_by_field_name("arguments").named_children if a.type == "argument"]
        if len(given) == 1 and re.fullmatch(r"[\w.]+", _tx(given[0], data)):
            return _tx(given[0], data).rsplit(".", 1)[-1].lstrip("@")
    return None


def _filtered_names(node: Node | None, parameter: str, data: bytes) -> set[str] | None:
    while node is not None and node.type == "parenthesized_expression" and node.named_children:
        node = node.named_children[0]
    if node is None:
        return None
    if node.type == "is_pattern_expression":
        if not _is_call_name(node.child_by_field_name("expression") or node.named_children[0], parameter, data):
            return None
        return _pattern_names(node.child_by_field_name("pattern") or node.named_children[-1], data)
    if node.type == "binary_expression":
        operator = _tx(node.child_by_field_name("operator"), data)
        left, right = node.child_by_field_name("left"), node.child_by_field_name("right")
        if operator == "||":
            first, second = _filtered_names(left, parameter, data), _filtered_names(right, parameter, data)
            return None if first is None or second is None else first | second
        if operator == "==":
            for named, constant in ((left, right), (right, left)):
                if _is_call_name(named, parameter, data):
                    value = _constant_name(constant, data)
                    return {value} if value is not None else None
    return None


def _pattern_names(node: Node | None, data: bytes) -> set[str] | None:
    while node is not None and node.type == "parenthesized_pattern" and node.named_children:
        node = node.named_children[0]
    if node is None:
        return None
    if node.type == "or_pattern":
        found: set[str] = set()
        for part in node.named_children:
            names = _pattern_names(part, data)
            if names is None:
                return None
            found |= names
        return found
    if node.type == "constant_pattern":
        value = _constant_name(node, data)
        return {value} if value is not None else None
    return None


def _type_names(arguments: Node | None, data: bytes) -> list[str] | None:
    if arguments is None or not arguments.named_children:
        return None
    names = []
    for argument in arguments.named_children:
        if _written(argument, data, False) is None:
            return None
        names.append(re.sub(r"\s+", "", _tx(argument, data)).split("<", 1)[0].rstrip("?").replace("global::", ""))
    return names


def _creations(node: Node | None, data: bytes, moq: bool, path: tuple) -> list[list[str]] | None:
    """The type lists of every double creation ``node`` may evaluate to, in
    its file, or ``None`` when one of its values cannot be traced."""
    if node is None or len(path) > 8:
        return None
    kind = node.type
    if kind in ("parenthesized_expression", "cast_expression") and node.named_children:
        inner = node.child_by_field_name("value") if kind == "cast_expression" else node.named_children[0]
        return _creations(inner, data, moq, path)
    if kind == "postfix_unary_expression" and _tx(node, data).endswith("!") and node.named_children:
        return _creations(node.named_children[0], data, moq, path)
    if kind == "conditional_expression":
        found = [_creations(node.child_by_field_name(f), data, moq, path) for f in ("consequence", "alternative")]
        return None if None in found else found[0] + found[1]
    if kind == "switch_expression":
        arms = [a for a in node.named_children if a.type == "switch_expression_arm"]
        result: list[list[str]] = []
        for arm in arms:
            value = arm.named_children[-1] if arm.named_children else None
            if value is not None and value.type == "throw_expression":
                continue
            found = _creations(value, data, moq, path)
            if found is None:
                return None
            result += found
        return result if arms else None
    if kind == "object_creation_expression":
        typed = node.child_by_field_name("type")
        if moq and typed is not None:
            name = typed.child_by_field_name("name") if typed.type == "qualified_name" else typed
            if name is not None and name.type == "generic_name" and _tx(
                name.child_by_field_name("name") or name.named_children[0], data
            ) == "Mock":
                found = _type_names(next((c for c in name.named_children if c.type == "type_argument_list"), None), data)
                return [found] if found is not None else None
        return None
    if kind == "invocation_expression":
        function = node.child_by_field_name("function")
        name = function.child_by_field_name("name") if function is not None and function.type == "member_access_expression" else function
        if not moq and name is not None and name.type == "generic_name" and _tx(
            name.child_by_field_name("name") or name.named_children[0], data
        ) in _CREATING:
            found = _type_names(next((c for c in name.named_children if c.type == "type_argument_list"), None), data)
            return [found] if found is not None else None
        if function is not None and function.type == "identifier":
            return _returned_creations(node, _tx(function, data), data, moq, path, None)
        return None
    if kind == "member_access_expression" and _tx(node.child_by_field_name("expression"), data) == "this":
        node = node.child_by_field_name("name")
    if node is None or node.type != "identifier":
        return None
    return _bound_creations(node, _tx(node, data), data, moq, path)


def _returned_creations(call: Node, name: str, data: bytes, moq: bool, path: tuple,
                        element: int | None) -> list[list[str]] | None:
    """Creations every return of the class's one method ``name`` makes (its
    ``element``th tuple element)."""
    owner = _enclosing_type(call)
    body = owner.child_by_field_name("body") if owner is not None else None
    found = [m for m in (body.named_children if body is not None else ())
             if m.type == "method_declaration" and _tx(m.child_by_field_name("name"), data) == name]
    if len(found) != 1 or (found[0].start_byte, element) in path:
        return None
    method = found[0]
    path = path + ((method.start_byte, element),)
    arrow = next((c for c in method.named_children if c.type == "arrow_expression_clause"), None)
    values = arrow.named_children[-1:] if arrow is not None else [
        r.named_children[-1] for r in _descendants(method) if r.type == "return_statement" and r.named_children
    ]
    if not values or any(n.type in ("yield_statement", "local_function_statement", "lambda_expression")
                         for n in _descendants(method) if n.type == "yield_statement"):
        return None
    result: list[list[str]] = []
    for value in values:
        if element is not None:
            if value.type != "tuple_expression":
                return None
            items = [a for a in value.named_children if a.type == "argument"]
            if len(items) <= element:
                return None
            value = items[element].named_children[-1] if items[element].named_children else None
        made = _creations(value, data, moq, path)
        if made is None:
            return None
        result += made
    return result


def _bound_creations(at: Node, name: str, data: bytes, moq: bool, path: tuple) -> list[list[str]] | None:
    """Creations of every value the name ``name`` is given: its initializer
    and every assignment in its scope (a local's member, a field's class)."""
    scope = at.parent
    while scope is not None:
        if scope.type in ("method_declaration", "constructor_declaration", "local_function_statement",
                          "lambda_expression", "accessor_declaration", "anonymous_method_expression"):
            bindings = [n for n in _descendants(scope) if _binds(n, name, data)]
            if bindings:
                return _values(scope, bindings, name, data, moq, path)
        if scope.type in ("class_declaration", "record_declaration", "struct_declaration"):
            if "partial" in {_tx(c, data) for c in scope.children if c.type == "modifier"}:
                return None
            body = scope.child_by_field_name("body")
            fields = [d for m in (body.named_children if body is not None else ()) if m.type == "field_declaration"
                      for c in m.named_children if c.type == "variable_declaration"
                      for d in c.named_children if d.type == "variable_declarator"
                      and _tx(d.child_by_field_name("name"), data) == name]
            oracle = _ONLY_INITIALIZED.get()
            if len(fields) != 1 or oracle is None or not oracle(name, fields[0], data):
                return None
            return _values(scope, fields, name, data, moq, path)
        scope = scope.parent
    return None


def _argument_creations(parameter: Node, data: bytes, moq: bool, path: tuple) -> list[list[str]] | None:
    """Creations of every argument a private method of a type that is not
    partial is called with at ``parameter``: every mention of its name in the
    type is a positional call of it."""
    parameters = parameter.parent
    method = parameters.parent if parameters is not None else None
    if method is None or method.type != "method_declaration":
        return None
    modifiers = {_tx(c, data) for c in method.children if c.type == "modifier"}
    if modifiers & {"public", "protected", "internal", "virtual", "override", "abstract", "extern", "partial"}:
        return None
    if re.match(r"(?:this|params|ref|out)\b", _tx(parameter, data)) or "=" in _tx(parameter, data):
        return None
    listed = [p for p in parameters.named_children if p.type == "parameter"]
    index = listed.index(parameter)
    owner = _enclosing_type(method)
    if owner is None or "partial" in {_tx(c, data) for c in owner.children if c.type == "modifier"}:
        return None
    name = _tx(method.child_by_field_name("name"), data)
    key = (method.start_byte, "argument", index)
    if key in path:
        return None
    path = path + (key,)
    result: list[list[str]] = []
    for node in _descendants(owner):
        if node.type != "identifier" or _tx(node, data) != name or node == method.child_by_field_name("name"):
            continue
        target = node
        if node.parent is not None and node.parent.type == "member_access_expression" \
                and node.parent.child_by_field_name("name") == node \
                and _tx(node.parent.child_by_field_name("expression"), data) == "this":
            target = node.parent
        call = target.parent
        if call is None or call.type != "invocation_expression" or call.child_by_field_name("function") != target:
            return None
        arguments = [a for a in call.child_by_field_name("arguments").named_children if a.type == "argument"]
        if len(arguments) != len(listed) or any(a.child_by_field_name("name") is not None for a in arguments):
            return None
        argument = arguments[index]
        if re.match(r"(?:ref|out|in)\b", _tx(argument, data)):
            return None
        made = _creations(argument.named_children[-1] if argument.named_children else None, data, moq, path)
        if made is None:
            return None
        result += made
    return result


def _binds(node: Node, name: str, data: bytes) -> bool:
    if node.type in ("variable_declarator", "parameter") and _tx(node.child_by_field_name("name"), data) == name:
        return True
    if node.type == "identifier" and node.parent is not None and node.parent.type == "tuple_pattern" \
            and _tx(node, data) == name:
        return True
    if node.type == "foreach_statement" and _tx(node.child_by_field_name("left"), data) == name:
        return True
    return node.type in ("single_variable_designation", "implicit_parameter") and _tx(node, data) == name


def _values(scope: Node, bindings: list[Node], name: str, data: bytes, moq: bool,
            path: tuple) -> list[list[str]] | None:
    if len(bindings) != 1:
        return None
    if re.search(rf"\b(?:ref|out)\s+@?{re.escape(name)}\b", _tx(scope, data)):
        return None
    binding = bindings[0]
    result: list[list[str]] = []
    if binding.type == "variable_declarator":
        values = [c for c in binding.named_children if c != binding.child_by_field_name("name")]
        if values:
            made = _creations(values[-1], data, moq, path)
            if made is None:
                return None
            result += made
    elif binding.type == "identifier":
        # `var (a, b) = M();` (a tuple pattern): the element of each tuple M returns.
        group = binding.parent
        element = [c for c in group.named_children].index(binding)
        declarator = group.parent
        right = declarator.named_children[-1] if declarator is not None and declarator.type == "variable_declarator" else None
        function = right.child_by_field_name("function") if right is not None and right.type == "invocation_expression" else None
        if function is None or function.type != "identifier":
            return None
        made = _returned_creations(right, _tx(function, data), data, moq, path, element)
        if made is None:
            return None
        result += made
    elif binding.type == "parameter":
        made = _argument_creations(binding, data, moq, path)
        if made is None:
            return None
        result += made
    elif binding.type == "single_variable_designation":
        # `var (a, b) = M();`: the element of each tuple M returns.
        group = binding.parent
        if group is None or group.type != "parenthesized_variable_designation":
            return None
        element = [c for c in group.named_children].index(binding)
        declaration = group.parent
        if declaration is None or declaration.type != "declaration_expression":
            return None
        assignment = declaration.parent
        right = assignment.child_by_field_name("right") if assignment is not None and assignment.type == "assignment_expression" else None
        function = right.child_by_field_name("function") if right is not None and right.type == "invocation_expression" else None
        if function is None or function.type != "identifier":
            return None
        made = _returned_creations(right, _tx(function, data), data, moq, path, element)
        if made is None:
            return None
        result += made
    else:
        return None
    for node in _descendants(scope):
        if node.type == "assignment_expression":
            left = node.child_by_field_name("left")
            target = left.child_by_field_name("name") if left is not None and left.type == "member_access_expression" \
                and _tx(left.child_by_field_name("expression"), data) == "this" else left
            if target is not None and target.type == "identifier" and _tx(target, data) == name:
                made = _creations(node.child_by_field_name("right"), data, moq, path)
                if made is None:
                    return None
                result += made
        elif node.type == "argument" and re.match(rf"(?:ref|out)\s+{re.escape(name)}\b", _tx(node, data)):
            return None
    return result


def _static_type(node: Node | None, data: bytes, moq: bool = False) -> str | None:
    """The simple name of ``node``'s declared type (for ``moq``, the ``T`` of
    its ``Mock<T>``), or ``None``: a double's creation, ``Mock.Get(x)``, a name
    declared in scope, or a call of a method its class declares once."""
    if node is None:
        return None
    if node.type in ("parenthesized_expression",) and node.named_children:
        return _static_type(node.named_children[0], data, moq)
    if node.type == "invocation_expression":
        function = node.child_by_field_name("function")
        given = [a for a in node.child_by_field_name("arguments").named_children if a.type == "argument"]
        if moq and function is not None and re.fullmatch(r"(?:Moq\.)?Mock\.Get", re.sub(r"\s+", "", _tx(function, data))):
            return _static_type(given[0].named_children[-1], data) if len(given) == 1 else None
        name = function.child_by_field_name("name") if function is not None and function.type == "member_access_expression" else function
        if name is not None and name.type == "generic_name":
            if moq or _tx(name.child_by_field_name("name") or name.named_children[0], data) not in (
                _CREATES | {"GetRequiredService", "GetService"}
            ):
                return None
            return _single(next((c for c in name.named_children if c.type == "type_argument_list"), None), data)
        if function is not None and function.type == "identifier":
            return _returned(node, _tx(function, data), data, moq)
        return None
    if node.type == "object_creation_expression":
        return _written(node.child_by_field_name("type"), data, moq) if moq else None
    if node.type == "member_access_expression" and _tx(node.child_by_field_name("expression"), data) == "this":
        node = node.child_by_field_name("name")
    if node is None or node.type != "identifier":
        return None
    return _declared_type(node, _tx(node, data), data, moq)


def _single(arguments: Node | None, data: bytes) -> str | None:
    if arguments is None or len(arguments.named_children) != 1:
        return None
    return _written(arguments.named_children[0], data, False)


def _written(typed: Node | None, data: bytes, moq: bool) -> str | None:
    if typed is not None and typed.type == "nullable_type" and typed.named_children:
        typed = typed.named_children[0]
    if typed is not None and typed.type == "qualified_name":
        typed = typed.child_by_field_name("name")
    if typed is None:
        return None
    if moq:
        if typed.type != "generic_name" or _tx(typed.child_by_field_name("name") or typed.named_children[0], data) != "Mock":
            return None
        return _single(next((c for c in typed.named_children if c.type == "type_argument_list"), None), data)
    if typed.type == "generic_name":
        return _tx(typed.child_by_field_name("name") or typed.named_children[0], data)
    if typed.type in ("identifier", "predefined_type"):
        return _tx(typed, data)
    return None


def _enclosing_type(node: Node) -> Node | None:
    while node is not None and node.type not in ("class_declaration", "record_declaration", "struct_declaration",
                                                 "interface_declaration"):
        node = node.parent
    return node


def _returned(call: Node, name: str, data: bytes, moq: bool) -> str | None:
    owner = _enclosing_type(call)
    body = owner.child_by_field_name("body") if owner is not None else None
    found = [m for m in (body.named_children if body is not None else ())
             if m.type == "method_declaration" and _tx(m.child_by_field_name("name"), data) == name]
    if len(found) != 1 or "partial" in {_tx(c, data) for c in owner.children if c.type == "modifier"}:
        return None
    return _written(found[0].child_by_field_name("returns") or found[0].child_by_field_name("type"), data, moq)


def _declared_type(at: Node, name: str, data: bytes, moq: bool) -> str | None:
    """The written type of the nearest declaration of ``name`` in scope: a
    local or parameter of an enclosing member, else a field or property of
    the enclosing type (one part of it)."""
    scope = at.parent
    found: list[Node] = []
    while scope is not None:
        if scope.type in ("method_declaration", "constructor_declaration", "local_function_statement",
                          "lambda_expression", "accessor_declaration", "anonymous_method_expression"):
            for node in _descendants(scope):
                if node.type in ("variable_declarator", "parameter") and _tx(node.child_by_field_name("name"), data) == name:
                    found.append(node)
                elif node.type == "foreach_statement" and _tx(node.child_by_field_name("left"), data) == name:
                    found.append(node)
                elif node.type in ("single_variable_designation", "implicit_parameter") and _tx(node, data) == name:
                    found.append(node)
            if found:
                break
        if scope.type in ("class_declaration", "record_declaration", "struct_declaration"):
            if "partial" in {_tx(c, data) for c in scope.children if c.type == "modifier"}:
                return None
            body = scope.child_by_field_name("body")
            for member in body.named_children if body is not None else ():
                if member.type == "property_declaration" and _tx(member.child_by_field_name("name"), data) == name:
                    found.append(member)
                elif member.type == "field_declaration":
                    found += [d for c in member.named_children if c.type == "variable_declaration"
                              for d in c.named_children if d.type == "variable_declarator"
                              and _tx(d.child_by_field_name("name"), data) == name]
            parameters = next((c for c in scope.named_children if c.type == "parameter_list"), None)
            found += [p for p in (parameters.named_children if parameters is not None else ())
                      if p.type == "parameter" and _tx(p.child_by_field_name("name"), data) == name]
            break
        scope = scope.parent
    if len(found) != 1:
        return None
    node = found[0]
    if node.type in ("parameter", "property_declaration"):
        return _written(node.child_by_field_name("type"), data, moq)
    if node.type != "variable_declarator":
        return None
    declaration = node.parent
    typed = declaration.child_by_field_name("type") if declaration is not None else None
    if typed is not None and typed.type != "implicit_type":
        return _written(typed, data, moq)
    values = [c for c in node.named_children if c != node.child_by_field_name("name")]
    return _static_type(values[-1], data, moq) if values else None


def _read_type(call: Node, data: bytes) -> str | None:
    """The declared type of a read's receiver, or the enclosing type for an
    unqualified or ``this.`` call."""
    function = call.child_by_field_name("function")
    if function is not None and function.type == "member_access_expression":
        receiver = function.child_by_field_name("expression")
        if receiver is not None and _tx(receiver, data) != "this":
            return _static_type(receiver, data)
    owner = _enclosing_type(call)
    return _tx(owner.child_by_field_name("name"), data) if owner is not None else None


def _descendants(node: Node):
    stack = [node]
    while stack:
        current = stack.pop()
        yield current
        stack.extend(current.children)


def _tx(node: Node | None, data: bytes) -> str:
    return _text(node, data) if node is not None else ""


class _Expectations:
    """Facts about the checkout a deletion depends on, read once per run."""

    def __init__(self, root: str) -> None:
        self._root = root
        self._texts: dict[str, str] | None = None
        self._projects: dict[str, bool] = {}
        self._mentions: dict[str, int] = {}

    def texts(self) -> dict[str, str]:
        if self._texts is None:
            self._texts = {}
            for file in source_index.files(self._root, (".cs", ".razor", ".cshtml"), with_ignored=True):
                try:
                    # Line endings as they are: the offsets of the trees must agree.
                    with open(file.path, encoding="utf-8", errors="replace", newline="") as handle:
                        self._texts[os.path.abspath(str(file.path))] = handle.read()
                except OSError:
                    self._texts[os.path.abspath(str(file.path))] = ""
        return self._texts

    def _project(self, path: str) -> str:
        """The directory of the nearest project file above ``path``, or the checkout."""
        folder = os.path.dirname(path)
        while True:
            if any(name.endswith(".csproj") for name in os.listdir(folder)) if os.path.isdir(folder) else False:
                return folder
            if os.path.abspath(folder) == os.path.abspath(self._root) or os.path.dirname(folder) == folder:
                return self._root
            folder = os.path.dirname(folder)

    def expects_failure(self, path: str) -> bool:
        """Whether any C# file of ``path``'s project names a way a test
        catches a failed verification: an exception a failed verification
        throws (or a ``using`` alias of one, the alias then counting too), or
        an API that expects code to throw."""
        project = self._project(path)
        if project not in self._projects:
            prefix = project.rstrip(os.sep) + os.sep
            texts = [t for p, t in self.texts().items() if p.endswith(".cs") and (p.startswith(prefix) or project == self._root)]
            names = set(_FAILED_VERIFICATIONS)
            alias = re.compile(r"\busing\s+(@?\w+)\s*=\s*([^;]+);")
            grown = True
            while grown:
                grown = False
                for text in texts:
                    for match in alias.finditer(text):
                        target = re.sub(r"\s+", "", match.group(2))
                        if target.rsplit(".", 1)[-1] in names and match.group(1).lstrip("@") not in names:
                            names.add(match.group(1).lstrip("@"))
                            grown = True
            pattern = re.compile(r"\b(?:" + "|".join(sorted(names)) + r")\b|" + _CATCHES)
            self._projects[project] = any(pattern.search(t) for t in texts)
        return self._projects[project]

    def mentions(self, name: str) -> int:
        """How often ``name`` is spelled as a word in the checkout's C# and
        Razor files: as an identifier, in ``nameof``, in a string, anywhere."""
        if name not in self._mentions:
            word = re.compile(rf"(?<![\w@]){re.escape(name)}(?!\w)")
            self._mentions[name] = sum(len(word.findall(t)) for t in self.texts().values())
        return self._mentions[name]

    def aliased(self, names: set[str]) -> bool:
        """Whether a ``using`` alias, or a type the checkout declares,
        is spelled like one of ``names`` (with or without ``Attribute``)."""
        spelled = "|".join(sorted({re.escape(n) for n in names} | {re.escape(n + "Attribute") for n in names}))
        alias = re.compile(rf"\busing\s+@?(?:{spelled})\s*=")
        declared = re.compile(rf"\b(?:class|record|struct|interface|delegate\s+\w+)\s+@?(?:{spelled})\b")
        return any(alias.search(t) or declared.search(t) for t in self.texts().values())

    def declares_class(self, name: str) -> bool:
        return any(
            re.search(rf"\b(?:class|record)\s+@?{re.escape(name)}\b", t) is not None for t in self.texts().values()
        )


def _whole_statement(holder: Node, data: bytes, expectations: _Expectations) -> Node | None:
    """The statement ``holder`` is the whole of, when deleting it is safe:
    alone on its lines, a direct child of the body block of a method that
    carries a test attribute and whose attributes name no exception. A
    verification anywhere else (nested in a ``try``, ``using``, ``if``, loop,
    lambda, local function or preprocessor region, or in a helper method) may
    be one the test expects to fail, and is never deleted."""
    node = holder
    parent = node.parent
    if parent is not None and parent.type == "await_expression":
        node, parent = parent, parent.parent
    if parent is not None and parent.type == "assignment_expression":
        left = parent.child_by_field_name("left")
        if left is None or _text(left, data).strip() != "_":
            return None
        node, parent = parent, parent.parent
    if parent is None or parent.type != "expression_statement":
        return None
    block = parent.parent
    method = block.parent if block is not None and block.type == "block" else None
    if method is None or method.type != "method_declaration" or method.child_by_field_name("body") != block:
        return None
    attributes = [c for c in method.children if c.type == "attribute_list"]
    names = {
        _text(a.child_by_field_name("name"), data).rsplit(".", 1)[-1].removesuffix("Attribute")
        for lst in attributes for a in lst.named_children if a.type == "attribute" and a.child_by_field_name("name")
    }
    if not names & _TEST_ATTRIBUTES or not names <= _ALLOWED_ATTRIBUTES or expectations.aliased(names):
        return None
    modifiers = {_text(c, data) for c in method.children if c.type == "modifier"}
    if modifiers & {"override", "virtual", "abstract", "new", "partial", "extern"}:
        return None
    owner = method.parent.parent if method.parent is not None else None
    if owner is None or owner.type not in ("class_declaration", "record_declaration", "struct_declaration"):
        return None
    if "partial" in {_text(c, data) for c in owner.children if c.type == "modifier"}:
        return None
    base_list = next((c for c in owner.named_children if c.type == "base_list"), None)
    if base_list is not None and any(
        expectations.declares_class(b) for b in _base_names(_text(base_list, data).lstrip(":"))
    ):
        return None
    # Named anywhere else (another test calling it, `nameof`, a string), the
    # test may be run in a way its own attributes do not show.
    if expectations.mentions(_text(method.child_by_field_name("name"), data)) != 1:
        return None
    start = data.rfind(b"\n", 0, parent.start_byte) + 1
    end = data.find(b"\n", parent.end_byte)
    end = len(data) if end < 0 else end
    if data[start : parent.start_byte].strip() or data[parent.end_byte : end].strip():
        return None
    return parent


#: The calls a deletable verification is built of, besides the accessor.
_VERIFY_CHAIN = _NSUB_RECEIVED | {"Verify", "VerifyGet", "CallTo", "WithAnyArguments"}
_DECLARED_CONST = re.compile(r"\bconst\s+[\w.<>?\[\],\s]+?\s+@?([A-Za-z_]\w*)\s*=")
_STRING_TESTS = frozenset({"StartsWith", "EndsWith", "Contains", "Equals"})


def _declared_consts(root: str) -> frozenset[str]:
    """Every name the checkout's C# declares ``const``: reading one runs no code."""
    names: set[str] = set()
    for file in source_index.files(root, (".cs",), with_ignored=True):
        try:
            names.update(_DECLARED_CONST.findall(Path(file.path).read_text(encoding="utf-8", errors="replace")))
        except OSError:
            continue
    return frozenset(names)


def _side_effect_free(holder: Node, data: bytes, accessors: set[str], consts: frozenset[str]) -> bool:
    """Whether evaluating the verification ``holder`` runs no code the test
    may read afterwards (a matcher that records the keys it saw, a count
    computed by a call). Closed: every call in it is the accessor or a link
    of the verification (``Received…``/``DidNotReceive…``, ``Verify``,
    ``A.CallTo``, ``MustHaveHappened…``, ``WithAnyArguments``) on a plain
    receiver, and every argument is :func:`_free_value`, a Moq or FakeItEasy
    lambda describing the call aside."""
    return _free_call(holder, data, accessors, consts)


def _free_call(call: Node, data: bytes, accessors: set[str], consts: frozenset[str], receiver_params=frozenset()) -> bool:
    if call.type != "invocation_expression":
        return False
    name = _callee(call, data) or ""
    if name not in accessors and name not in _VERIFY_CHAIN and not re.fullmatch(r"Must(?:Not)?HaveHappened\w*", name):
        return False
    function = call.child_by_field_name("function")
    receiver = function.child_by_field_name("expression") if function.type == "member_access_expression" else None
    if receiver is not None:
        if receiver.type == "invocation_expression":
            if not _free_call(receiver, data, accessors, consts):
                return False
        elif not (_text(receiver, data).strip() in receiver_params or _plain_receiver(receiver, data)):
            return False
    elif name not in accessors:
        return False
    arguments = call.child_by_field_name("arguments")
    for argument in arguments.named_children if arguments is not None else ():
        if argument.type != "argument" or not argument.named_children:
            return False
        if {_text(c, data) for c in argument.children if not c.is_named} & {"ref", "out", "in"}:
            return False
        value = argument.named_children[-1]
        if name in ("Verify", "VerifyGet", "CallTo") and value.type == "lambda_expression":
            params = _lambda_params(value, data)
            body = value.child_by_field_name("body")
            if params is None or body is None or body.type != "invocation_expression":
                return False
            if (_callee(body, data) or "") not in accessors or not _free_call(body, data, accessors, consts, params):
                return False
            continue
        if not _free_value(value, data, consts):
            return False
    return True


def _plain_receiver(node: Node, data: bytes) -> bool:
    """A double named by a local, a parameter, a field (``_features``,
    ``this.features``) or the static ``A``: reading it runs no code."""
    return re.fullmatch(r"(?:this\s*\.\s*)?@?[A-Za-z_]\w*", _text(node, data).strip()) is not None


def _lambda_params(node: Node, data: bytes) -> frozenset[str] | None:
    names = []
    for child in node.named_children:
        if child.type == "implicit_parameter" or child.type == "identifier" and child != node.child_by_field_name("body"):
            names.append(_text(child, data))
        elif child.type == "parameter_list":
            for parameter in child.named_children:
                if parameter.type != "parameter":
                    return None
                named = parameter.child_by_field_name("name")
                if named is None:
                    return None
                names.append(_text(named, data))
    return frozenset(n.lstrip("@") for n in names)


def _free_value(node: Node, data: bytes, consts: frozenset[str]) -> bool:
    """A count, a matcher or a ``Times`` that runs no code of the test's:
    a literal, ``default``, a constant; ``Arg.Any<T>()``, ``It.IsAny<T>()``,
    ``A<T>._``/``.Ignored``; ``Times.X`` or ``Times.X(literal or constant)``;
    ``Arg.Is<T>(literal or constant)``; an ``Arg.Is``/``It.Is``/``That.Matches``
    lambda whose body :func:`_free_predicate` accepts."""
    flat = re.sub(r"\s+", "", _text(node, data))
    if node.type == "parenthesized_expression" and node.named_children:
        return _free_value(node.named_children[0], data, consts)
    if node.type == "postfix_unary_expression" and flat.endswith("!") and not flat.endswith("!!"):
        # `default!`: the null-forgiving operator only quiets the compiler.
        return len(node.named_children) == 1 and _free_value(node.named_children[0], data, consts)
    if node.type in _LITERALS or node.type == "default_expression":
        return True
    if node.type in ("identifier", "member_access_expression"):
        if re.fullmatch(r"A<[\w.<>?,\[\]]+>\.(?:_|Ignored)", flat) or re.fullmatch(r"Times\.\w+", flat):
            return True
        return _constant(flat, consts)
    if node.type != "invocation_expression":
        return False
    arguments = node.child_by_field_name("arguments")
    given = [a for a in (arguments.named_children if arguments is not None else ()) if a.type == "argument"]
    values = [a.named_children[-1] for a in given if a.named_children]
    if len(values) != len(given) or any(
        {_text(c, data) for c in a.children if not c.is_named} & {"ref", "out", "in"} for a in given
    ):
        return False
    function = re.sub(r"\s+", "", _text(node.child_by_field_name("function"), data))
    if re.fullmatch(r"(?:Arg\.Any|It\.IsAny)<[\w.<>?,\[\]]+>", function):
        return not values
    if re.fullmatch(r"Times\.\w+", function):
        return all(v.type in _LITERALS or _constant(_text(v, data).strip(), consts) for v in values)
    matcher = re.fullmatch(r"(?:(Arg\.Is|It\.Is)<([\w.<>?,\[\]]+)>|A<([\w.<>?,\[\]]+)>\.That\.Matches)", function)
    if matcher is None or len(values) != 1:
        return False
    value = values[0]
    if value.type == "lambda_expression":
        params = _lambda_params(value, data)
        body = value.child_by_field_name("body")
        typed = matcher.group(2) or matcher.group(3)
        strings = params if typed in ("string", "String", "System.String") else frozenset()
        return (
            params is not None and len(params) == 1 and body is not None
            and _free_predicate(body, data, params, consts, strings)
        )
    return matcher.group(1) == "Arg.Is" and (value.type in _LITERALS or _constant(_text(value, data).strip(), consts))


def _free_predicate(
    node: Node, data: bytes, params: frozenset[str], consts: frozenset[str], strings: frozenset[str] = frozenset()
) -> bool:
    """A matcher's body that runs no code: ``==``/``!=``/``&&``/``||``/``!``
    over its parameter, literals and constants, or ``string.Equals``/
    ``.StartsWith``/``.EndsWith``/``.Contains``/``.Equals`` of its parameter
    with literal or constant arguments (and a ``StringComparison``). A
    parameter typed ``string`` (``strings``) may also be compared by its
    ``Length`` (``<``, ``<=``, ``>``, ``>=`` too): a string's length runs no
    code of the test's."""
    if node.type == "parenthesized_expression" and node.named_children:
        return _free_predicate(node.named_children[0], data, params, consts, strings)
    if node.type == "boolean_literal":
        return True
    if node.type == "prefix_unary_expression":
        operator = next((c for c in node.children if not c.is_named), None)
        return (
            operator is not None and _text(operator, data) == "!" and len(node.named_children) == 1
            and _free_predicate(node.named_children[0], data, params, consts, strings)
        )
    if node.type == "binary_expression":
        operator = node.child_by_field_name("operator")
        left, right = node.child_by_field_name("left"), node.child_by_field_name("right")
        spelled = _text(operator, data) if operator is not None else ""
        if left is None or right is None:
            return False
        if spelled in ("&&", "||"):
            return (
                _free_predicate(left, data, params, consts, strings)
                and _free_predicate(right, data, params, consts, strings)
            )
        lengths = frozenset(f"{p}.Length" for p in strings)
        if spelled in ("==", "!="):
            return _operand(left, data, params | lengths, consts) and _operand(right, data, params | lengths, consts)
        if spelled in ("<", "<=", ">", ">=") and lengths:
            return _operand(left, data, lengths, consts) and _operand(right, data, lengths, consts)
        return False
    if node.type != "invocation_expression":
        return False
    function = node.child_by_field_name("function")
    arguments = node.child_by_field_name("arguments")
    given = [a for a in (arguments.named_children if arguments is not None else ()) if a.type == "argument"]
    values = [a.named_children[-1] for a in given if a.named_children]
    if function is None or function.type != "member_access_expression" or len(values) != len(given):
        return False
    receiver = re.sub(r"\s+", "", _text(function.child_by_field_name("expression"), data))
    member = _text(function.child_by_field_name("name"), data)
    if receiver in ("string", "String", "System.String") and member == "Equals":
        return 2 <= len(values) <= 3 and all(_operand(v, data, params, consts, comparison=True) for v in values)
    if receiver in params and member in _STRING_TESTS:
        return 1 <= len(values) <= 2 and all(_operand(v, data, frozenset(), consts, comparison=True) for v in values)
    return False


def _operand(node: Node, data: bytes, params: frozenset[str], consts: frozenset[str], comparison: bool = False) -> bool:
    flat = re.sub(r"\s+", "", _text(node, data))
    if node.type in _LITERALS or flat in params:
        return True
    if comparison and re.fullmatch(r"(?:System\.)?StringComparison\.\w+", flat):
        return True
    return node.type in ("identifier", "member_access_expression") and _constant(flat, consts)


def _constant(flat: str, consts: frozenset[str]) -> bool:
    """A name, plain or qualified, the checkout declares ``const``."""
    return re.fullmatch(r"(?:@?\w+\.)*@?\w+", flat) is not None and flat.rsplit(".", 1)[-1].lstrip("@") in consts


_VERIFIES_ALL = re.compile(r"\bVerifyAll\s*\(|\.\s*Verifiable\s*\(|\bMockRepository\b|\.\s*Verify\s*\(\s*\)")


def _statement_of(node: Node) -> Node:
    """The statement holding ``node``, or ``node`` outside one."""
    found = node
    while found.parent is not None and not found.type.endswith("_statement"):
        found = found.parent
    return found if found.type.endswith("_statement") else node


#: A ``class``/``record`` keyword and the word after it, found in the RAW text:
#: a lookahead, so that one match never takes another's keyword.
_DECLARATION_HEAD = re.compile(
    r"\b(?:record\s+struct|class|record)\b(?=(?:\s|/\*(?:(?!\*/).)*\*/|//[^\n]*\n)+(@?\w+))", re.DOTALL
)
#: Words that name no class: what follows ``class`` in a constraint or in prose.
_RESERVED = frozenset(
    "abstract as base bool break byte case catch char checked class const continue decimal default delegate do "
    "double else enum event explicit extern false finally fixed float for foreach goto if implicit in int "
    "interface internal is lock long namespace new null object operator out override params private protected "
    "public readonly ref return sbyte sealed short sizeof stackalloc static string struct switch this throw true "
    "try typeof uint ulong unchecked unsafe ushort using virtual void volatile where while".split()
)
#: The nodes a head read from its text may not stand in.
_QUOTING = frozenset(
    {"comment", "string_literal", "verbatim_string_literal", "raw_string_literal", "interpolated_string_expression"}
)
#: An interface runs nothing (`IOFixture` and `IOBase` are no interface's names).
_INTERFACE = re.compile(r"I[A-Z](?![A-Z])\w*")
#: What may stand before ``class`` on the line of a head read from its text.
_HEAD_PREFIX = re.compile(
    r"\s*(?:\[[^\]\n]*\]\s*)*"
    r"(?:(?:public|internal|protected|private|abstract|sealed|static|partial|unsafe|new|file|readonly|ref)\s+)*"
)
#: ``where T : class`` on one line: the constraint, which heads nothing.
_CONSTRAINT = re.compile(r"\bwhere[ \t]+@?\w+[ \t]*:[ \t]*\Z")
#: A character written by its number, which an identifier may be.
_ESCAPE = re.compile(r"(\\*)\\(?:u([0-9a-fA-F]{4})|U([0-9a-fA-F]{8}))")
#: ``class`` with a directive between it and the name it heads, and what
#: follows up to where the head ends.
_HEADLESS = re.compile(r"\b(?:class|record)\b(?:\s|/\*(?:(?!\*/).)*\*/|//(?-s:.)*)*#[^{;]*", re.DOTALL)
#: The names one base list is followed to through aliases; past them, ``_UNKNOWN``.
_MOST_NAMES = 200
_UNKNOWN = "?"
#: What a file with a ``using`` alias holds.
_ALIASING = re.compile(r"\busing\b[^;{}()]*=")
#: ``allows ref struct``, which the grammar does not know.
_ALLOWS_REF = re.compile(
    r"(?:\bwhere\s+@?\w+\s*:\s*allows\s+ref\s+struct\b(?!\s*,))|(?:,\s*allows\s+ref\s+struct\b)"
)
_CONDITIONAL_DIRECTIVE = re.compile(r"^[ \t]*#[ \t]*(?:if|elif|else|endif)\b", re.MULTILINE)


@dataclass(frozen=True)
class _Part:
    """One declaration of a name, as far as its file can be trusted."""

    partial: bool
    #: The namespace and types around it and its own type parameter count;
    #: ``None`` where the file does not parse, when it may be any type.
    space: tuple | None
    bases: frozenset[str]

    def may_complete(self, other: _Part) -> bool:
        """Whether this may be another part of the ``partial`` type ``other``."""
        if self.space is None:
            return True
        return self.partial and (other.space is None or self.space == other.space)


@dataclass(frozen=True)
class _Declared:
    """What the checkout's declarations of one class or record name hold."""

    #: A declaration of it was found, or one may be what does not parse.
    found: bool = False
    #: A head is lost or does not parse: what it derives from cannot be told.
    unreadable: bool = False
    #: A file declaring it verifies every setup.
    verifies: bool = False
    bases: frozenset[str] = frozenset()
    parts: tuple[_Part, ...] = ()


def _unescaped(text: str) -> str:
    """``text`` with each letter, digit or ``_`` written by its number read as
    that character, so a name compares as the compiler reads it."""

    def read(found: re.Match) -> str:
        number = int(found.group(2) or found.group(3), 16)
        char = chr(number) if number < 0x110000 else ""
        # After an odd run of backslashes it is text, not a character.
        if len(found.group(1)) % 2 or not (char.isalnum() or char == "_"):
            return found.group(0)
        return found.group(1) + char

    return _ESCAPE.sub(read, text) if "\\" in text else text


class _BaseChain:
    """Whether a Moq setup's class, or a base class of it, may verify every
    setup: a ``VerifyAll()``, a ``Verifiable()`` with a bare ``Verify()``, a
    ``MockRepository``. Base lists are read off the syntax tree; a base the
    checkout does not declare may, and so may a declaration whose head does
    not parse. ``#if`` branches that each open the class can leave the tree
    with one of its heads only, so a file that does not parse and writes more
    heads of a name than its tree holds is unreadable for that name. The heads
    are counted in the raw text, less those the tree itself shows inside a
    comment or a literal."""

    def __init__(self, root: str) -> None:
        self._root = root
        self._texts: list[str] | None = None
        self._files: dict[str, tuple] = {}
        self._names: dict[str, _Declared] = {}
        self._shared: dict[str, set[str]] | None = None
        self._usings: dict[str, tuple[dict[str, set[str]], dict[str, set[str]]]] = {}
        self._classes: dict[str, bool] = {}
        self._interfaces: dict[tuple, bool] = {}

    def verifies_all(self, text: str, call: Node, data: bytes, elsewhere: Callable[[], bool] = lambda: False) -> bool:
        """``elsewhere`` answers whether what ``text`` itself verifies is in
        other tests, on mocks the call's test never sees."""
        if _VERIFIES_ALL.search(text) and not elsewhere():
            return True
        root = owner = call
        while root.parent is not None:
            root = root.parent
        declarations, lost = self._file(text, root)[:2] if root.has_error else ({}, ())
        if lost:
            return True  # any class here, the call's own too, may have lost its head
        while owner is not None and owner.type not in ("class_declaration", "record_declaration", "struct_declaration"):
            owner = owner.parent
        if owner is None:
            return False
        bases = self._head_bases(owner, data)
        if bases is None:
            return True
        # What another part's file wrote was read with that file's aliases.
        others: set[str] = set()
        name = owner.child_by_field_name("name")
        if name is not None:
            # In a file that does not parse, ``#if`` branches may each write this head.
            for twin in declarations.get(_unescaped(_text(name, data)).lstrip("@"), ()):
                held = self._head_bases(twin, data)
                if held is None:
                    return True
                bases |= held
        if name is not None and any(c.type == "modifier" and _text(c, data) == "partial" for c in owner.children):
            # Another part may hold the base list. What a part's own code
            # verifies is :mod:`flag_cleanup.cs_moq_reach`'s to say.
            declared = self._declared(_unescaped(_text(name, data)).lstrip("@"))
            if declared.unreadable:
                return True
            mine = self._part(owner, data, self._file(text, root))
            for part in declared.parts:
                if part.may_complete(mine):
                    others |= part.bases
        seen: set[str] = set()
        return any(self._base_verifies(base, seen) for base in sorted(self._meant(bases, text) | others))

    def _head_bases(self, declaration: Node, data: bytes) -> set[str] | None:
        """The names one declaration's head derives from; ``None`` when it does not parse."""
        head = [c for c in declaration.children if c.type != "declaration_list"]
        if any(c.is_missing or (c.has_error and c.type != "attribute_list") for c in head):
            return None
        names: set[str] = set()
        for base in (c for c in head if c.type == "base_list"):
            for entry in base.named_children:
                if entry.type in ("argument_list", "comment"):
                    continue  # what a base's constructor is given
                if entry.type == "primary_constructor_base_type":
                    entry = entry.named_children[0]
                names.update(_dotted_names(_unescaped(_text(entry, data))))
        return names

    def _meant(self, bases: set[str] | frozenset[str], text: str) -> set[str]:
        """``bases`` as ``text`` writes them, with each ``using`` alias of that
        file and each ``global using`` one followed to everything it may stand
        for: ``#if`` branches and namespace blocks may alias one name twice.
        The written name of an alias stays only where the checkout declares a
        class of it, which may be nearer than the alias."""
        if self._shared is None:
            self._shared = {}
            for other in self._all_texts():
                if "global" in other:
                    for alias, targets in self._aliases_of(other)[1].items():
                        self._shared.setdefault(alias, set()).update(targets)
        local = self._aliases_of(text)[0]
        meant: set[str] = set()
        seen: set[tuple[str, frozenset[str]]] = set()
        # Each name with the aliases already read through to reach it.
        pending = [(base, frozenset()) for base in bases]
        while pending:
            base, used = pending.pop()
            if (base, used) in seen:
                continue
            if len(seen) == _MOST_NAMES:
                return {_UNKNOWN}
            seen.add((base, used))
            if base.startswith("global::"):
                meant.add(base.removeprefix("global::"))  # no alias is read under it
                continue
            first, mark, rest = re.match(r"([^.:]*)(\.|::|)(.*)", base).groups()
            targets = self._shared.get(first, set()) | local.get(first, set())
            # `using App = App.Tests;` is not followed again from `App.Tests.X`,
            # nor read into a base already written in full.
            if not targets or first in used or any(
                base.startswith(t.removeprefix("global::") + ".") for t in targets
            ):
                meant.add(base)
                continue
            joint = "." if mark else ""
            pending += (
                (name + joint + rest, used | {first}) for target in targets for name in _dotted_names(target)
            )
            # Before `::` the first word is an alias and no class.
            if mark != "::" and self._names_a_class(first):
                meant.add(base)
        return meant

    def _names_a_class(self, name: str) -> bool:
        if name not in self._classes:
            self._classes[name] = any(name in text and name in self._heads(text) for text in self._all_texts())
        return self._classes[name]

    def _aliases_of(self, text: str) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
        """Every target of each ``using X = T;`` of ``text``, and of each
        ``global using`` one."""
        if text not in self._usings:
            local: dict[str, set[str]] = {}
            shared: dict[str, set[str]] = {}
            if _ALIASING.search(text):
                data = text.encode("utf-8")
                for node in _descendants(mock_stubs._PROFILES["csharp"].parse(text, "csharp")):
                    named = node.child_by_field_name("name") if node.type == "using_directive" else None
                    if named is None:
                        continue
                    target = [c for c in node.named_children if c.type != "comment"][-1]
                    held = shared if any(c.type == "global" for c in node.children) else local
                    held.setdefault(_unescaped(_text(named, data)).lstrip("@"), set()).add(
                        _unescaped(_text(target, data))
                    )
            self._usings[text] = local, shared
        return self._usings[text]

    def _base_verifies(self, written: str, seen: set[str]) -> bool:
        if written == _UNKNOWN:
            return True
        if written in seen:
            return False  # judged already
        seen.add(written)
        if "::" in written:
            # Under an extern alias, which names an assembly the checkout need not hold.
            return not _INTERFACE.fullmatch(re.split(r"\.|::", written)[-1])
        *qualifier, name = written.split(".")
        declared = self._declared(name)
        # A qualified name is a declared class only where one stands in such a
        # namespace or type; a file that does not parse places none.
        if not declared.found and self._declares_interface(name, qualifier):
            return False
        if not declared.found or qualifier and not any(
            part.space is None or _stands_in(part.space, qualifier) for part in declared.parts
        ):
            # An interface runs nothing; a library's base cannot be read.
            return not _INTERFACE.fullmatch(name)
        if declared.unreadable or declared.verifies:
            return True
        return any(self._base_verifies(base, seen) for base in sorted(declared.bases))

    def _declares_interface(self, name: str, qualifier: list[str]) -> bool:
        """Whether the checkout declares an interface ``name``, where
        ``qualifier`` says: ``IOBase`` and ``IUIDriver`` look alike."""
        asked = (name, *qualifier)
        if asked not in self._interfaces:
            self._interfaces[asked] = self._finds_interface(name, qualifier)
        return self._interfaces[asked]

    def _finds_interface(self, name: str, qualifier: list[str]) -> bool:
        for text in self._all_texts():
            if "interface" not in text or name not in text:
                continue
            data = text.encode("utf-8")
            file = self._file(text)
            for node in _descendants(mock_stubs._PROFILES["csharp"].parse(text, "csharp")):
                named = node.child_by_field_name("name") if node.type == "interface_declaration" else None
                if named is None or _unescaped(_text(named, data)).lstrip("@") != name:
                    continue
                part = self._part(node, data, file) if qualifier else None
                if not qualifier or part and part.space is not None and _stands_in(part.space, qualifier):
                    return True
        return False

    def _declared(self, name: str) -> _Declared:
        """Every declaration of the class or record ``name`` in the checkout."""
        if name in self._names:
            return self._names[name]
        found = unreadable = verifies = False
        bases: set[str] = set()
        every: list[_Part] = []
        for text in self._all_texts():
            if name not in text:
                continue
            file = self._file(text)
            declarations, lost, data, recovered, _namespace = file
            nodes = declarations.get(name, [])
            if not nodes and name not in lost:
                continue  # it only mentions the name
            found = True
            verifies = verifies or _VERIFIES_ALL.search(text) is not None
            if name in recovered:
                held = frozenset(self._meant(recovered[name], text))
                every.append(_Part(False, None, held))
                bases |= held
            elif name in lost:
                unreadable = True
            for node in nodes:
                part = self._part(node, data, file)
                if part is None:
                    unreadable = True
                    continue
                part = replace(part, bases=frozenset(self._meant(part.bases, text)))
                every.append(part)
                bases |= part.bases
        self._names[name] = _Declared(found, unreadable, verifies, frozenset(bases), tuple(every))
        return self._names[name]

    def _all_texts(self) -> list[str]:
        """Every C# file of the checkout, as the compiler reads its names."""
        if self._texts is None:
            self._texts = []
            for file in source_index.files(self._root, (".cs",), with_ignored=True):
                try:
                    text = Path(file.path).read_text(encoding="utf-8-sig", errors="replace")
                except OSError:
                    continue
                self._texts.append(_ALLOWS_REF.sub("", _unescaped(text)))
        return self._texts

    def _part(self, node: Node, data: bytes, file: tuple) -> _Part | None:
        """One declaration; ``None`` when its head does not parse."""
        bases = self._head_bases(node, data)
        if bases is None:
            return None
        partial = any(c.type == "modifier" and _text(c, data) == "partial" for c in node.children)
        namespace = file[4]
        space: list = []
        above: Node | None = node
        while above is not None:
            named = above.child_by_field_name("name")
            if above.type == "namespace_declaration" and named is not None:
                space[:0] = _namespace_parts(named, data)
            elif above.type.endswith("_declaration") and named is not None and above.type != "file_scoped_namespace_declaration":
                listed = next((c for c in above.named_children if c.type == "type_parameter_list"), None)
                arity = 0 if listed is None else sum(c.type == "type_parameter" for c in listed.named_children)
                space[:0] = [(_unescaped(_text(named, data)).lstrip("@"), arity)]
            above = above.parent
        return _Part(partial, None if namespace is None else (*namespace, *space), frozenset(bases))

    def _file(self, text: str, root: Node | None = None) -> tuple:
        """One file's classes and records by name, the names it writes more
        heads of than its tree holds, its bytes, the base lists read from the
        text for a lost head, and its file-scoped namespace (``None`` when the
        namespace of its declarations cannot be read)."""
        if text not in self._files:
            root = root or mock_stubs._PROFILES["csharp"].parse(text, "csharp")
            data = text.encode("utf-8")
            declarations: dict[str, list[Node]] = {}
            scoped: list[Node] = []
            for node in _descendants(root):
                if node.type in ("class_declaration", "record_declaration"):
                    named = node.child_by_field_name("name")
                    if named is not None:
                        declarations.setdefault(_unescaped(_text(named, data)).lstrip("@"), []).append(node)
                elif node.type == "file_scoped_namespace_declaration":
                    scoped.append(node)
            lost: set[str] = set()
            recovered: dict[str, frozenset[str]] = {}
            namespace: tuple | None = None
            if root.has_error:
                heads = self._heads(text)
                lost = {name for name, at in heads.items() if len(at) > len(declarations.get(name, ()))}
                # Any name of a head split by a directive may be the class's.
                lost |= {word for head in _HEADLESS.findall(text) for word in re.findall(r"\w+", head)} - _RESERVED
                for name in lost:
                    if (len(heads.get(name, ())) == 1 and not declarations.get(name)
                            and self._written_as_code(text, root, heads[name][0])):
                        bases = self._read_head(text, heads[name][0], name)
                        if bases is not None:
                            recovered[name] = bases
            elif not scoped:
                namespace = ()
            elif len(scoped) == 1 and scoped[0].parent is not None and scoped[0].parent.parent is None:
                named = scoped[0].child_by_field_name("name")
                if named is not None:
                    namespace = _namespace_parts(named, data)
            self._files[text] = declarations, frozenset(lost), data, recovered, namespace
        return self._files[text]

    @staticmethod
    def _heads(text: str) -> dict[str, list[int]]:
        """Where each name's heads start in the text, comments and strings
        included: in a file that does not parse, the tree cannot say which of
        them are code."""
        heads: dict[str, list[int]] = {}
        for match in _DECLARATION_HEAD.finditer(text):
            name = match.group(1)
            if name in _RESERVED or _CONSTRAINT.search(text, text.rfind("\n", 0, match.start()) + 1, match.start()):
                continue
            heads.setdefault(name.lstrip("@"), []).append(match.start())
        return heads

    @staticmethod
    def _written_as_code(text: str, root: Node, start: int) -> bool:
        """Whether a head may be read from its text: nothing says it stands in
        a comment or a string, where it declares nothing."""
        if not _HEAD_PREFIX.fullmatch(text, text.rfind("\n", 0, start) + 1, start):
            return False
        if text.rfind("/*", 0, start) > text.rfind("*/", 0, start):
            return False
        offset = len(text[:start].encode("utf-8"))
        node = root.descendant_for_byte_range(offset, offset + 1)
        while node is not None:
            if node.type in _QUOTING:
                return False
            node = node.parent
        return True

    def _read_head(self, text: str, start: int, name: str) -> frozenset[str] | None:
        """The base list of a head the tree lost, read by parsing the head
        alone; ``None`` when no directive-free text before a ``{`` or ``;``
        parses as it."""
        for found, brace in zip(range(8), re.compile(r"[{;]").finditer(text, start)):
            head = text[start : brace.start()]
            if _CONDITIONAL_DIRECTIVE.search(head):
                return None
            alone = head + "{}"
            root = mock_stubs._PROFILES["csharp"].parse(alone, "csharp")
            if root.has_error or len(root.named_children) != 1:
                continue
            node = root.named_children[0]
            named = node.child_by_field_name("name")
            if node.type not in ("class_declaration", "record_declaration") or named is None:
                continue
            data = alone.encode("utf-8")
            if _text(named, data).lstrip("@") != name:
                continue
            bases = self._head_bases(node, data)
            return None if bases is None else frozenset(bases)
        return None


def _namespace_parts(named: Node, data: bytes) -> tuple[str, ...]:
    """A namespace's name, one identifier at a time, as written."""
    found = sorted((n for n in _descendants(named) if n.type == "identifier"), key=lambda n: n.start_byte)
    return tuple(_unescaped(_text(n, data)).lstrip("@") for n in found)


def _base_names(text: str) -> list[str]:
    """The simple names of a base list (`Base<T>, IDisposable`)."""
    depth, part, parts = 0, "", []
    for ch in text:
        if ch == "<":
            depth += 1
        elif ch == ">":
            depth -= 1
        elif ch == "," and depth == 0:
            parts.append(part)
            part = ""
            continue
        if depth == 0 and ch not in "<>":
            part += ch
    parts.append(part)
    return [p.strip().rsplit(".", 1)[-1].lstrip("@") for p in parts if p.strip()]


def _dotted_names(text: str) -> list[str]:
    """The names of a base list, qualifiers kept and type arguments left out."""
    depth, part, parts = 0, "", []
    for ch in text:
        if ch == "<":
            depth += 1
        elif ch == ">":
            depth -= 1
        elif ch == "," and depth == 0:
            parts.append(part)
            part = ""
            continue
        if depth == 0 and ch not in "<>":
            part += ch
    parts.append(part)
    found = (re.sub(r"/\*.*?\*/|\s|@", "", p) for p in parts)
    return [p for p in found if p]


def _stands_in(space: tuple, qualifier: list[str]) -> bool:
    """Whether ``qualifier`` names the namespace and types around a
    declaration whose ``space`` ends with its own name."""
    around = [p if isinstance(p, str) else p[0] for p in space[:-1]]
    return around[-len(qualifier):] == qualifier


def _declared_strings(root: str, flag_key: str) -> frozenset[str]:
    """The names every string constant of the checkout declaring them holds
    a value other than ``flag_key`` in: what names another key for sure."""
    values: dict[str, set[str]] = {}
    for file in source_index.files(root, (".cs",), with_ignored=True):
        try:
            text = Path(file.path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for match in _DECLARED_STRING.finditer(text):
            values.setdefault(match.group(1), set()).add(match.group(2))
    return frozenset(name for name, held in values.items() if flag_key not in held)


def _parenthesised(line: str, start: int) -> str:
    """The text of the parentheses opening at ``start``, to the line's end
    when they do not close on it."""
    depth = 0
    for at in range(start, len(line)):
        if line[at] == "(":
            depth += 1
        elif line[at] == ")":
            depth -= 1
            if depth == 0:
                return line[start : at + 1]
    return line[start:]


def _relative(path: str, root: str) -> str:
    try:
        return Path(path).resolve().relative_to(Path(root).resolve()).as_posix()
    except ValueError:
        return path


def _text(node: Node, data: bytes) -> str:
    return data[node.start_byte : node.end_byte].decode("utf-8", errors="replace")


def _plain_target(target: str) -> str | None:
    """An alias target as a dotted name, generic arguments, ``global::`` and
    an ``extern alias`` qualifier dropped; ``None`` for anything else."""
    flat = re.sub(r"\s+", "", target)
    flat = re.sub(r"^(?:global|@?\w+)::", "", flat)
    depth, plain = 0, ""
    for ch in flat:
        depth += (ch == "<") - (ch == ">")
        if depth == 0 and ch not in "<>":
            plain += ch
    return plain if re.fullmatch(r"@?\w+(?:\.@?\w+)*", plain) else None


def _opening(text: str, closing: int) -> int | None:
    """The index of the ``(`` matching the ``)`` at ``closing``."""
    depth = 0
    for at in range(closing, max(-1, closing - 2000), -1):
        ch = text[at]
        depth += (ch == ")") - (ch == "(")
        if depth == 0:
            return at
    return None


_MEMBER_SCOPES = ("method_declaration", "constructor_declaration", "destructor_declaration", "operator_declaration",
                  "conversion_operator_declaration", "local_function_statement", "lambda_expression",
                  "anonymous_method_expression", "accessor_declaration", "indexer_declaration")


def _writes_field(root: Node, data: bytes, name: str, ours: int | None) -> bool:
    """Whether a statement of the file ``root`` may write the field ``name``
    of the type starting at byte ``ours`` of it (``None``: a type of another
    file). A declaration never writes it; ``x.N``/``x?.N``/an object or
    ``with`` initializer's ``N`` may; an unqualified or ``this.`` ``N`` may
    unless a local or parameter of that name is in scope (unqualified only)
    or the innermost type around it is not ours and declares a member of
    that name itself, which hides any other. A write is an assignment of any
    operator, ``++``/``--``, a ``ref``/``out`` argument or a deconstruction
    target."""
    for node in _descendants(root):
        if node.type != "identifier" or _tx(node, data).lstrip("@") != name:
            continue
        parent = node.parent
        if parent is None or (parent.type in ("variable_declarator", "parameter", "property_declaration")
                              and parent.child_by_field_name("name") == node):
            continue
        target, qualified = node, None
        if parent.type == "member_access_expression" and parent.child_by_field_name("name") == node:
            target = parent
            qualified = "this" if _tx(parent.child_by_field_name("expression"), data) == "this" else "other"
        elif parent.type == "member_binding_expression":
            target, qualified = parent, "other"
        elif parent.type == "member_access_expression":
            continue  # `N.x`: read
        if not _written_at(target):
            continue
        if qualified is None and target.parent is not None and target.parent.type == "assignment_expression" \
                and target.parent.parent is not None and target.parent.parent.type in (
                    "initializer_expression", "with_initializer", "anonymous_object_creation_expression"):
            qualified = "other"  # `new X { N = v }`: the created object's
        if qualified == "other":
            return True
        owner = _enclosing_type(node)
        if owner is None or (ours is not None and owner.start_byte == ours):
            return True
        if qualified is None and _local_in_scope(node, name, data):
            continue
        if not _declares_member(owner, name, data):
            return True
    return False


def _written_at(target: Node) -> bool:
    parent = target.parent
    if parent is None:
        return False
    if parent.type == "assignment_expression" and parent.child_by_field_name("left") == target:
        return True
    if parent.type in ("prefix_unary_expression", "postfix_unary_expression") and re.search(
        r"\+\+|--", parent.text.decode("utf-8", "replace")
    ):
        return True
    if parent.type == "argument" and re.match(r"(?:ref|out)\b", parent.text.decode("utf-8", "replace")):
        return True
    node = target
    while node.parent is not None and node.parent.type in ("argument", "tuple_expression"):
        node = node.parent
        if node.type == "tuple_expression" and node.parent is not None and node.parent.type == "assignment_expression" \
                and node.parent.child_by_field_name("left") == node:
            return True
    return False


def _local_in_scope(at: Node, name: str, data: bytes) -> bool:
    """Whether a local or parameter called ``name`` is surely in scope at
    ``at``: declared by a statement of an enclosing block, a ``for``,
    ``foreach``, ``using`` or ``catch`` around it, or a parameter of an
    enclosing member, lambda or local function."""
    node = at
    while node.parent is not None:
        previous, node = node, node.parent
        if node.type in ("class_declaration", "struct_declaration", "record_declaration", "interface_declaration"):
            return False
        if node.type == "block" or node.type == "switch_section":
            for statement in node.named_children:
                if statement.type != "local_declaration_statement" or statement.start_byte > at.start_byte:
                    continue
                for declarator in _descendants(statement):
                    if declarator.type == "variable_declarator" and _tx(declarator.child_by_field_name("name"), data) == name:
                        return True
        if node.type in ("for_statement", "using_statement", "fixed_statement") and previous != node.child_by_field_name("initializer"):
            for declarator in _descendants(node.child_by_field_name("initializer") or node.child_by_field_name("declaration")
                                           or node):
                if declarator.type == "variable_declarator" and _tx(declarator.child_by_field_name("name"), data) == name:
                    if declarator.start_byte < at.start_byte:
                        return True
        if node.type == "foreach_statement" and previous == node.child_by_field_name("body") \
                and _tx(node.child_by_field_name("left"), data) == name:
            return True
        if node.type == "catch_clause":
            declaration = next((c for c in node.named_children if c.type == "catch_declaration"), None)
            if declaration is not None and _tx(declaration.child_by_field_name("name"), data) == name:
                return True
        if node.type in _MEMBER_SCOPES:
            parameters = node.child_by_field_name("parameters")
            for parameter in _descendants(parameters) if parameters is not None else ():
                if parameter.type in ("parameter", "implicit_parameter") and (
                    _tx(parameter.child_by_field_name("name"), data) == name or (
                        parameter.type == "implicit_parameter" and _tx(parameter, data) == name)
                ):
                    return True
            if node.type == "lambda_expression":
                implicit = next((c for c in node.named_children if c.type == "implicit_parameter"), None)
                if implicit is not None and _tx(implicit, data) == name:
                    return True
    return False


def _declares_member(owner: Node, name: str, data: bytes) -> bool:
    """Whether the type ``owner`` (this part of it) declares a field,
    property, event or primary constructor parameter called ``name``."""
    body = owner.child_by_field_name("body")
    for member in body.named_children if body is not None else ():
        if member.type in ("field_declaration", "event_field_declaration"):
            for declarator in _descendants(member):
                if declarator.type == "variable_declarator" and _tx(declarator.child_by_field_name("name"), data) == name:
                    return True
        elif member.type in ("property_declaration", "event_declaration") \
                and _tx(member.child_by_field_name("name"), data) == name:
            return True
    parameters = next((c for c in owner.named_children if c.type == "parameter_list"), None)
    return any(p.type == "parameter" and _tx(p.child_by_field_name("name"), data) == name
               for p in (parameters.named_children if parameters is not None else ()))


#: A ``global using`` that brings ``Unsafe`` (statically or by an alias) to
#: every file.
_GLOBAL_UNSAFE = re.compile(r"\bglobal\s+using\b[^;]*\bUnsafe\s*;")
#: A reflection lookup that may return fields, by name (singular: the name is
#: its first argument) or all of them (plural, ``TypeInfo``'s ``Declared…``),
#: and the expression-tree accessors that take a field's name.
_REFLECTED = re.compile(
    r"(?<![\w@])(?<!BindingFlags\.)(?:GetField|GetMember|GetRuntimeField|GetDeclaredField|GetFields|GetMembers"
    r"|GetRuntimeFields|DeclaredFields|DeclaredMembers|PropertyOrField|(?<=Expression\.)Field)(?!\w)"
)
#: Expression-tree accessors: they write only inside an assignment or a
#: binding the tree builds (:data:`_TREE_WRITES`).
_TREE_ACCESSORS = frozenset({"PropertyOrField", "Field"})
#: Lookups whose first argument is the member's name.
_SINGULAR = frozenset({"GetField", "GetMember", "GetRuntimeField", "GetDeclaredField"})
_TREE_WRITES = re.compile(r"(?<![\w@])(?:\w*Assign|Bind|MemberBind|MemberInit)\s*\(")
#: Lookups that return non-public members whatever flags they are given.
_ALWAYS_NON_PUBLIC = frozenset(
    {"GetRuntimeField", "GetRuntimeFields", "GetDeclaredField", "DeclaredFields", "DeclaredMembers", "PropertyOrField", "Field"}
)


def _may_be_non_public(text: str, end: int, singular: bool) -> bool:
    """Whether the lookup ending at ``end`` of ``text`` may be given
    ``BindingFlags.NonPublic``: its arguments spell ``NonPublic``, or hold
    anything but string literals, ``nameof``s and ``BindingFlags``/
    ``MemberTypes`` names joined by ``|`` (a variable, a cast number, a call).
    No call (a property, a method group): may."""
    opened = re.match(r"\s*(?:<[^<>()]*>)?\s*\(", text[end:])
    if opened is None:
        return True
    depth, at = 1, end + opened.end()
    start = at
    while at < len(text) and depth:
        depth += {"(": 1, ")": -1}.get(text[at], 0)
        at += 1
    if depth:
        return True
    arguments = text[start: at - 1]
    if "NonPublic" in arguments:
        return True
    if singular:
        # The name is the first argument; only the others may be flags.
        depth, cut = 0, None
        for index, ch in enumerate(arguments):
            depth += {"(": 1, ")": -1, "[": 1, "]": -1, "<": 0}.get(ch, 0)
            if ch == "," and depth == 0:
                cut = index
                break
        arguments = "" if cut is None else arguments[cut + 1:]
    rest = re.sub(r'"(?:[^"\\]|\\.)*"|nameof\s*\([^()]*\)|(?:System\.Reflection\.)?(?:BindingFlags|MemberTypes)\.\w+', "", arguments)
    return re.sub(r"[\s|,()]", "", rest) != ""


def _reflected_name(text: str, end: int) -> str | None:
    """The member name a reflection lookup ending at ``end`` of ``text``
    names: a string literal's value or a ``nameof``'s last name; ``None``
    when it names none (a plural form, no call, a computed or verbatim
    name, or ``PropertyOrField``'s second argument)."""
    rest = text[end:]
    opened = re.match(r"\s*(?:<[^<>()]*>)?\s*\(", rest)
    if opened is None:
        return None
    inner = rest[opened.end():]
    if text[:end].endswith("PropertyOrField"):
        comma = re.match(r"[^,()]*(?:\([^()]*\)[^,()]*)*,", inner)
        if comma is None:
            return None
        inner = inner[comma.end():]
    literal = re.match(r'\s*"([A-Za-z_]\w*)"\s*[,)]', inner)
    if literal is not None:
        return literal.group(1)
    named = re.match(r"\s*nameof\s*\(\s*(?:[\w.]+\.)?@?([A-Za-z_]\w*)\s*\)\s*[,)]", inner)
    return named.group(1) if named is not None else None
