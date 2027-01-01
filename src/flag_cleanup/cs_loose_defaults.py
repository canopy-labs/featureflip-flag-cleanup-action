"""C# tests that rely on a loose test double's default ``false`` for the flag.

A test builds a double of the flag read's type and never stubs the read::

    var features = Substitute.For<IFeatureService>();      // NSubstitute
    var features = new Mock<IFeatureService>();            // Moq, MockBehavior.Default
    var features = A.Fake<IFeatureService>();              // FakeItEasy
    public void X(SutProvider<CleanupJob> sutProvider)     // a SutProvider's auto-substitutes

The read then answers ``false``. When the removal keeps the ``true`` branch,
that test ran the branch the removal deletes: it is a pin of ``false``, and goes
as a test stubbing ``false`` does. With the ``false`` branch kept the default is
the kept value, and nothing changes here.

A test is deleted only when all of these hold, each checked on the text:

* Its class builds a double of the type the read is called on (a type the
  repository declares the accessor in, or one such a type derives from or
  implements, or the declared type of the field a folded read is called on), or
  the test takes or builds a ``SutProvider<T>`` of a class this run folds a
  read in.
* The test, or its class outside its test methods (fields, constructor,
  helpers), names a class this run folds a read in, and the test (or a helper
  of its class it calls) calls a member of that class which runs the read:
  the member holding it, or one calling that within the class. A read in a
  constructor or a field's initializer runs whenever the class is built.
* Nothing in its class can change what the read answers for this key outside
  another test's own body: no spelling of the key, no stub of the accessor
  with an any-argument matcher (``Arg.Any``, ``It.IsAny``, ``A<string>._``) or
  ``ReturnsForAnyArgs``, no ``SetReturnsDefault``, and no Moq double built
  ``MockBehavior.Strict`` (its read throws, so it pins nothing).
* The test's own body does not spell the key: a test stubbing it is decided
  by the stub pass.
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterable
from pathlib import Path

from tree_sitter import Node

from flag_cleanup import mock_stubs, source_index, unused

#: The removal kinds of a test deleted here, and of one left for the
#: customer's CI to judge, for the pull request.
DEFAULT_TEST = mock_stubs.DEFAULT_TEST
DEFAULT_TEST_KEPT = mock_stubs.DEFAULT_TEST_KEPT

_TYPES = ("class_declaration", "record_declaration", "struct_declaration")
_MARKERS = mock_stubs._TEST_MARKERS | mock_stubs._PARAMETERISED_MARKERS | frozenset({"SkippableFact", "SkippableTheory"})


def _walk(node: Node) -> Iterable[Node]:
    stack = [node]
    while stack:
        current = stack.pop()
        yield current
        stack.extend(reversed(current.children))


def _text(node: Node, data: bytes) -> str:
    return data[node.start_byte : node.end_byte].decode("utf-8", "replace")


def _test_name(method: Node, data: bytes) -> str | None:
    if method.type != "method_declaration":
        return None
    markers = {
        mock_stubs._simple_name(_text(attribute, data))
        for attribute_list in method.children
        if attribute_list.type == "attribute_list"
        for attribute in attribute_list.named_children
        if attribute.type == "attribute"
    }
    name = method.child_by_field_name("name")
    return _text(name, data) if markers & _MARKERS and name is not None else None


def _words(names: Iterable[str]) -> re.Pattern[str] | None:
    names = sorted({n for n in names if n}, key=len, reverse=True)
    return re.compile(r"(?<![\w@])(?:" + "|".join(re.escape(n) for n in names) + r")(?!\w)") if names else None


#: In :func:`reading_classes`' members: the read runs when the class is built.
CONSTRUCTION = "<construction>"
_MEMBERS = ("method_declaration", "property_declaration", "constructor_declaration", "field_declaration", "indexer_declaration")


def _reaching_members(owner: Node, offsets: list[int], data: bytes) -> set[str]:
    """The members of ``owner`` that run a read at ``offsets``: the ones holding
    it, and those calling them, within the class. A read in a constructor or
    a field's initializer runs when the class is built (:data:`CONSTRUCTION`)."""
    body = owner.child_by_field_name("body")
    members = [m for m in (body.named_children if body is not None else []) if m.type in _MEMBERS]
    reached: set[str] = set()
    named: dict[str, list[Node]] = {}
    for member in members:
        name = member.child_by_field_name("name")
        label = CONSTRUCTION if member.type in ("constructor_declaration", "field_declaration") else (
            _text(name, data) if name is not None else "this"
        )
        named.setdefault(label, []).append(member)
        if any(member.start_byte <= at < member.end_byte for at in offsets):
            reached.add(label)
    grown = True
    while grown:
        grown = False
        for label, nodes in named.items():
            if label in reached:
                continue
            calls = _words(r for r in reached if r != CONSTRUCTION)
            if calls is not None and any(calls.search(_text(n, data)) for n in nodes):
                reached.add(label)
                grown = True
    return reached


def _whole_condition(root: Node, at: int) -> bool:
    """Whether the read starting at byte ``at`` is, but for ``await``, ``!`` and
    parentheses, the whole condition of an ``if`` or a ``?:``, or the whole
    value a member returns: the branch it picks then depends on nothing else."""
    read = None
    for node in _walk(root):
        if node.type == "invocation_expression" and node.start_byte == at:
            read = node  # the outermost one starting there: the walk is outer first
            break
    if read is None:
        return False
    node = read
    while node.parent is not None and (
        node.parent.type in ("await_expression", "parenthesized_expression")
        or (node.parent.type == "prefix_unary_expression" and node.parent.text.startswith(b"!"))
    ):
        node = node.parent
    parent = node.parent
    if parent is None:
        return False
    if parent.type in ("if_statement", "conditional_expression"):
        condition = parent.child_by_field_name("condition")
        return condition is not None and condition.id == node.id
    return parent.type in ("arrow_expression_clause", "return_statement")


_LITERALS = frozenset({
    "integer_literal", "real_literal", "boolean_literal", "character_literal", "string_literal",
    "verbatim_string_literal", "null_literal",
})


def _literal(node: Node | None, data: bytes) -> str | None:
    """The text of a plain literal, or None."""
    while node is not None and node.type == "parenthesized_expression" and node.named_children:
        node = node.named_children[0]
    return _text(node, data) if node is not None and node.type in _LITERALS else None


def _read_sense(condition: Node | None, offsets: list[int], data: bytes) -> bool | None:
    """True when ``condition`` is a read at ``offsets`` (bar ``await`` and
    parentheses), False when it is its ``!``, None otherwise."""
    if condition is None:
        return None
    negated = False
    node = condition
    while True:
        if node.type in ("parenthesized_expression", "await_expression") and node.named_children:
            node = node.named_children[-1]
        elif node.type == "prefix_unary_expression" and node.text.startswith(b"!") and node.named_children:
            negated = not negated
            node = node.named_children[-1]
        else:
            break
    if node.type != "invocation_expression" or not any(node.start_byte <= at < node.end_byte for at in offsets):
        return None
    return not negated


def _returned(statement: Node | None, data: bytes) -> str | None:
    """The literal a ``return L;`` (or ``{ return L; }``) gives back, or None."""
    if statement is not None and statement.type == "block":
        inner = [c for c in statement.named_children if c.type != "comment"]
        statement = inner[0] if len(inner) == 1 else None
    if statement is None or statement.type != "return_statement" or not statement.named_children:
        return None
    return _literal(statement.named_children[0], data)


def _value(literal: str) -> object:
    """A literal's value, so ``1`` and ``1.0`` compare equal; its text otherwise."""
    text = literal.lower().replace("_", "")
    try:
        if text.startswith("0x"):
            return float(int(text.rstrip("ul"), 16))
        if text.startswith("0b"):
            return float(int(text.rstrip("ul")[2:], 2))
        return float(text.rstrip("ulfdm"))
    except ValueError:
        return literal


def _method_counts(owner: Node, data: bytes) -> dict[str, int]:
    body = owner.child_by_field_name("body")
    counts: dict[str, int] = {}
    for member in body.named_children if body is not None else []:
        name = member.child_by_field_name("name") if member.type == "method_declaration" else None
        if name is not None:
            counts[_text(name, data)] = counts.get(_text(name, data), 0) + 1
    return counts


def _provable_branches(owner: Node, offsets: list[int], data: bytes) -> dict[str, tuple[str, str, int]]:
    """``member -> (value with the read false, value with it true)`` for each
    member of ``owner`` whose first statement that can leave it (or whose
    expression body) is the read as the whole condition of literal results: ``if (!read) { return 0; }
    return 1;``, ``return read ? "a" : "b";``, ``=> read``. Only there does a
    call of the member say, from literals alone, what each branch returns."""
    found: dict[str, tuple[str, str, int]] = {}
    counts = _method_counts(owner, data)
    body = owner.child_by_field_name("body")
    for member in body.named_children if body is not None else []:
        if member.type != "method_declaration":
            continue
        name = member.child_by_field_name("name")
        block = member.child_by_field_name("body")
        if name is None or block is None or counts.get(_text(name, data), 0) != 1:
            continue  # an overload: which one a call binds to is not read here
        parameters = member.child_by_field_name("parameters")
        arity = len([p for p in (parameters.named_children if parameters is not None else []) if p.type == "parameter"])
        values: tuple[str, str] | None = None
        if block.type == "arrow_expression_clause" and block.named_children:
            expression = block.named_children[0]
        elif block.type == "block":
            statements = [c for c in block.named_children if c.type != "comment"]
            # Statements before the read that cannot leave the member (no
            # `return`, `yield` or `goto` anywhere in them) do not choose
            # what it returns: `Runs++;`.
            while statements and statements[0].type != "if_statement" and statements[0].type != "return_statement" and not any(
                n.type in ("return_statement", "yield_statement", "goto_statement") for n in _walk(statements[0])
            ):
                statements = statements[1:]
            first = statements[0] if statements else None
            expression = None
            if first is not None and first.type == "return_statement" and first.named_children:
                expression = first.named_children[0]
            elif first is not None and first.type == "if_statement":
                sense = _read_sense(first.child_by_field_name("condition"), offsets, data)
                taken = _returned(first.child_by_field_name("consequence"), data)
                alternative = first.child_by_field_name("alternative")
                if alternative is not None and alternative.type == "else_clause" and alternative.named_children:
                    alternative = alternative.named_children[0]
                other = _returned(alternative, data) if alternative is not None else (
                    _returned(statements[1], data) if len(statements) > 1 else None
                )
                if sense is not None and taken is not None and other is not None:
                    values = (other, taken) if sense else (taken, other)
        else:
            continue
        if values is None and expression is not None:
            if expression.type == "conditional_expression":
                sense = _read_sense(expression.child_by_field_name("condition"), offsets, data)
                yes = _literal(expression.child_by_field_name("consequence"), data)
                no = _literal(expression.child_by_field_name("alternative"), data)
                if sense is not None and yes is not None and no is not None:
                    values = (no, yes) if sense else (yes, no)
            else:
                sense = _read_sense(expression, offsets, data)
                if sense is not None:
                    values = ("false", "true") if sense else ("true", "false")
        if values is not None and _value(values[0]) != _value(values[1]):
            found[_text(name, data)] = (*values, arity)
    return found


def _other_parts_counts(owner: Node, path: str, data: bytes) -> dict[str, int] | None:
    """Method counts of the OTHER parts of the partial class ``owner`` (at
    ``path``), read from every checkout file the type index lists for its
    name; None when one cannot be read."""
    from flag_cleanup import cs_stub_receivers

    name = owner.child_by_field_name("name")
    if name is None:
        return None
    label = _text(name, data)
    counts: dict[str, int] = {}
    for other, _ in cs_stub_receivers._type_index(os.path.dirname(path)).get(label, ()):
        try:
            # Line endings as they are, so this file's offsets match ``owner``'s.
            with open(other, encoding="utf-8", errors="replace", newline="") as handle:
                text = handle.read()
        except OSError:
            return None
        other_data = text.encode("utf-8")
        for node in _walk(mock_stubs._PROFILES["csharp"].parse(text, "csharp")):
            if node.type in _TYPES and (n := node.child_by_field_name("name")) is not None and _text(n, other_data) == label:
                if os.path.abspath(other) == os.path.abspath(path) and node.start_byte == owner.start_byte:
                    continue  # this part
                for key, value in _method_counts(node, other_data).items():
                    counts[key] = counts.get(key, 0) + value
    return counts


def reading_classes(
    texts: dict[str, str], spellings: dict[str, frozenset[str]], accessors: tuple[str, ...]
) -> tuple[frozenset[str], frozenset[str], frozenset[str], bool]:
    """``(classes, receiver types, members)``: the classes holding a read of
    the key (an accessor call whose first argument is one of the file's
    spellings of it), the declared types of the names those reads are called
    on, the members of those classes that run one (:func:`_reaching_members`),
    and whether every such read is the whole condition of its branch
    (:func:`_whole_condition`). A class with a test method is no subject, and
    is left out."""
    if not accessors:
        return frozenset(), frozenset(), frozenset(), False, {}
    from flag_cleanup import cs_stub_receivers

    callee = "|".join(re.escape(a) for a in sorted(accessors, key=len, reverse=True))
    classes: set[str] = set()
    receivers: set[str] = set()
    members: set[str] = set()
    provable: dict[str, tuple[str, str, int]] = {}
    whole = True
    for path, text in texts.items():
        keys = spellings.get(path, frozenset())
        if not keys:
            continue
        key = "|".join(re.escape(k) for k in sorted(keys, key=len, reverse=True))
        read = re.compile(rf"(?:(?P<receiver>[A-Za-z_]\w*)\s*\.\s*)?(?:{callee})\s*\(\s*(?:{key})\s*[,)]")
        hits = list(read.finditer(text))
        if not hits:
            continue
        data = text.encode("utf-8")
        root = mock_stubs._PROFILES["csharp"].parse(text, "csharp")
        by_owner: dict[int, tuple[Node, list[int]]] = {}
        for hit in hits:
            at = len(text[: hit.start()].encode("utf-8"))
            owner = None
            for node in _walk(root):
                if node.type in _TYPES and node.start_byte <= at < node.end_byte:
                    owner = node  # innermost wins: the walk is outer first
            if owner is None or any(_test_name(m, data) for m in _walk(owner)):
                continue
            by_owner.setdefault(owner.id, (owner, []))[1].append(at)
            # The match may start at the receiver; the call starts there too.
            whole = whole and _whole_condition(root, at)
            name = owner.child_by_field_name("name")
            if name is not None:
                classes.add(_text(name, data))
            if hit.group("receiver"):
                declared = cs_stub_receivers._declared_type(hit.group("receiver"), text)
                if declared is not None:
                    receivers.add(cs_stub_receivers._simple(declared))
        for owner, offsets in by_owner.values():
            members |= _reaching_members(owner, offsets, data)
            branches = _provable_branches(owner, offsets, data)
            if branches and any(_text(m, data) == "partial" for m in owner.children if m.type == "modifier"):
                # Another part of the class may declare an overload.
                others = _other_parts_counts(owner, path, data)
                branches = {k: v for k, v in branches.items() if others is not None and others.get(k, 0) == 0}
            for label, values in branches.items():
                provable[label] = values if provable.get(label, values) == values else ("", "", -1)
    provable = {k: v for k, v in provable.items() if v[2] >= 0}
    return frozenset(classes), frozenset(receivers), frozenset(members), whole and bool(classes), provable


def plan(
    source: str,
    subjects: frozenset[str],
    double_types: frozenset[str],
    key_words: frozenset[str],
    accessors: tuple[str, ...],
    original: str | None = None,
    members: frozenset[str] = frozenset({CONSTRUCTION}),
    whole: bool = True,
    inherited: str = "",
    provable: dict[str, tuple[str, str, int]] | None = None,
    known_types: frozenset[str] | None = None,
) -> tuple[str, list[mock_stubs.Removal]]:
    """``source`` with the default-relying tests that may go deleted, and a row
    for each default-relying test: :data:`DEFAULT_TEST` deleted,
    :data:`DEFAULT_TEST_KEPT` left for the customer's CI to judge.

    One goes only when, besides every folded read being the whole condition
    of its branch (``whole``), :func:`_eligible` says it may: its class also
    tests the flag `true`, its double goes only into the subject, and it
    asserts what the member running the read returns. When in doubt, it is
    listed: a listed test is never wrong output. ``original`` is the customer's text when an
    earlier test-double pass edited the file; the tests are judged there,
    since a stub of the kept value that pass deleted made its test no such test."""
    judged = _eligible(
        original if original is not None else source, subjects, double_types, key_words, accessors,
        members=members, inherited=inherited, provable=provable, known_types=known_types,
    )
    decided = {(owner, name): both and whole for owner, name, _, both in judged}
    found = [
        (owner, name, method, decided[(owner, name)])
        for owner, name, method, _ in _eligible(source, subjects, double_types, key_words, accessors, every=True, inherited=inherited)
        if (owner, name) in decided
    ]
    data = source.encode("utf-8")
    spans = [
        (mock_stubs._with_leading_comments(method, data), method.end_byte, mock_stubs.Removal(DEFAULT_TEST, name))
        for _, name, method, delete in found
        if delete
    ]
    kept = [
        (method.start_byte, mock_stubs.Removal(DEFAULT_TEST_KEPT, f"{owner}.{name}"))
        for owner, name, method, delete in found
        if not delete
    ]
    result = source
    if spans:
        root = mock_stubs._PROFILES["csharp"].parse(source, "csharp")
        for start, end, removal in sorted(spans, key=lambda s: s[0], reverse=True):
            result = unused._delete_method(result, unused.Candidate(removal.text, start, end, removal.kind, removal.text))
        if mock_stubs._parse_errors(mock_stubs._PROFILES["csharp"].parse(result, "csharp")) > mock_stubs._parse_errors(root):
            # Every one is then left for the customer's CI to judge.
            result = source
            kept += [(start, mock_stubs.Removal(DEFAULT_TEST_KEPT, removal.text)) for start, _, removal in spans]
            spans = []
    rows = [(start, r) for start, _, r in spans] + kept
    return result, [r for _, r in sorted(rows, key=lambda row: row[0])]


def _only_into_the_subject(scope: Node, name: str, data: bytes, subjects: frozenset[str], run: re.Pattern[str] | None) -> bool:
    """Whether every use of the double ``name`` in ``scope`` (bar its own
    declaration) is an argument (``f`` or ``f.Object``) of ``new Subject(…)``
    or of a call of a member that runs the read: never handed to anything
    else, configured or verified."""
    for node in _walk(scope):
        if node.type != "identifier" or _text(node, data) != name:
            continue
        parent = node.parent
        if parent is not None and parent.type == "variable_declarator" and parent.child_by_field_name("name") == node:
            continue  # its declaration
        value = node
        if parent is not None and parent.type == "member_access_expression" and parent.child_by_field_name("expression") == node:
            member = parent.child_by_field_name("name")
            if member is None or _text(member, data) != "Object":
                return False  # configured or verified: `f.IsEnabled(…)`, `f.Received()`
            value = parent
        if not _argument_of_subject(value, data, subjects, run):
            return False
    return True


def _argument_of_subject(value: Node, data: bytes, subjects: frozenset[str], run: re.Pattern[str] | None) -> bool:
    argument = value.parent
    arguments = argument.parent if argument is not None else None
    call = arguments.parent if arguments is not None else None
    if argument is None or argument.type != "argument" or arguments is None or arguments.type != "argument_list" or call is None:
        return False
    if call.type == "object_creation_expression":
        made = call.child_by_field_name("type")
        return made is not None and re.sub(r"<.*", "", _text(made, data)).rsplit(".", 1)[-1] in subjects
    if call.type == "invocation_expression":
        function = call.child_by_field_name("function")
        if function is not None and function.type == "member_access_expression":
            member = function.child_by_field_name("name")
            return member is not None and run is not None and run.fullmatch(_text(member, data)) is not None
    return False


def _provably_red(method: Node, data: bytes, provable: dict[str, tuple[str, str, int]], subjects: frozenset[str]) -> bool:
    """Whether ``method`` asserts, with ``Assert.Equal(L, x)``, ``Assert.True(x)``
    or ``Assert.False(x)``, that ``x`` -- a call of a :func:`_provable_branches`
    member (``await`` allowed) or a local holding one, with no member access
    on it -- is the value the read's removed (``false``) branch returns and
    the kept branch does not. Then the test fails once the kept branch is
    all there is."""
    if not provable:
        return False

    assigned = {
        _text(left, data)
        for n in _walk(method)
        if n.type in ("assignment_expression", "postfix_unary_expression", "prefix_unary_expression")
        and (left := (n.child_by_field_name("left") if n.type == "assignment_expression" else (n.named_children[0] if n.named_children else None))) is not None
        and left.type == "identifier"
    } | {_text(n, data) for n in _walk(method) if n.type == "argument" and re.match(rb"\s*(?:ref|out)\b", n.text or b"") for n in n.named_children[-1:]}

    def built(node: Node | None) -> bool:
        """A `new Subject(…)`, as the expression itself."""
        while node is not None and node.type == "parenthesized_expression" and node.named_children:
            node = node.named_children[0]
        if node is None or node.type != "object_creation_expression":
            return False
        made = node.child_by_field_name("type")
        return made is not None and re.sub(r"<.*", "", _text(made, data)).rsplit(".", 1)[-1] in subjects

    instances: set[str] = set()
    declared: dict[str, Node | None] = {}
    for declarator in _walk(method):
        if declarator.type == "variable_declarator" and (name := declarator.child_by_field_name("name")) is not None:
            declared[_text(name, data)] = next((c for c in declarator.named_children if c != name), None)
    for local, value in declared.items():
        if local not in assigned and built(value):
            instances.add(local)

    def call_of(node: Node | None) -> str | None:
        """The literal-decided member ``node`` calls on the subject instance
        the double went into, with its declaration's argument count."""
        while node is not None and node.type in ("await_expression", "parenthesized_expression") and node.named_children:
            node = node.named_children[-1]
        if node is None or node.type != "invocation_expression":
            return None
        function = node.child_by_field_name("function")
        if function is None or function.type != "member_access_expression":
            return None
        member = function.child_by_field_name("name")
        label = _text(member, data) if member is not None else ""
        if label not in provable:
            return None
        receiver = function.child_by_field_name("expression")
        if not (built(receiver) or (receiver is not None and receiver.type == "identifier" and _text(receiver, data) in instances)):
            return None  # another object's member of that name
        arguments = node.child_by_field_name("arguments")
        count = len([a for a in (arguments.named_children if arguments is not None else []) if a.type == "argument"])
        return label if count == provable[label][2] else None

    held: dict[str, str] = {}
    for local, value in declared.items():
        label = call_of(value)
        if label is not None and local not in assigned:
            held[local] = label
    for call in _walk(method):
        if call.type != "invocation_expression":
            continue
        function = call.child_by_field_name("function")
        what = "".join(_text(function, data).split()) if function is not None else ""
        if what not in ("Assert.Equal", "Assert.True", "Assert.False"):
            continue
        arguments = call.child_by_field_name("arguments")
        items = [a.named_children[-1] for a in (arguments.named_children if arguments is not None else []) if a.type == "argument" and a.named_children]
        if what == "Assert.Equal":
            if len(items) != 2:
                continue
            expected, actual = _literal(items[0], data), items[1]
        else:
            if len(items) != 1:
                continue
            expected, actual = ("true" if what == "Assert.True" else "false"), items[0]
        if expected is None:
            continue
        label = call_of(actual)
        if label is None and actual.type == "identifier":
            label = held.get(_text(actual, data))
        if label is None:
            continue
        removed, kept, _ = provable[label]
        if _value(expected) == _value(removed) and _value(expected) != _value(kept):
            return True
    return False


def _eligible(
    source: str,
    subjects: frozenset[str],
    double_types: frozenset[str],
    key_words: frozenset[str],
    accessors: tuple[str, ...],
    every: bool = False,
    members: frozenset[str] = frozenset({CONSTRUCTION}),
    inherited: str = "",
    provable: dict[str, tuple[str, str, int]] | None = None,
    known_types: frozenset[str] | None = None,
) -> list[tuple[str, str, Node, bool]]:
    """``(class, test, method node, may go)`` of each test of ``source``
    relying on a loose double's default; with ``every``, of each test at all.

    ``may go`` holds only for a test that is provably red once the kept
    branch is all there is: its class has a test stubbing the key's kept
    value (``true``), every base of the class is a type the checkout declares
    (``known_types``), the double goes only into the subject
    (:func:`_only_into_the_subject`), and it asserts the removed branch's
    literal (:func:`_provably_red`, ``provable``). ``inherited`` is the text of the files
declaring the test classes' bases, where a shared double may be declared."""
    subject = _words(subjects)
    if subject is None or not subject.search(source):
        return []
    doubled = _words(double_types)
    sut = re.compile(r"\bSutProvider\s*<\s*(?:[\w.]+\.)?(?:" + "|".join(re.escape(s) for s in sorted(subjects)) + r")\s*>")
    loose = (
        re.compile(
            r"(?:Substitute\s*\.\s*For(?:PartsOf)?|Mock\s*\.\s*Of|A\s*\.\s*Fake|new\s+Mock|GetDependency|GetRequiredService|GetService)"
            r"\s*<\s*(?:[\w.]+\.)?(?:" + "|".join(re.escape(t) for t in sorted(double_types)) + r")\s*>"
        )
        if doubled is not None
        else None
    )
    key = _words(key_words)
    callee = "|".join(re.escape(a) for a in sorted(accessors, key=len, reverse=True))
    any_key = (
        re.compile(
            rf"(?<![\w$])(?:{callee})\s*\(\s*(?:Arg\s*\.\s*(?:Compat\s*\.\s*)?Any\s*<|It\s*\.\s*IsAny\s*<|A\s*<\s*string\s*>\s*\.\s*(?:_|Ignored)\b)"
            rf"|(?<![\w$])(?:{callee})\s*\([^;]*?\)\s*\.\s*ReturnsForAnyArgs\b"
        )
        if callee
        else None
    )
    run = _words(m for m in members if m != CONSTRUCTION)
    built = CONSTRUCTION in members
    data = source.encode("utf-8")
    root = mock_stubs._PROFILES["csharp"].parse(source, "csharp")
    found: list[tuple[str, str, Node, bool]] = []
    kept_stub = re.compile(
        r"\.\s*Returns(?:Async|ForAnyArgs)?\s*\(\s*(?:(?:Value)?Task\s*\.\s*FromResult\s*(?:<\s*bool\s*>)?\s*\(\s*)?true\b"
    )
    for owner in _walk(root):
        if owner.type not in _TYPES:
            continue
        body = owner.child_by_field_name("body")
        if body is None:
            continue
        tests = [(m, n) for m in body.named_children if (n := _test_name(m, data))]
        if not tests:
            continue
        own_name = owner.child_by_field_name("name")
        owner_name = _text(own_name, data) if own_name is not None else ""
        if every:
            found += [(owner_name, name, method, False) for method, name in tests]
            continue
        # A test of the class stubs the key's kept value: a statement of its
        # own body naming the key and returning `true`.
        both = key is not None and any(
            key.search(statement) and kept_stub.search(statement)
            for method, _ in tests
            for statement in _text(method, data).split(";")
        )
        # The class outside its test methods: fields, constructor, helpers.
        rest = data[owner.start_byte : owner.end_byte]
        for method, _ in sorted(tests, key=lambda t: t[0].start_byte, reverse=True):
            rest = rest[: method.start_byte - owner.start_byte] + rest[method.end_byte - owner.start_byte :]
        shared = rest.decode("utf-8", "replace")
        bases = next((c for c in owner.named_children if c.type == "base_list"), None)
        # What the class runs besides its tests, its bases' files included.
        outer = inherited if bases is not None else ""
        whole = _text(owner, data) + outer
        if any_key is not None and any_key.search(whole):
            continue  # a double answering the read for every key
        if re.search(r"\bSetReturnsDefault\b|MockBehavior\s*\.\s*Strict\b", whole):
            continue  # a changed default, or a double whose read throws
        if key is not None and key.search(shared + outer):
            continue  # a stub of the key outside a test's own body
        # A base this cannot read may do any of that: list, never delete.
        readable = bases is None or known_types is None or all(
            re.sub(r"<.*", "", _text(b, data)).rsplit(".", 1)[-1].strip() in known_types
            for b in bases.named_children
            if b.type != "comment"
        )
        shared_double = loose is not None and (
            loose.search(shared) is not None or (bases is not None and loose.search(inherited) is not None)
        )
        # The doubles the class holds: fields built loose, here or in a base.
        held_doubles = (
            {m.group(1) for m in re.finditer(rf"\b([A-Za-z_]\w*)\s*=\s*(?:new\s*\(\s*\)\s*;|{loose.pattern})", shared + (inherited if bases is not None else ""))}
            if loose is not None
            else set()
        )
        shared_subject = subject.search(shared) is not None
        helpers = {
            _text(n, data): _text(m, data)
            for m in body.named_children
            if m.type == "method_declaration" and not _test_name(m, data) and (n := m.child_by_field_name("name")) is not None
        }
        def self_contained(method: Node, own: str) -> bool:
            """The test's doubles go only into the subject, and it builds them
            or takes the class's own; a `SutProvider`'s are never configured."""
            if re.search(r"\bGetDependency\s*<", own):
                return False
            names = set(held_doubles)
            if loose is not None:
                names |= {m.group(1) for m in re.finditer(rf"\b([A-Za-z_]\w*)\s*=\s*(?:{loose.pattern})", own)}
            if any(not _only_into_the_subject(method, n, data, subjects, run) for n in names):
                return False
            # And the class's own members (not its other tests) use a held
            # double only that way too.
            if any(
                not _only_into_the_subject(member, n, data, subjects, run)
                for member in body.named_children
                if not _test_name(member, data)
                for n in held_doubles
                if n in shared
            ):
                return False
            # A double built in place must be built straight into the subject.
            for created in _walk(method):
                if created.type in ("invocation_expression", "object_creation_expression") and loose is not None and loose.fullmatch(
                    re.sub(r"\s*\(.*", "", _text(created, data), flags=re.S).replace("new ", "new ", 1)
                ):
                    holder = created.parent
                    if holder is not None and holder.type == "variable_declarator":
                        continue  # a named double, judged above
                    if not _argument_of_subject(created, data, subjects, run):
                        return False
            return True

        for method, name in tests:
            own = _text(method, data)
            if key is not None and key.search(own):
                continue  # the stub pass decides it
            # What the test runs: its body and the class's helpers it calls.
            ran = own + "".join(text for helper, text in helpers.items() if re.search(rf"(?<![\w.]){re.escape(helper)}\s*[(<]", own))
            has_double = shared_double or (loose is not None and loose.search(ran) is not None) or bool(sut.search(ran))
            names_subject = shared_subject or subject.search(ran) is not None
            # It reaches the read: calls a member that runs it, or builds a
            # subject whose construction does.
            reaches = (run is not None and re.search(rf"\.\s*(?:{run.pattern})", ran) is not None) or built
            if has_double and names_subject and reaches:
                found.append((
                    owner_name, name, method,
                    both and readable and self_contained(method, own) and _provably_red(method, data, provable or {}, subjects),
                ))
    return found


def _base_classes_text(source: str, repo_dir: str, depth: int = 3) -> str:
    """The declarations, and only those, of the base classes of the types
    ``source`` declares, read from the checkout's files, ``depth`` levels up:
    what a test class runs besides its own text (fields, a constructor)."""
    from flag_cleanup import cs_stub_receivers

    index = cs_stub_receivers._type_index(repo_dir)
    wanted = {
        cs_stub_receivers._simple(b)
        for m in cs_stub_receivers._TYPE_HEAD.finditer(source)
        for b in cs_stub_receivers._split_bases(m.group(2) or "")
    }
    seen: set[str] = set()
    texts: list[str] = []
    for _ in range(depth):
        wanted -= seen
        if not wanted:
            break
        seen |= wanted
        found: set[str] = set()
        for path in sorted({p for name in wanted for p, _ in index.get(name, ())}):
            try:
                text = Path(path).read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            data = text.encode("utf-8")
            for node in _walk(mock_stubs._PROFILES["csharp"].parse(text, "csharp")):
                name = node.child_by_field_name("name") if node.type in _TYPES else None
                if name is not None and _text(name, data) in wanted:
                    texts.append(_text(node, data))
                    found |= {
                        cs_stub_receivers._simple(b)
                        for m in cs_stub_receivers._TYPE_HEAD.finditer(_text(node, data))
                        for b in cs_stub_receivers._split_bases(m.group(2) or "")
                    }
        wanted = found
    return "\n".join(texts)


def apply(
    stub_pass: mock_stubs.Prepass,
    repo_dir: str,
    paths: list[str],
    flag_key: str,
    accessors: tuple[str, ...],
    key_texts: dict[str, frozenset[str]],
    earlier: Iterable[mock_stubs.Prepass] = (),
) -> None:
    """Delete, in every C# file of the checkout, the tests relying on a loose
    double's default for this flag, recording each edit in ``stub_pass`` so the
    run keeps or undoes it with the other test-double passes."""
    from flag_cleanup import cs_stub_receivers, git_ops

    root = source_index.checkout_root(repo_dir)
    texts: dict[str, str] = {}
    names: set[str] = set()
    for file in source_index.files(root, (".cs",), with_ignored=False):
        try:
            text = mock_stubs._read_exact(str(file.path))
        except (OSError, UnicodeDecodeError):
            continue
        texts[os.path.abspath(str(file.path))] = text
        names |= mock_stubs.cs_key_names(text, flag_key)
    spellings: dict[str, frozenset[str]] = {}
    for path in paths:
        resolved = os.path.abspath(path)
        if resolved in texts:
            spellings[resolved] = frozenset({f'"{flag_key}"', *key_texts.get(path, frozenset())})
    subjects, receivers, members, whole, provable = reading_classes(texts, spellings, accessors)
    if not subjects:
        return
    declared = cs_stub_receivers.declaring_types(root, tuple(accessors)) if accessors else frozenset()
    double_types = frozenset(declared | receivers)
    # Every spelling of the key a file may use, owners unchecked: a test class
    # naming one anywhere is left to the stub pass, or left alone.
    key_words = frozenset({flag_key, *names})
    # The customer's text of each file an earlier pass edited: the first pass
    # to edit it holds it.
    originals: dict[str, str] = {}
    for earlier_pass in earlier:
        for path, text in earlier_pass.originals.items():
            originals.setdefault(path, text)
    subject_word = _words(subjects)
    known_types = frozenset(cs_stub_receivers._type_index(root))
    for path, text in sorted(texts.items()):
        inherited = ""
        if subject_word is not None and subject_word.search(text) and re.search(r"\bclass\s+\w+[^{;]*:", text):
            inherited = _base_classes_text(text, root)
        result, removed = plan(
            text, subjects, double_types, key_words, accessors, originals.get(path), members, whole, inherited,
            provable, known_types,
        )
        if not removed:
            continue
        if result == text:
            # Only tests left for the customer's CI to judge: rows, no edit.
            stub_pass.removals[path] = removed
            continue
        git_ops.before_writing([path])
        stub_pass.spelled[path] = path
        stub_pass.originals[path] = text
        stub_pass.removals[path] = removed
        stub_pass.edited[path] = result
        mock_stubs._write_exact(path, result)
