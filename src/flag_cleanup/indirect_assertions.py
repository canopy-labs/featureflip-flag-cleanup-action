"""Find an assertion the fold decided that :mod:`flag_cleanup.failing_assertions`
does not read: an RSpec one with a failure message, one of a ``subject`` or a
``let`` that is the flag's read, Swift Testing's ``#require``, and a
``withKnownIssue`` the fold left with less to record (it fails its test when no
issue is).

None of them refuses a flag. A test is deleted (:func:`remove`) only in the one
plain shape :func:`_plain` spells out, where the file itself proves that the test
now fails; any other that contradicts the kept value is listed for the customer
to run (:func:`rows`). One that passes on the kept value is no finding, nor is
one in a skipped test. A ``let`` or ``subject`` is never deleted on its own, only
with a group the deletion leaves without a test.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field

from tree_sitter import Node

from flag_cleanup import failing_assertions
from flag_cleanup import removed_state_tests as tests

#: The ``bindings`` kind of a row naming a test for the customer to run: its
#: line, a newline, the assertion, a newline, and what may have changed.
TEST_TO_RUN = "test to run"

#: What can leave a test before its assertion, by word.
_LEAVES = {
    "ruby": re.compile(r"\b(?:return|next|break|redo|retry|throw|raise|fail|exit|abort|skip\w*|pending\w*)\b"),
    "swift": re.compile(r"\b(?:return|throw|guard|break|continue|fatalError|exit|cancel|\w*[sS]kip\w*)\b|^\s*#(?:if|else|end)", re.M),
}
_WORD = re.compile(r"[A-Za-z_]\w*[?!]?")


@dataclass(eq=False)
class _Group:
    """An RSpec group, or a Swift type or function, around an assertion."""

    parent: _Group | None
    path: tuple[str, ...]
    members: frozenset[int] = frozenset()  # what it holds directly
    names: dict[str, Node] = field(default_factory=dict)  # its `let`s and `subject`s
    hooks: list[Node] = field(default_factory=list)  # what runs before each example
    #: Whether every example in it runs, once, and whether nothing in it can
    #: define a name from elsewhere: each with the groups around it.
    runs: bool = True
    closed: bool = True


@dataclass(eq=False)
class _Site:
    """An assertion of one of the forms, wherever it stands."""

    node: Node
    group: _Group | None
    test: Node | None
    path: tuple[str, ...]  # what it is paired with the customer's file by
    text: str = ""  # Ruby: normalised, with `expect(<name>)` for its short forms


@dataclass
class _File:
    sites: list[_Site] = field(default_factory=list)
    #: Each `let`/`subject`, by the groups around it and its name.
    definitions: dict[tuple[str, ...], list[Node]] = field(default_factory=dict)
    #: Names a method, a stub or a matcher of the file defines.
    defined: set[str] = field(default_factory=set)
    leaving: set[str] = field(default_factory=set)  # Swift functions that can leave a test


@dataclass(frozen=True)
class Finding:
    node: Node
    test: Node | None
    text: str
    note: str  # what may have changed
    certain: bool
    quoted: tuple[str, ...] = ()  # what shows the test was about the flag


def findings(before: str, after: str, language: str, flag_key: str = "") -> list[Finding]:
    """Each such assertion the run made contradict the kept value, in source
    order; ``certain`` when its test is one to delete."""
    if before == after or language not in _FORMS or not _FORMS[language][0].search(after):
        return []
    old, new = tests._parse(before, language), tests._parse(after, language)
    if old.has_error or new.has_error:
        return []
    return _FORMS[language][1](_read(old, before, language), _read(new, after, language), flag_key)


def rows(path: str, before: str, after: str, language: str) -> list[tuple[str, str, str]]:
    """One row per test (or per assertion outside one)."""
    found: dict[int, Finding] = {}
    for f in findings(before, after, language):
        found.setdefault((f.test or f.node).id, f)
    return [(path, TEST_TO_RUN, f"{f.node.start_point[0] + 1}\n{f.text}\n{f.note}") for f in found.values()]


def _norm(node: Node) -> str:
    return " ".join(node.text.decode("utf-8").split())


def _head(node: Node, data: bytes) -> str:
    """The line ``node`` starts on, from there."""
    end = data.find(b"\n", node.start_byte, node.end_byte)
    return data[node.start_byte : end if end >= 0 else node.end_byte].decode("utf-8")


def _pairs(old: list, new: list, path) -> dict[int, object]:
    """Each of ``new`` with its counterpart in ``old``: the same place among as
    many of the same ``path``."""
    olds: dict = {}
    news: dict = {}
    for items, by in ((old, olds), (new, news)):
        for item in items:
            by.setdefault(path(item), []).append(item)
    return {id(n): o for key, group in news.items() if len(olds.get(key, ())) == len(group) for n, o in zip(group, olds[key])}


def _read(root: Node, source: str, language: str) -> _File:
    """One pass over the file: its groups, their definitions, its assertions."""
    # Not `root.text`: the root starts at the first token.
    file, data = _File(), source.encode("utf-8")
    visit = _visit_ruby if language == "ruby" else _visit_swift
    stack: list = [(root, None, None)]
    while stack:
        node, group, test = stack.pop()
        within = visit(file, data, node, group, test)
        if within is not None:
            stack.extend((child, *within) for child in reversed(node.named_children))
    return file


# --- the plain shape ----------------------------------------------------------


def _plain(statement: Node, test: Node | None, file: _File, language: str) -> bool:
    """Whether ``statement`` always runs in ``test``: written directly in its
    body, with no ``rescue`` and nothing before it that can leave the test."""
    holder = tests._test_of(statement, language) if test is not None else None
    if holder is None or holder.id != test.id:
        return False
    body = statement.parent.named_children
    if any(c.type in ("rescue", "ensure", "else") for c in body):
        return False
    for earlier in body:
        if earlier.id == statement.id:
            return True
        text = earlier.text.decode("utf-8")
        if earlier.type != "comment" and (_LEAVES[language].search(text) or file.leaving & set(_WORD.findall(text))):
            return False
    return False


def remove(before: str, after: str, language: str, flag_key: str | None) -> tests.Outcome | None:
    """``after`` without each test a certain finding is in, and the groups that
    leaves without a test, or ``None``. A test whose deletion would empty the
    file or its type, or leave a helper unused, stays (and is listed)."""
    found = [f for f in findings(before, after, language, flag_key or "") if f.certain]
    if not found:
        return None
    root, data = tests._parse(after, language), after.encode("utf-8")
    # The nodes of this parse, by where they are.
    wanted = {(f.test.start_byte, f.test.end_byte): f.test for f in found}
    doomed = _emptied(list(wanted.values()), language)
    doomed = _unshared(root, doomed, [f.text for f in found], language)
    doomed = [d for d in doomed if _alone(d, data) and not (language == "ruby" and tests._defines_constant(d))]
    gone = [t for t in wanted.values() if tests._inside(t, doomed)]
    content = tests._delete(after, doomed, language) if gone else None
    if content is None or tests._parse(content, language).has_error:
        return None
    helpers = tests._helpers(root, language)
    failing: dict[int, dict[str, None]] = {}
    ids: dict[int, set[int]] = {}
    for f in found:
        failing.setdefault(f.test.id, {}).update(dict.fromkeys(filter(None, f.quoted)))
        ids.setdefault(f.test.id, set()).add(f.node.id)
    titles, mixed = [], []
    for test in gone:
        title = tests._title(test, language, doomed)
        if tests._asserts_only(test, ids[test.id], language, helpers, data):
            titles.append(title)
        else:
            mixed.append((title, tuple(failing[test.id])))
    names = tuple(n for t in gone if (n := tests._test_name(t, language)))
    return tests.Outcome(content, tuple(titles), names, tuple(mixed))


def _alone(node: Node, data: bytes) -> bool:
    """Whether ``node`` shares its lines with nothing."""
    start = data.rfind(b"\n", 0, node.start_byte) + 1
    end = data.find(b"\n", node.end_byte)
    return not data[start : node.start_byte].strip() and not data[node.end_byte : end if end >= 0 else None].strip()


def _emptied(doomed: list[Node], language: str) -> list[Node]:
    """``doomed`` with each RSpec group it leaves without an example in place of
    what it held; without a test that would empty the file, its type, or a
    group that holds something else."""
    pending: dict[int, tuple[Node, list[Node]]] = {}
    for node in doomed:
        holder = tests._group_of(node) if language == "ruby" else node.parent
        pending.setdefault(holder.id, (holder, []))[1].append(node)
    kept: list[Node] = []
    while pending:
        # Innermost first: a nested group starts after the one around it.
        holder, held = pending.pop(max(pending, key=lambda i: pending[i][0].start_byte))
        if language != "ruby":
            kept += held if tests._holds_tests(holder, held, language) else []
            continue
        remainder = tests._group_remainder(holder, held)
        outer = tests._group_of(holder)
        if remainder == "examples":
            kept += held
        elif remainder == "helpers" and outer is not None:
            pending.setdefault(outer.id, (outer, []))[1].append(holder)
    return kept


def _unshared(root: Node, doomed: list[Node], exempt: list[str], language: str) -> list[Node]:
    """``doomed`` without what alone names a helper of the file (or, in Swift,
    has a name the file spells again). A name counts wherever it is written."""
    helpers = tests._helpers(root, language)
    words = lambda node: Counter(_WORD.findall(node.text.decode("utf-8")))  # noqa: E731
    spelled = words(root)
    left = Counter(spelled)
    names = set(helpers)
    defined = Counter()
    for name, nodes in helpers.items():
        defined[name] = len(nodes)
        left[name] -= sum(words(n)[name] for n in nodes)
    # What the assertions themselves read is a literal now: harmless unread.
    names -= {w for text in exempt for w in _WORD.findall(text)} if language == "ruby" else set()
    kept = []
    for node in sorted(doomed, key=lambda n: n.start_byte):
        inside = words(node)
        own = {n: [d for d in helpers[n] if tests._inside(d, [node])] for n in inside.keys() & names}
        used = {n: inside[n] - sum(words(d)[n] for d in ds) for n, ds in own.items()}
        name = tests._test_name(node, language)
        if name and spelled[name] > 1 or any(
            u and left[n] - u <= 0 and defined[n] - len(own[n]) > 0 for n, u in used.items()
        ):
            continue
        for n, u in used.items():
            left[n] -= u
            defined[n] -= len(own[n])
        kept.append(node)
    return kept


# --- RSpec ---------------------------------------------------------------------

_RB_GROUPS = tests._RB_GROUPS | tests._RB_SHARED
#: What a group may hold and still define no name but its `let`s.
_RB_CLOSED = (
    tests._RB_NAMED | tests._RB_HOOKS | tests._RB_TESTS | tests._RB_GROUPS | tests._RB_SKIPS
    | {"its", "it_behaves_like", "it_should_behave_like", "shared_examples", "shared_examples_for"}
)
#: Hooks that run before an example, `let!` and `subject!` among them.
_RB_EARLY = frozenset({"before", "background", "prepend_before", "append_before", "setup", "let!", "subject!"})
#: What RSpec itself lets a hook or a test call.
_RB_DSL = re.compile(
    r"expect|is_expected|allow|allow_any_instance_of|receive|receive_messages|((instance|class|object)_)?(double|spy)"
    r"|stub_const|described_class|be|be_\w+|eq|eql|equal|anything|any_args|lambda|proc"
)
#: Calls whose symbol or string arguments name what they define.
_RB_DEFINES = re.compile(r"receive\w*|define\w*|alias\w*|stub\w*|matcher|attr_\w+")
_RB_ASSERTION = re.compile(rb"(?:is_expected|expect|should|should_not|assert\w*|refute\w*)\b|\w+\s*\.\s*should")
#: The short forms, written out.
_RB_SHORT = [
    (re.compile(r"^is_expected\b"), "expect(subject)"),
    (re.compile(r"^should_not\b"), "expect(subject).not_to"),
    (re.compile(r"^should\b"), "expect(subject).to"),
    (re.compile(r"^(\w+)\s*\.\s*should_not\b"), r"expect(\1).not_to"),
    (re.compile(r"^(\w+)\s*\.\s*should\b"), r"expect(\1).to"),
    (re.compile(r"\b(?:eql|equal)(?=[ (])"), "eq"),
]
#: Where a failure message starts: any argument after the one compared with.
_RB_MESSAGE = re.compile(r"(?<=[\w)])\s*,(?! *(?:true|false|nil)\b)")
_RB_OPENS = re.compile(r"^(?:assert|refute)\w*\s*\(|\.\s*(?:to|not_to|to_not)\s*\(")
#: A bare name: no receiver, symbol, key, string or call with arguments.
_RB_NAME = re.compile(r"""(?<![\w.:@$"'])[a-z_]\w*(?![\w?!:"'])""")


def _visit_ruby(file: _File, data: bytes, node: Node, group: _Group | None, test: Node | None):
    if node.type in ("method", "singleton_method", "alias"):
        name = node.child_by_field_name("name")
        file.defined.add(name.text.decode("utf-8").removeprefix(":"))
        # A helper: what it asserts is no test's own.
        return group, test
    if node.type != "call":
        return group, test
    method = node.child_by_field_name("method")
    word = method.text.decode("utf-8") if method is not None else ""
    if _RB_DEFINES.fullmatch(word) and (arguments := node.child_by_field_name("arguments")) is not None:
        file.defined |= {
            n.text.decode("utf-8").strip(":\"'") for n in tests._walk(arguments)
            if n.type in ("simple_symbol", "string", "hash_key_symbol")
        }
    call, block = tests._call_name(node), node.child_by_field_name("block")
    if block is not None and call in _RB_GROUPS:
        return (None if _skipped(node) else (_ruby_group(file, data, node, group, call), None))
    if block is not None and (call in tests._RB_TESTS or call in tests._RB_SKIPS):
        return None if call in tests._RB_SKIPS or _skipped(node) else (group, node)
    if call == "its":
        return None
    if _RB_ASSERTION.match(data, node.start_byte, node.end_byte):
        text = _norm(node)
        for short, written in _RB_SHORT:
            text = short.sub(written, text)
        path = (*(group.path if group else ()), _head(test, data) if test is not None else "")
        file.sites.append(_Site(node, group, test, path, text))
    return group, test


def _named(definition: Node) -> set[str]:
    """Every name a ``let``/``subject`` answers to."""
    arguments = definition.child_by_field_name("arguments")
    first = arguments.named_children[0] if arguments is not None and arguments.named_children else None
    names = {first.text.decode("utf-8").strip(":\"'")} if first is not None else set()
    return names | {"subject"} if tests._call_name(definition).startswith("subject") else names


def _ruby_group(file: _File, data: bytes, node: Node, parent: _Group | None, call: str) -> _Group:
    children = _body(node)
    group = _Group(parent, (*(parent.path if parent else ()), _head(node, data)), frozenset(c.id for c in children))
    group.runs = (
        call not in tests._RB_SHARED
        and (parent.runs and node.id in parent.members if parent else node.parent.type == "program")
        and _untagged(node)
        and not any(tests._call_name(c) == "around" for c in children)
    )
    group.closed = (
        (parent is None or parent.closed)
        and all(c.type == "method" or tests._call_name(c) in _RB_CLOSED for c in children)
    )
    for child in children:
        if tests._call_name(child) in _RB_EARLY:
            group.hooks.append(child)
        if tests._call_name(child) in tests._RB_NAMED and child.child_by_field_name("block") is not None:
            for name in _named(child):
                group.names[name] = child
                file.definitions.setdefault((*group.path, name), []).append(child)
    return group


def _untagged(call: Node) -> bool:
    """Whether a group or a test carries no metadata, which may include a
    context defined elsewhere."""
    arguments = call.child_by_field_name("arguments")
    return arguments is None or all(c.type in ("string", "constant", "scope_resolution") for c in arguments.named_children)


def _skipped(call: Node) -> bool:
    """Whether a test or a group is skipped or pending whatever happens."""
    if tests._call_name(call).startswith("x"):
        return True
    arguments = call.child_by_field_name("arguments")
    for tag in arguments.named_children if arguments is not None else ():
        key, value = tag.child_by_field_name("key"), tag.child_by_field_name("value")
        if tag.type == "simple_symbol" and tag.text[1:].decode("utf-8") in tests._RB_SKIPS or (
            key is not None and value is not None and key.text.decode("utf-8").strip(":") in tests._RB_SKIPS
            and value.type in ("true", "string")
        ):
            return True
    return _skips_first(call) or any(
        _skips_first(c) for c in _body(call) if tests._call_name(c) in tests._RB_HOOKS
    )


def _body(call: Node) -> list[Node]:
    block = call.child_by_field_name("block")
    body = block.child_by_field_name("body") if block is not None else None
    return [c for c in body.named_children if c.type != "comment"] if body is not None else []


def _skips_first(call: Node) -> bool:
    """Whether its block says ``skip``/``pending`` as a statement of its own."""
    return tests._call_name(call) not in _RB_GROUPS and any(
        c.type == "identifier" and c.text.decode("utf-8") in tests._RB_SKIPS
        or tests._call_name(c) in tests._RB_SKIPS and c.child_by_field_name("block") is None
        for c in _body(call)
    )


def _ruby(old: _File, new: _File, flag_key: str) -> list[Finding]:
    definitions = _pairs(
        [(p, d) for p, ds in old.definitions.items() for d in ds],
        paired := [(p, d) for p, ds in new.definitions.items() for d in ds],
        lambda item: item[0],
    )
    # Only a literal the run wrote: one the customer had says nothing of the flag.
    theirs = Counter((p, _norm(d)) for p, ds in old.definitions.items() for d in ds)
    written: dict[int, Node | None] = {}
    for item in paired:
        place, now = item
        was = definitions.get(id(item), (None, None))[1]
        if _value(now) in ("true", "false") and (_norm(was) != _norm(now) if was is not None else not theirs[place, _norm(now)]):
            written[now.id] = was
    were, twins = Counter((s.path, s.text) for s in old.sites), _pairs(old.sites, new.sites, lambda s: s.path)
    found = []
    for site in new.sites:
        match = _fails(site.text)
        if match is not None:
            # The literal stands in it: only a form with a message is this module's.
            if _RB_MESSAGE.search(site.text) is None or were[site.path, site.text] or not site.text.startswith("expect"):
                continue
            twin = twins.get(id(site))
            sure = twin is not None and _exact_read(_subject(twin.node), flag_key)
            found.append(_finding(site, new, sure, match, "the flag's value in it is now fixed", twin and _norm(twin.node)))
            continue
        finding = _of_a_name(site, new, written, flag_key)
        if finding is not None:
            found.append(finding)
    return found


def _finding(site: _Site, file: _File, sure: bool, match: re.Match, note: str, *quoted: str | None) -> Finding:
    matcher = set(_WORD.findall(match.group(0)))
    sure = (
        sure and site.group is not None and site.group.runs and site.group.closed and site.test is not None
        and site.test.id in site.group.members
        and _untagged(site.test)
        and not any("nil" in word for word in matcher) and not matcher & file.defined
        and _plain(site.node, site.test, file, "ruby")
        and _reached(site, file)
    )
    return Finding(site.node, site.test, _norm(site.node), note, sure, quoted)


def _reached(site: _Site, file: _File) -> bool:
    """Whether every name called before the assertion, by a hook or by the
    test, is a local, RSpec's own or a ``let`` whose block is as harmless: any
    other helper may skip the test."""
    pending, group = [], site.group
    while group is not None:
        pending += group.hooks
        group = group.parent
    pending += [n for n in site.node.parent.named_children if n.end_byte <= site.node.start_byte]
    seen: set[int] = set()
    while pending:
        node = pending.pop()
        if node.id in seen:
            continue
        seen.add(node.id)
        node = node.child_by_field_name("block") or node if tests._call_name(node) in _RB_EARLY | tests._RB_NAMED else node
        text = node.text.decode("utf-8")
        if _LEAVES["ruby"].search(text):
            return False
        bound = set(re.findall(r"\b([a-z_]\w*)\s*(?:,[^\n=]*)?=(?![=~>])", text)) | {
            name for names in re.findall(r"\|([^|\n]*)\|", text) for name in _WORD.findall(names)
        }
        for called in tests._walk(node):
            if called.type != "identifier" or (parent := called.parent).type == "call" and (
                parent.child_by_field_name("method") == called
                and (receiver := parent.child_by_field_name("receiver")) is not None and receiver.type != "self"
            ):
                continue
            name, group = called.text.decode("utf-8"), site.group
            if name in bound or _RB_DSL.fullmatch(name) and name not in file.defined:
                continue
            while group is not None and name not in group.names:
                group = group.parent
            if group is None:
                return False
            pending.append(group.names[name])
    return True


def _fails(text: str) -> re.Match | None:
    """``text``, without a failure message, as an assertion that can only fail."""
    message = _RB_MESSAGE.search(text)
    if message is not None:
        text = text[: message.start()] + (")" if _RB_OPENS.search(text) else "")
    match = failing_assertions._COMPILED["ruby"].match(text)
    return match if match is not None and match.end() == len(text) else None


def _of_a_name(site: _Site, file: _File, written: dict[int, Node | None], flag_key: str) -> Finding | None:
    """The finding of an assertion naming a ``let``/``subject`` the fold made a
    literal: the innermost definition, as RSpec looks it up."""
    for word in _RB_NAME.finditer(site.text):
        name, group, inherits = word.group(0), site.group, False
        while group is not None:
            definition = group.names.get(name)
            if definition is not None:
                if not any(n.type == "super" for n in tests._walk(definition)):
                    break
                inherits = True
            group = group.parent
        if group is not None:
            break
    else:
        return None
    if definition.id not in written or _local(site, name):
        return None
    value = _value(definition)
    flipped = "true" if value == "false" else "false"
    with_value = lambda v: _fails(site.text[: word.start()] + v + site.text[word.end() :])  # noqa: E731
    match = with_value(value) or (with_value(flipped) if inherits else None)
    if match is None:
        return None
    was, names = written[definition.id], _named(definition)
    sure = (
        not inherits and was is not None and _exact_read(_sole(was), flag_key, negated=True)
        and site.test is not None and not names & file.defined and not _mentions(site, names)
    )
    return _finding(site, file, sure, match, f"`{name}` may now always be `{value}`", was and _norm(was), _norm(site.node))


def _local(site: _Site, name: str) -> bool:
    """Whether a local or a parameter takes the name before the assertion."""
    scope = site.node
    while scope.parent is not None and scope.type != "method" and (site.test is None or scope.id != site.test.id):
        if tests._call_name(scope) in _RB_GROUPS:
            return False
        scope = scope.parent
    text = scope.text[: site.node.start_byte - scope.start_byte].decode("utf-8")
    assigned = rf"(?<![\w.:@$])(?<!def ){name}\s*(?:,[^\n=]*)?=(?![=~>])"
    parameter = rf"\|[^|\n]*\b{name}\b[^|\n]*\||\A\s*def [^\n]*[(, ]{name}\b"
    return re.search(f"{assigned}|{parameter}", text) is not None


def _mentions(site: _Site, names: set[str]) -> bool:
    """Whether the test spells one of ``names`` other than to assert it."""
    text = site.test.child_by_field_name("block").text.decode("utf-8")
    word = rf"(?:{'|'.join(map(re.escape, names))})"
    own = " ".join(site.node.text.decode("utf-8").split())
    text = re.sub(rf"\bexpect\s*\(\s*{word}\s*\)|\b{word}\s*\.\s*should|\bis_expected\b", "", " ".join(text.split()).replace(own, ""))
    return re.search(rf"\b{word}\b", text) is not None


def _sole(definition: Node) -> Node | None:
    body = _body(definition)
    return body[0] if len(body) == 1 else None


def _value(definition: Node) -> str:
    value = _sole(definition)
    return value.type if value is not None else ""


def _subject(statement: Node) -> Node | None:
    """What ``expect(…)`` at the start of ``statement`` is given."""
    while (receiver := statement.child_by_field_name("receiver")) is not None:
        statement = receiver
    arguments = statement.child_by_field_name("arguments")
    return arguments.named_children[0] if arguments is not None and len(arguments.named_children) == 1 else None


def _exact_read(value: Node | None, flag_key: str, negated: bool = False) -> bool:
    """Whether ``value`` is the flag's read (or its negation), nothing more: a
    call given the key itself."""
    if value is not None and negated and value.type == "unary" and value.children[0].type in ("!", "not"):
        value = value.child_by_field_name("operand")
    arguments = value.child_by_field_name("arguments") if value is not None and value.type == "call" else None
    return arguments is not None and any(
        a.type in ("simple_symbol", "string") and tests._spells_key(a, "ruby", flag_key) for a in arguments.named_children
    )


# --- Swift Testing --------------------------------------------------------------

#: A test attribute that neither skips the test nor gives it arguments.
_SWIFT_PLAIN_TEST = re.compile(r'@Test(?:\s*\(\s*(?:"[^"\\]*"|\.(?:tags|bug|timeLimit)\([^()]*\)|\.serialized|\s|,)*\))?')
_SWIFT_DISABLED = re.compile(r"\.disabled\b(?!\s*\(\s*if\b)")


def _attributes(declaration: Node) -> str:
    return " ".join(c.text.decode("utf-8") for c in declaration.children if c.type == "modifiers")


def _visit_swift(file: _File, data: bytes, node: Node, group: _Group | None, test: Node | None):
    if node.type.endswith("_declaration") and (name := node.child_by_field_name("name")) is not None:
        if _SWIFT_DISABLED.search(_attributes(node)):
            return None
        function = node.type == "function_declaration"
        if function and _LEAVES["swift"].search(node.text.decode("utf-8")):
            file.leaving.add(name.text.decode("utf-8"))
        group = _Group(group, (*(group.path if group else ()), name.text.decode("utf-8")))
        return group, node if function and tests._is_swift_test(node) else test
    known = node.type == "call_expression" and node.named_children[0].text == b"withKnownIssue"
    if known or node.type == "macro_invocation" and node.named_children[0].text == b"require":
        path = (*(group.path if group else ()), "withKnownIssue" if known else "#require")
        file.sites.append(_Site(node, group, test, path, "withKnownIssue" if known else _norm(node)))
        # What is in it is its own business: an issue in it is the known one.
        return None if known else (group, test)
    return group, test


def _swift(old: _File, new: _File, flag_key: str) -> list[Finding]:
    twins, were = _pairs(old.sites, new.sites, lambda s: s.path), Counter((s.path, _norm(s.node)) for s in old.sites)
    found = []
    for site in new.sites:
        twin, known = twins.get(id(site)), site.text == "withKnownIssue"
        if were[site.path, _norm(site.node)]:
            continue
        if known:
            verdict = _known_issue(site.node, twin.node if twin is not None else None)
            note = "the known issue may no longer occur"
            quoted = tuple(_norm(e) for e in _expectations(twin.node)) if twin is not None else ()
        else:
            verdict = None
            if failing_assertions._COMPILED["swift"].fullmatch(site.text.replace("#require", "#expect", 1)):
                verdict = twin is not None and tests._states_the_flag(_expect(twin.node), _expect(site.node), "swift", flag_key)
            note, quoted = "the flag's value in it is now fixed", (twin and _norm(twin.node),)
        if verdict is None:
            continue
        statement = site.node
        while statement.parent is not None and statement.parent.type in ("try_expression", "await_expression"):
            statement = statement.parent
        sure = (
            verdict and site.test is not None and not tests._kept_regardless(site.test, "swift")
            and _SWIFT_PLAIN_TEST.fullmatch(_attributes(site.test).strip()) is not None
            and _plain(statement, site.test, new, "swift")
        )
        found.append(Finding(statement, site.test, site.text, note, sure, quoted))
    return found


def _closure(call: Node) -> Node | None:
    """The body closure: the first, trailing or not."""
    return next((n for n in tests._walk(call) if n.type == "lambda_literal"), None)


def _expectations(call: Node) -> list[Node]:
    closure = _closure(call)
    return [
        n for n in (tests._walk(closure) if closure is not None else ())
        if n.type == "macro_invocation" and n.named_children[0].text in (b"expect", b"require")
        and re.fullmatch(rb"#\w+\s*\(\s*true\s*\)", n.text) is None
    ]


def _known_issue(call: Node, was: Node | None) -> bool | None:
    """Whether nothing at all is left in it to record an issue; ``None`` when
    it lost nothing, or fails no test without one."""
    closure = _closure(call)
    arguments = call.text[: closure.start_byte - call.start_byte] if closure is not None else b""
    if closure is None or re.search(rb"\bisIntermittent\s*:\s*true\b", arguments):
        return None
    if was is not None and len(_expectations(was)) <= len(_expectations(call)):
        return None
    left = [c for c in closure.named_children if c.type != "comment"]
    after = call.text[closure.end_byte - call.start_byte :]
    return was is not None and not left and b"isIntermittent" not in arguments and re.search(rb"\bwhen\s*:", after) is None


def _expect(macro: Node) -> Node:
    """A ``#require`` parsed as the ``#expect`` of the same arguments."""
    return tests._parse(macro.text.decode("utf-8").replace("#require", "#expect", 1), "swift").named_children[0]


#: Per language, what a file must spell to be read, and what reads it.
_FORMS = {
    "ruby": (re.compile(r"\b(?:subject|let!?|expect)\b"), _ruby),
    "swift": (re.compile(r"#require\b|\bwithKnownIssue\b"), _swift),
}
