"""What a test's title says of a flag the test itself sets no value for.

Nothing but the title ties such a test to the removed branch, so it is deleted
on two conditions (:func:`verdict`):

- a phrase saying this flag is in the removed state ends its clause: the key,
  "flag" or another such noun or none, "is", ``=``, ``:`` or nothing, the state,
  and then the end of the title, a punctuation mark, an arrow, or "and …", "for
  …", "in …", "on the …" or "by default". So "``k`` disabled button has a
  tooltip" and "``k`` is off screen" are none. After "when ``k`` is off" the
  clause may go on;
- the title without that phrase holds none of the words of :data:`_TAKES_BACK`
  and no word for the kept state.

Any other title that puts the key near the removed state NAMES its test, which
is kept. A group goes only if, besides, no title inside it speaks of a state
(:data:`_STATE_WORD`).

These are lists of words, so a title can be misread. That is why every deleted
test is listed. A form this gets wrong should be named rather than get a
pattern of its own.
"""

from __future__ import annotations

import re
from bisect import bisect_left
from dataclasses import dataclass
from functools import lru_cache

from tree_sitter import Node

from flag_cleanup import ts_tests
from flag_cleanup.ts_syntax import _walk
from flag_cleanup.ts_tests import _STATES, DELETE, NAME, _text

_NOUN = r"(?:(?:feature[\s-]+)?flag|feature|toggle|gate)"
#: Verbs that only say what state something is in.
_BEING = (
    r"(?:is|are|was|were|be|being|been|gets?|got|has|stays?|remains?|still|turned|switched|toggled"
    r"|(?:defaults?|set)\s+to|set|currently)"
)
_LINK = r"(?:when|if|with|while|now|it['\u2019]?s)"
_GAP = r"[\s\"'`(\[{,:=>]+"
#: Where a clause ends after its last word.
_ENDS = (
    r"(?=[\"'`]?(?:\s*(?:$|[-=]>|\u2192|[,:;()\[\]}\u2013\u2014]|\.(?:\s|$))|\s+-\s"
    r"|\s+(?:and|for|in|by\s+default|on\s+(?:an?|the|this|each)\s+\w+)\b))"
)
#: Words that turn a condition round, or say that it holds in both states.
_TAKES_BACK = re.compile(
    r"\b(?:unless|except|but|neither|nor|until|before|after|both|same|still|also|regardless|irrespective|whether"
    r"|either|instead|than|no\s+difference|doesn['\u2019]?t\s+matter|even|always"
    r"|(?<!-)only\b(?!-).*\b(?:when|if|for|with|while)"
    r"|unchanged|unaffected|identical|no\s+effect|nothing\s+changes|not\s+change|although|though|despite|ignores?"
    r"|overrides?|prevents?|wins\s+over|beats|nobody|acts?\s+like|behaves?\s+as\s+if|needs?|sends|reports)\b"
    r"|(?<![\w-])only\W*$",
    re.IGNORECASE,
)
#: "Turns ``k`` off" is an action, no condition.
_ACTS = re.compile(
    rf"\b(?:turn(?:s|ed|ing)?|switch(?:es|ed|ing)?|toggle[sd]|navigates\s+to)\W+(?:the\W+)?(?:{_NOUN}\W+)?$",
    re.IGNORECASE,
)
#: A condition that leads its clause, "when the", in front of the key: what it
#: conditions may follow the state without a comma.
_LEADS = rf"\b(?:when|if|with|given|while)\s+(?:the\s+)?(?:{_NOUN}\s+)?[\"'`(\[{{]*"
_LED = r"(?!-)(?!\W+(?:screen|the|top)\b)"
#: ... but not after a bare "on", a preposition in "with ``k`` on mobile".
_BARE_ON = re.compile(r"[\s\"'`]+on", re.IGNORECASE)
_AT_END = re.compile(_ENDS, re.IGNORECASE)
_NOT = r"(?:\b(?:not|never|no\s+longer|without|cannot)\b|n['\u2019]t\b|!(?=[\w\"'`(=]))"
#: The end of a title's text in front of a condition a "not" turns round ("not
#: only when the"). In "does not show it when" it is about what is expected.
_NEGATED = re.compile(
    rf"{_NOT}(?:\W+(?:only|just|always|necessarily|or|not|when|whenever|if|while|with|for|in|case|the|our|{_NOUN}))*"
    r"[\W_]*$"
    # "!k is off", "(not the one when k is off)", "doesn't care if", "no matter
    # if", "no longer checks if".
    r"|![\"'`(]*$|[(\[][^)\]]*\bnot\b[^)\]]*$"
    r"|(?:\b(?:cares?|matters?|regardless)|\bno\s+longer\s+\w+\s+if)\b"
    rf"(?:\W+(?:about|of|if|when|that|the|our|{_NOUN}))*\W*$",
    re.IGNORECASE,
)
#: "Even when the", in front of the condition: the test holds in both states.
_EVEN = re.compile(rf"\beven\W+(?:(?:when|whenever|if|while|with|though|the|our|{_NOUN})\W+)*$", re.IGNORECASE)
#: "The tab of ``k`` is off": the key only says whose it is.
_OF = re.compile(r"\w\W+(?:of|for|behind|under|from|by|in|via)\W+$", re.IGNORECASE)
#: Any word on a state, for a title inside a group. "On the button" is none.
_STATE_WORD = re.compile(
    r"\bon\b(?!\s+(?:the|an?|this|each)\b)|\b(?:off|enabled|disabled|active|inactive|live|true|false|flags?|toggles?"
    r"|features?|gates?|states?|either\s+way)\b",
    re.IGNORECASE,
)
#: "The flag", as good as its key in a group whose title names it.
_THE_FLAG = re.compile(r"\b(?:the\s+|this\s+)?(?:feature\s+)?(?:flag|toggle|feature|gate)\b", re.IGNORECASE)
#: Test and group callees looked for only inside a group.
_MORE_TESTS = frozenset({"specify", "xspecify"})
_GROUPS = frozenset({"describe", "fdescribe", "xdescribe", "context", "xcontext", "suite"})
#: What a group may call with a string and a function that declares no test.
_HOOKS = frozenset({
    "beforeEach", "afterEach", "beforeAll", "afterAll", "before", "after", "setup", "teardown", "vi", "jest",
})
_FUNCTIONS = frozenset({"arrow_function", "function_expression", "function"})
#: What a table or a template fills in.
_HOLE = r"(?:%[a-z#]|\$[\w{])"
_ESCAPED = re.compile(r"\\(['\"`])")


@dataclass(frozen=True)
class _Words:
    """What the titles of one flag are read by."""

    key: re.Pattern[str]
    said: re.Pattern[str]
    ended: re.Pattern[str]
    near: re.Pattern[str]
    #: The kept state, of anything.
    kept: re.Pattern[str]
    #: A hole where the state stands.
    hole: re.Pattern[str]


@lru_cache(maxsize=64)
def _words(flag_key: str, untreated: str) -> _Words:
    removed = rf"(?:{_STATES[untreated]})"
    longer = rf"[.:/](?!(?:{_STATES['true']}|{_STATES['false']})\b)\w"
    # Whole, after a prefix ending in `.`, `/` or `:` (`featureFlags.k`) or none,
    # with `.enabled` or its like, and not the beginning of a longer key (`k.beta`).
    key = (
        rf"(?<![\w-])(?:\w[\w-]*[.:/]+)*{re.escape(flag_key)}(?![\w-])"
        rf"(?:\.(?:enabled|isEnabled|value)(?![\w-])|(?!{longer}))"
    )
    between = (
        rf"[\"'`]?(?:\s+{_NOUN}\b)?(?:{_GAP}{_LINK}\b)?(?:{_GAP}{_BEING}\b){{0,3}}(?:{_GAP}{_LINK}\b)?{_GAP}"
        rf"(?:{_NOUN}\b(?:{_GAP}{_BEING}\b)?{_GAP})?"
    )
    said = rf"(?P<key>{key})(?P<state>{between}{removed}\b(?!-))"
    # "On" is a state after a verb of being or at the end of its clause, and a
    # preposition elsewhere ("clicks on the button").
    joined = r"\s*/|\s+(?:and|or|but|when|if|while|then|even)\b"
    kept = {
        "false": rf"\b(?:enabled|true)\b|\b(?:{_BEING}|forced|{re.escape(flag_key)})\W+on\b(?!-)"
        rf"|(?<![\w-])on\b(?!-)(?:{_ENDS}|(?={joined}))|(?:[-=]>|\u2192|\b(?:then|to|or|and|but))\s*on\b(?!-)",
        "true": r"\b(?:off|disabled|false|not\s+enabled)\b",
    }[untreated]
    opposite = r"(?:on|enabled|true)" if untreated == "false" else r"(?:off|disabled|false)"
    parts = {
        "key": key,
        "said": said,
        "ended": rf"(?P<lead>{_LEADS})?{said}(?:{_ENDS}|(?(lead){_LED}|(?!)))",
        "near": rf"{key}(?:\W+\w+){{0,2}}?\W+{removed}\b|\b{removed}\W+{key}"
        rf"|{key}\W+(?:\w+\W+){{0,2}}?(?:not|never|\w*n['\u2019]t)\W+{opposite}\b",
        "kept": kept,
        "hole": rf"(?:{key}(?:\W+{_NOUN}\b)?|\b(?:{_BEING}|when|if|with|{_NOUN})|[=:])[\W]*?{_HOLE}|^\W*{_HOLE}\w*\W*$",
    }
    return _Words(**{name: re.compile(part, re.IGNORECASE) for name, part in parts.items()})


def verdict(title: str, flag_key: str, untreated: str) -> str | None:
    """:data:`~flag_cleanup.ts_tests.DELETE` for a title that says this flag is
    in the removed state and nothing against it, :data:`~flag_cleanup.ts_tests.NAME`
    for one that may mean that, and ``None`` for any other, and for "even when
    ``k`` is off"."""
    if ts_tests.is_identifier(title):
        return ts_tests.title_verdict(title, *ts_tests.title_patterns(flag_key, untreated, generic=False))
    title = _ESCAPED.sub(r"\1", title)
    words = _words(flag_key, untreated)
    spelled = words.key.search(title)
    if spelled is None:
        return None
    if any(_EVEN.search(title[: match.start()]) for match in words.key.finditer(title)):
        return None
    for match in words.ended.finditer(title):
        before = title[: match.start("key")]
        verb = re.search(rf"\b{_BEING}\b", match["state"], re.IGNORECASE)
        whose = verb or re.fullmatch(r"\s+(?:disabled|enabled)", match["state"], re.IGNORECASE)
        if _BARE_ON.fullmatch(match["state"]) and not _AT_END.match(title, match.end("state")):
            continue
        if not verb and _ACTS.search(before):
            continue
        if _NEGATED.search(before) or whose and _OF.search(before):
            continue
        rest = f"{before} {title[match.end('state'):]}"
        if not _TAKES_BACK.search(rest) and not words.kept.search(rest):
            return DELETE
    return NAME if words.said.search(title) or words.near.search(title) else None


@dataclass(frozen=True)
class Test:
    """A call that declares a test or a group."""

    node: Node
    callee: str
    #: The title, or the source text of what works it out.
    title: str
    #: Whether ``title`` is one string that stands for one test.
    plain: bool
    #: The source text of the table of ``it.each``.
    rows: str = ""
    #: Whether ``title`` is source text.
    computed: bool = False
    #: Whether it is judged on its own title, not only inside a group.
    judged: bool = True


def _root_name(callee: Node, data: bytes) -> str:
    """``it`` of ``it.runIf(x)`` and ``it.only.each(rows)``, or ``""``."""
    node: Node | None = callee
    while node is not None and node.type in ("member_expression", "call_expression"):
        node = node.child_by_field_name("object" if node.type == "member_expression" else "function")
    return _text(node, data) if node is not None and node.type == "identifier" else ""


def _declares(callee: Node, data: bytes) -> bool:
    """Whether a call of ``callee`` declares a test or group that is read only
    inside a group: ``specify``, ``context``, ``it.runIf(x)``."""
    name = _root_name(callee, data)
    if callee.type == "call_expression":
        return name in ts_tests._TEST_CALLEES or name in _MORE_TESTS or name in _GROUPS
    return name in _MORE_TESTS or name in _GROUPS


def _is_group(callee: Node, data: bytes) -> bool:
    return _root_name(callee, data) in _GROUPS or re.search(r"\.describe\b", _text(callee, data)) is not None


def tests_of(root: Node, data: bytes) -> list[Test]:
    """Every test and group of the file, in source order."""
    found = []
    for node in _walk(root):
        if node.type != "call_expression":
            continue
        callee, arguments = node.child_by_field_name("function"), node.child_by_field_name("arguments")
        if callee is None or arguments is None or arguments.type != "arguments":
            continue
        each = ts_tests._is_parametrised_callee(callee, data)
        given = [c for c in arguments.named_children if c.type != "comment"]
        judged = each or ts_tests._is_test_callee(callee, data)
        if not given or not judged and not _declares(callee, data):
            continue
        title = ts_tests._literal_text(given[0], data)
        if title is None and len(given) < 2:
            continue
        rows = callee.child_by_field_name("arguments") if callee.type == "call_expression" else None
        found.append(Test(
            node, _text(callee, data), _text(given[0], data) if title is None else title,
            title is not None and rows is None, "" if rows is None else _text(rows, data), title is None, judged,
        ))
    return sorted(found, key=lambda test: test.node.start_byte)


def computed_title_nodes(root: Node, data: bytes) -> set[int]:
    """The ids of the strings and templates that make up a title worked out at
    run time, and none inside what it fills in (``${read('k')}``), and of the
    titles only a group's reading knows for titles."""
    found: set[int] = set()
    for test in tests_of(root, data):
        if not test.computed and test.judged:
            continue
        given = [c for c in test.node.child_by_field_name("arguments").named_children if c.type != "comment"]
        parts = [given[0]]
        while parts:
            part = parts.pop()
            if part.type in ("string", "template_string"):
                found.add(part.id)
            elif part.type in ("binary_expression", "parenthesized_expression"):
                parts += part.named_children
    return found


class Titles:
    """The tests of one file, by where they stand."""

    def __init__(self, root: Node, data: bytes, flag_key: str, untreated: str) -> None:
        self.tests = tests_of(root, data)
        self.starts = [test.node.start_byte for test in self.tests]
        self.flag_key, self.untreated = flag_key, untreated
        self.root, self.data = root, data
        self._values: dict[str, str] | None = None

    def inside(self, node: Node) -> list[Test]:
        at = bisect_left(self.starts, node.start_byte)
        found = []
        for test in self.tests[at:]:
            if test.node.start_byte >= node.end_byte:
                break
            if test.node != node:
                found.append(test)
        return found

    def verdict(self, test: Test) -> str | None:
        """:func:`verdict`, and for a title filled in at run time never more
        than :data:`~flag_cleanup.ts_tests.NAME`; one with the state itself
        filled in may be about this one too."""
        said = verdict(test.title, self.flag_key, self.untreated)
        if test.plain:
            return DELETE if said == DELETE and self._goes(test.node) else said and NAME
        words = _words(self.flag_key, self.untreated)
        return NAME if said or words.key.search(test.title) and words.hole.search(test.title) else None

    def _goes(self, node: Node) -> bool:
        """Whether nothing inside ``node`` speaks against deleting it on its
        own title: no title there speaks of a state other than the removed one
        of this flag, and a group declares no test under a name the run does
        not know."""
        return not any(self._speaks(test) for test in self.inside(node)) and not self._unknown(node)

    def _speaks(self, test: Test) -> bool:
        """Whether ``test``, inside a group, may be about some state, unless
        its title plainly says this flag is in the removed one."""
        title = _ESCAPED.sub(r"\1", test.title)
        for text in {title, ts_tests.as_prose(title)}:
            if not _STATE_WORD.search(text) and not _TAKES_BACK.search(text):
                continue
            named = text if _words(self.flag_key, self.untreated).key.search(text) else _THE_FLAG.sub(
                lambda _match: self.flag_key, text, count=1
            )
            if not test.plain or verdict(named, self.flag_key, self.untreated) != DELETE:
                return True
        if test.plain:
            return False
        kept = r"on|enabled|true|active|live" if self.untreated == "false" else r"off|disabled|false|inactive"
        filled = " ".join([test.rows, *self._filling(test)])
        return (
            _words(self.flag_key, self.untreated).hole.search(title) is not None
            or re.search(rf"\b(?:{kept})\b", filled, re.IGNORECASE) is not None
        )

    def _filling(self, test: Test) -> list[str]:
        """The source text a title's holes may be filled from: what each loop
        around the test runs over, and the value of each name used."""
        found, node = [test.title, test.rows], test.node.parent
        while node is not None:
            if node.type == "for_in_statement":
                found.append(_text(node.child_by_field_name("right"), self.data))
            elif node.type == "for_statement":
                found.append(_text(node, self.data)[: node.child_by_field_name("body").start_byte - node.start_byte])
            elif node.type == "call_expression":
                callee = node.child_by_field_name("function")
                if callee is not None and callee.type == "member_expression":
                    found.append(_text(callee.child_by_field_name("object"), self.data))
            node = node.parent
        if self._values is None:
            self._values = {}
            for declared in _walk(self.root):
                if declared.type == "variable_declarator" and (value := declared.child_by_field_name("value")):
                    if value.type not in _FUNCTIONS:
                        name = _text(declared.child_by_field_name("name"), self.data)
                        self._values[name] = f"{self._values.get(name, '')} {_text(value, self.data)}"
        for name in set(re.findall(r"[A-Za-z_$][\w$]*", " ".join(found))):
            found.append(self._values.get(name, ""))
        return found

    def _unknown(self, group: Node) -> bool:
        """Whether the group calls something with a string and a function that
        is no test, group or hook the run knows (``authTest('…', () => …)``).
        A test's or a hook's own body is not looked into."""
        stack = [group]
        while stack:
            node = stack.pop()
            if node.type != "call_expression" or node == group:
                if node == group and not _is_group(node.child_by_field_name("function"), self.data):
                    return False
                stack += node.named_children
                continue
            callee, arguments = node.child_by_field_name("function"), node.child_by_field_name("arguments")
            given = [] if arguments is None else [c for c in arguments.named_children if c.type != "comment"]
            if callee is not None and _is_group(callee, self.data):
                stack += node.named_children
                continue
            name = "" if callee is None else _root_name(callee, self.data)
            if name in _HOOKS or name in ts_tests._TEST_CALLEES or name in _MORE_TESTS:
                continue
            titled = given and given[0].type in ("string", "template_string", "binary_expression")
            if titled and any(c.type in _FUNCTIONS for c in given[1:]):
                return True
            stack += node.named_children
        return False

    def listed(self, node: Node) -> tuple[str, ...]:
        """Each test that goes with the group ``node``, by the titles that lead
        to it; one whose title is worked out by its line and source text."""
        found: list[str] = []
        path: list[Test] = []
        tests = self.inside(node)
        for at, test in enumerate(tests):
            while path and path[-1].node.end_byte <= test.node.start_byte:
                path.pop()
            following = tests[at + 1] if at + 1 < len(tests) else None
            if following is not None and following.node.start_byte < test.node.end_byte:
                path.append(test)
                continue
            found.append(" > ".join(_label(step) for step in [*path, test]))
        return tuple(found)


def _label(test: Test) -> str:
    return f"line {test.node.start_point[0] + 1}: {test.title}" if test.computed else test.title


#: What a deleted group's row in the report says after its title; its tests'
#: rows follow it.
_GROUP = re.compile(r" \(a group of (\d+) tests?\)$")


def rows_of(title: str, inside: tuple[str, ...]) -> list[str]:
    """The report's rows for a deleted test, or a group and its tests."""
    if not inside:
        return [title]
    count = len(inside)
    return [f"{title} (a group of {count} test{'' if count == 1 else 's'})", *(f"{title} > {test}" for test in inside)]


def title_of(row: str) -> str:
    """The title a row of :func:`rows_of` starts with."""
    return _GROUP.sub("", row)


def group_size(title: str) -> int:
    """How many tests' rows follow the row ``title``; 0 for a test's own."""
    match = _GROUP.search(title)
    return int(match[1]) if match else 0


def count_of(rows: tuple[tuple[str, str], ...]) -> int:
    """How many tests ``rows`` stand for. A group is none of its own."""
    return sum(max(1, len(inside)) for _path, _title, inside in grouped(rows))


def grouped(rows: tuple[tuple[str, str], ...]) -> list[tuple[str, str, list[str]]]:
    """``(path, row, rows of its tests)`` for each deleted group and test, the
    groups first."""
    found: list[tuple[str, str, list[str]]] = []
    left = 0
    for path, title in rows:
        if left:
            left -= 1
            found[-1][2].append(title)
            continue
        left = group_size(title)
        found.append((path, title, []))
    return sorted(found, key=lambda row: not row[2])
