"""TypeScript and JavaScript flag reads that are handed a callback.

``flags.isEnabled("key", (on) => show(on))`` answers through the function it is
given. Folded like any other read, the call goes and the callback never runs:
both of its arms are lost, and ``new Promise((resolve) => flags.isEnabled("key",
resolve))`` never settles. So a read the run removed refuses the flag when it
was handed a function, unless that function is proven to receive no answer.

The question is asked of the FINISHED rewrite, not of each rule: whatever
folded the read (a seed rule, a key constant, a wrapper, a member accessor),
the call is in the customer's text and gone from the result (:func:`gone`).

What an argument is comes from one place, :mod:`flag_cleanup.ts_refers`, which
follows a name by scope to what it stands for (:func:`_kind`):

- ``FUNCTION``: a function;
- ``CARRIES``: an object holding one where a callback goes (``{ onResult }``,
  ``{ hooks: { next } }``);
- ``HOLDS``: an object or class holding a function somewhere else
  (``{ id, hasRole() {} }``), as an evaluation context often does;
- ``PLAIN``: certainly neither;
- ``ASSUMED``: not known, but named or built as an evaluation context is
  (``user``, ``buildContext(user)``);
- ``UNKNOWN``: anything else.

``FUNCTION`` and ``CARRIES`` always refuse. Where the read's own value is DISCARDED, an
argument is the only way the answer can leave, so ``HOLDS`` and ``UNKNOWN``
refuse too, and an ``ASSUMED`` one is named in the pull request.

Harmless, because the function never gets the answer:

- a parameter that a declaration this run resolves exactly never mentions;
- the fallback of ``unleash-client``'s ``isEnabled(name, context, fallback)``,
  which is given the name and the context.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field

from tree_sitter import Node

from flag_cleanup import (
    cross_file_keys,
    cross_file_ts,
    inert_calls,
    source_index,
    ts_async_reads,
    ts_new,
    ts_refers,
    ts_scope,
)
from flag_cleanup.ts_refers import FUNCTIONS, WRAPPED, Checkout, File, Term, arguments

_LITERALS = frozenset(
    {"string", "number", "true", "false", "null", "undefined", "regex", "template_string", "binary_expression",
     "unary_expression", "update_expression", "enum_declaration", "property_identifier"}
)
#: redux-saga's effects that call their first argument with the ones after it.
_EFFECTS = frozenset({"call", "fork", "spawn", "select"})

PLAIN, ASSUMED, HOLDS, UNKNOWN, CARRIES, FUNCTION = range(6)

#: An object's member that is given an answer, by its name.
_CALLBACK_KEY = re.compile(
    r"on[A-Z]\w*|(?:\w*(?:[cC]allback|[hH]andler|[lL]istener|[oO]bserver)s?)|cbs?|next|success|error|done|resolve|reject|then|complete"
)
#: A type, declared where it cannot be read, that names a function.
_FUNCTION_TYPE = re.compile(r"Function|VoidFunction|Dispatch|\w*(?:Callback|Handler|Listener|Fn|Func)")
_PLAIN_TYPES = frozenset({"string", "number", "boolean", "bigint", "symbol", "null", "undefined", "void", "never"})
#: The last word of a name an evaluation context, or the id one is built from, has.
_CONTEXT_WORDS = frozenset(
    {"user", "ctx", "context", "attributes", "traits", "id", "tenant", "account", "org", "organization", "customer",
     "team", "member", "project", "group", "groups", "workspace"}
)
_WORDS = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+")
#: A first word that makes the name an action (``notifyUser``), so a function's.
_VERBS = frozenset(
    "accept add apply ask assign attach authenticate authorize ban bind can cancel change clear close delete detach did "
    "disable dispatch do edit emit enable expect greet handle has hide identify import init insert invite invoke is "
    "login logout merge modify move notify on patch persist pick pop print publish push put receive refresh register "
    "reject remove render replace reset return run save send set should show sign stop submit subscribe switch sync "
    "toggle transform unregister unset update upsert validate verify wait warn watch will write".split()
)
#: Verbs that name what they give back: a call of one builds the context, the bare name is a function.
_BUILDS = frozenset(
    "as build compute create derive evaluate extract fetch find from generate get load make new parse prepare read "
    "require resolve to use with".split()
)
#: Verbs that are nouns before an id (``postId``, ``buildId``).
_NOUNS = frozenset("block build check log mark open order post process record report request select start store track".split())
_ENVIRONMENT = re.compile(r"(?:process|import\.meta)\.env\.\w+")
#: Types of a component, whose argument is what its parameter is given.
_COMPONENTS = frozenset({"FC", "VFC", "FunctionComponent", "SFC"})
_LOG_METHODS = frozenset({"log", "debug", "info", "warn", "warning", "trace", "fatal"})
#: Functions that give back a function around the one they are handed.
_WRAPS_FUNCTION = frozenset({"bind", "useCallback", "once", "debounce", "throttle", "memoize", "partial", "curry", "promisify"})
#: What JavaScript itself has that holds no function, and what holds only what it is handed.
_INERT_CLASSES = frozenset(
    {"Date", "URL", "URLSearchParams", "RegExp", "Error", "TypeError", "RangeError", "SyntaxError", "ReferenceError",
     "EvalError", "URIError", "ArrayBuffer", "DataView", "Int8Array", "Uint8Array", "Uint8ClampedArray", "Int16Array",
     "Uint16Array", "Int32Array", "Uint32Array", "Float32Array", "Float64Array", "BigInt64Array", "BigUint64Array"}
)
_COLLECTIONS = frozenset({"Map", "Set", "Array", "WeakMap", "WeakSet"})
_MAKES_FUNCTION = frozenset({"jest.fn", "vi.fn", "sinon.stub", "sinon.spy", "sinon.fake"})


@dataclass(frozen=True)
class Gone:
    """The reads one file's rewrite removed from code that still runs."""

    file: File
    checkout: Checkout
    after: Node
    names: Mapping[str, int | str]
    reads: tuple[Node, ...]
    #: The result's calls by spelling, and those whose spelling changed.
    kept: Mapping[str, int]
    changed: Mapping[tuple[str, str], int] = field(default_factory=dict)

    @property
    def path(self) -> str:
        return self.file.path

    @property
    def root(self) -> Node:
        return self.file.root

    def lost(self, reads: Iterable[Node]) -> Iterator[Node]:
        """Those of ``reads`` the result no longer holds. Of several calls
        spelled alike some may be left: every one not accounted for is gone.
        One whose text changed around it (another read inside it folded) is
        still the same call of the same key."""
        kept, changed = Counter(self.kept), Counter(self.changed)
        for call in reads:
            spelling, loose = _spelling(call), _loose(call, self.names)
            if kept[spelling] > 0:
                kept[spelling] -= 1
            elif changed[loose] > 0:
                changed[loose] -= 1
            else:
                yield call


def gone(
    path: str, before: str, after: str, flag_key: str, names: Mapping[str, int | str], treatment: bool,
    checkout: Checkout, negated: frozenset[str] = frozenset(),
) -> Gone | None:
    """The reads through ``names`` (each with its key's position) that may read
    ``flag_key`` and that ``after`` may have lost. One in code the fold deletes
    anyway is left out, since it did not run with the flag served: a branch
    closed by another read of the flag, or a test that went."""
    if not any(name in before for name in names):
        return None
    file = checkout.file(path)
    if file is None:
        return None
    calls = list(_calls(file, names))
    reads = [c for c in calls if _may_read(c, file, checkout, names, flag_key)]
    if not reads:
        return None
    result = File(path, ts_scope.parse(after, path), checkout.repo_dir)
    kept = Counter(_spelling(c) for c in _calls(result, names))
    known = Counter(_spelling(c) for c in calls)
    changed = Counter(_loose(c, names) for c in _calls(result, names) if not known[_spelling(c)])
    by_id = {c.id for c in reads}

    def folded(call: Node) -> bool | None:
        # Only a read that is gone decides what runs: one left standing does
        # not, nor one that is there with something inside it rewritten.
        if call.id not in by_id or kept[_spelling(call)] or changed[_loose(call, names)]:
            return None
        return treatment != (_name(call.child_by_field_name("function")) in negated)

    dead = _dead(file, folded)
    titles = {t for c in cross_file_keys.walk(result.root) if (t := _test_title(c)) is not None}
    live = tuple(c for c in reads if not any(b <= c.start_byte and c.end_byte <= e for b, e in dead) and not _in_deleted_test(c, titles))
    return Gone(file, checkout, result.root, names, live, kept, changed) if live else None


def _dead(file: File, folded: Callable[[Node], bool | None]) -> list[tuple[int, int]]:
    """The opposite arm of each ``if``, ternary, ``&&`` or ``||`` whose whole
    condition is a folded read, or ``!`` of one. Nothing else is taken for
    code that never ran: not what follows an early ``return``, and not a
    condition on a local holding the read, which something may write."""
    dead: list[tuple[int, int]] = []
    for node in cross_file_keys.walk(file.root):
        if node.type in ("if_statement", "ternary_expression"):
            holds = _decided(node.child_by_field_name("condition"), folded)
            arm = None if holds is None else node.child_by_field_name("alternative" if holds else "consequence")
        elif node.type == "binary_expression":
            holds = _decided(node.child_by_field_name("left"), folded)
            cuts = {True: "||", False: "&&"}.get(holds)
            arm = node.child_by_field_name("right") if ts_scope.text(node.child_by_field_name("operator")) == cuts else None
        else:
            continue
        if arm is not None:
            dead.append((arm.start_byte, arm.end_byte))
    return dead


def _inner(node: Node) -> Node | None:
    """The first thing written in ``node`` that is no comment."""
    return next((c for c in node.named_children if c.type != "comment"), None)


def _decided(condition: Node | None, folded: Callable[[Node], bool | None]) -> bool | None:
    """What the condition always is, when all of it is a folded read or ``!`` of one."""
    node, negated = condition, False
    while node is not None:
        if node.type == "parenthesized_expression":
            node = _inner(node)
        elif node.type == "unary_expression" and not negated and ts_scope.text(node.child_by_field_name("operator")) == "!":
            node, negated = _inner(node), True
        else:
            break
    held = folded(node) if node is not None and node.type == "call_expression" else None
    return None if held is None else held != negated


def _test_title(node: Node) -> str | None:
    """The spelled title of an ``it("…", …)``, ``test``, or ``describe`` call."""
    if node.type != "call_expression":
        return None
    callee = node.child_by_field_name("function")
    while callee is not None and callee.type in ("member_expression", "call_expression"):
        callee = callee.child_by_field_name("object" if callee.type == "member_expression" else "function")
    first = next(iter(arguments(node)), None)
    if callee is None or ts_scope.text(callee) not in ("it", "test", "describe"):
        return None
    return ts_scope.text(first) if first is not None and first.type in ("string", "template_string") else None


def _in_deleted_test(call: Node, titles: set[str]) -> bool:
    node = call.parent
    while node is not None:
        title = _test_title(node)
        if title is not None and title not in titles:
            return True
        node = node.parent
    return False


def reason(found: Gone) -> str | None:
    """Why the rewrite refuses: a read that is gone was handed a function."""
    judged = {}
    for call in found.reads:
        why = _callback(call, found)
        if why is not None:
            judged[call.id] = (call, why)
    for call in found.lost(c for c, _why in judged.values()):
        return (
            f"line {call.start_point[0] + 1} (`{short(call)}`) reads the flag and hands the read "
            f"{judged[call.id][1]}: folding the read removes "
            "the call, so the function would never get the answer. Take the answer from the read's value, or "
            "remove this read by hand, then run again"
        )
    return None


def assumed(found: Gone) -> list[tuple[Node, Node]]:
    """``(read, argument)`` for each argument of a removed read nothing took the
    value of that was taken for the evaluation context by its name alone."""
    held = {}
    for call in found.reads:
        if discarded(call, found.file):
            given = [a for a, kind, _cut in _judged(call, found) if kind == ASSUMED]
            if given:
                held[call.id] = given
    return [(c, a) for c in found.lost([c for c in found.reads if c.id in held]) for a in held[c.id]]


def short(node: Node) -> str:
    text = ts_new.plain(" ".join(ts_scope.text(node).split()))
    return text if len(text) <= 100 else text[:97] + "..."


def _name(callee: Node | None) -> str | None:
    if callee is None:
        return None
    if callee.type == "member_expression":
        callee = callee.child_by_field_name("property")
    if callee is None or callee.type not in ("identifier", "property_identifier", "private_property_identifier"):
        return None
    return ts_scope.text(callee)


# --- which calls read the flag ------------------------------------------------


def _calls(file: File, names: Mapping[str, int | str]) -> Iterator[Node]:
    """The calls of ``names``, and the redux-saga effects handed one of them to
    call with the arguments after it (``call(isEnabled, "key")``)."""
    for node in cross_file_keys.walk(file.root):
        if node.type == "call_expression" and (
            _name(node.child_by_field_name("function")) in names or _effect(node, names, file)
        ):
            yield node


def _effect(call: Node, names: Mapping[str, int | str], file: File) -> bool:
    """Whether the call is an effect that calls its first argument: spelled as
    one, and either imported from redux-saga or an accessor whose key the
    customer placed second (``call[1]``)."""
    callee = call.child_by_field_name("function")
    name = _name(callee)
    if name not in _EFFECTS:
        return False
    given = arguments(call)
    base = callee if callee.type == "identifier" else callee.child_by_field_name("object")
    held = file.imports().get(ts_scope.text(base)) if base is not None else None
    saga = held is not None and "redux-saga" in (held.specifier or "")
    if name in names:
        return names[name] == 1 and (saga or callee.type == "identifier")
    return saga and bool(given) and _name(given[0]) in names


def _key(call: Node, names: Mapping[str, int | str]) -> Node | None:
    """The argument that is the key, by the accessor's declared position."""
    given = arguments(call)
    name = _name(call.child_by_field_name("function"))
    place: int | str = names[name] if name in names else 1  # the effect of a named reader
    if isinstance(place, str):
        for argument in given:
            for part in argument.named_children if argument.type == "object" else ():
                held = part.child_by_field_name("key") or part
                if ts_scope.text(held).strip("'\"") == place:
                    return part.child_by_field_name("value") or part
        return None
    return given[place] if place < len(given) else None


def _may_read(call: Node, file: File, checkout: Checkout, names: Mapping[str, int | str], flag_key: str) -> bool:
    """Whether the call can read ``flag_key``: only a key known to be another says no."""
    key = _key(call, names)
    if key is None:
        return True
    if key.type == "object":  # `useFlag({ key: "k" })`
        values = [checkout.string(p.child_by_field_name("value"), file) for p in key.named_children if p.type == "pair"]
        return flag_key in values or None in values or not values
    value = checkout.string(key, file)
    return value is None or value == flag_key


def _spelling(call: Node) -> str:
    """The call with the functions written in it blanked: a fold inside a
    callback changes the callback, not which call this is."""
    text, start = ts_scope.text(call).encode("utf-8"), call.start_byte
    parts, at = [], 0
    pending = [call.child_by_field_name("arguments")]
    spans = []
    while pending:
        node = pending.pop()
        if node is None:
            continue
        if node.type in FUNCTIONS:
            spans.append((node.start_byte - start, node.end_byte - start))
        else:
            pending.extend(node.named_children)
    for begin, end in sorted(spans):
        parts.append(text[at:begin])
        at = end
    parts.append(text[at:])
    return "".join(ts_new.plain(b"\0".join(parts).decode("utf-8", "replace")).split())


def _loose(call: Node, names: Mapping[str, int | str]) -> tuple[str, str]:
    key = _key(call, names)
    return ts_scope.text(call.child_by_field_name("function")), ts_scope.text(key) if key is not None else ""


# --- what it is handed --------------------------------------------------------


def _judged(call: Node, found: Gone) -> Iterator[tuple[Node, int, bool]]:
    """Each argument beside the key that may matter, with its kind and whether
    a limit cut the search for it short."""
    given = arguments(call)
    effect = _effect(call, found.names, found.file)
    key = _key(call, found.names)
    slots = _sdk_slots(call, found) if not effect else frozenset()
    for index, argument in enumerate(given):
        # An effect's first argument is the function it calls with the key: the reader itself.
        if (effect and index == 0) or (key is not None and argument.id == key.id):
            continue
        found.checkout.cut = False
        kind = _kind(argument, found.file, found.checkout)
        cut = found.checkout.cut
        if index in slots and kind < CARRIES:
            continue
        if (cut or kind != PLAIN) and not effect and _harmless(call, index, found):
            continue
        yield argument, kind, cut


def _callback(call: Node, found: Gone) -> str | None:
    """What makes the call one that may answer through an argument, or None."""
    dropped = None
    for argument, kind, cut in _judged(call, found):
        if kind >= CARRIES:
            return f"a function (`{short(argument)}`)"
        if cut:  # what was not looked at may be a function
            return f"`{short(argument)}`, which takes too many steps to follow to what it is and may be a function"
        if kind not in (HOLDS, UNKNOWN):
            continue
        if dropped is None:
            dropped = discarded(call, found.file)
        if dropped:
            why = f"`{short(argument)}`, which may be a function, while the read's own value is dropped"
            if kind == HOLDS:
                why = f"`{short(argument)}`, which holds a function, while the read's own value is dropped"
            made = _unlisted_call(argument)
            return why if made is None else (
                f"{why} (if `{made}` returns no callback and does nothing you need, list it in `side-effect-free-calls`)"
            )
    return None


def _unlisted_call(argument: Node) -> str | None:
    """The first function an argument calls that ``side-effect-free-calls`` could name."""
    pending = [argument]
    while pending:
        node = pending.pop()
        if node.type in FUNCTIONS:
            continue
        if node.type in ("call_expression", "new_expression"):
            name = _name(node.child_by_field_name("function") or node.child_by_field_name("constructor"))
            if name is not None and name not in inert_calls.declared():
                return name
            continue
        pending.extend(reversed(node.named_children))
    return None


#: How deep one question may lead to the next: each is several Python calls.
_NESTED = 40


@dataclass
class _Answers:
    """Kinds asked for while another is being worked out, which may lead back to
    it (callers that call each other, a type whose member is itself).

    A question met again in one round is given what the last round found, at
    first the least there is (``PLAIN``), and the rounds go on until none
    changes an answer. So an answer does not depend on which question came
    first. It is kept for the run only when nothing was cut short on the way."""

    known: dict[tuple, int] = field(default_factory=dict)
    found: dict[tuple, int] = field(default_factory=dict)
    asked: set[tuple] = field(default_factory=set)
    changed: bool = False
    depth: int = 0

    def of(self, question: tuple, checkout: Checkout, work_out: Callable[[], int]) -> int:
        if question in self.known:
            return self.known[question]
        if self.depth:
            return self._round(question, checkout, work_out)
        self.found, was_cut, checkout.cut = {}, checkout.cut, False
        while True:
            self.asked, self.changed = set(), False
            answer = self._round(question, checkout, work_out)
            if not self.changed:
                break
        if not checkout.cut:
            self.known.update({q: self.found[q] for q in self.asked})
        checkout.cut = checkout.cut or was_cut
        return answer

    def _round(self, question: tuple, checkout: Checkout, work_out: Callable[[], int]) -> int:
        before = self.found.get(question, PLAIN)
        if question in self.asked:
            return before
        if self.depth >= _NESTED:
            checkout.cut = True
            return UNKNOWN
        self.asked.add(question)
        self.depth += 1
        try:
            answer = max(work_out(), before)
        finally:
            self.depth -= 1
        if answer != before or question not in self.found:
            self.changed = self.changed or answer != before
            self.found[question] = answer
        return answer


def _ask(what: str, node: Node, file: File, checkout: Checkout, work_out: Callable[[], int], keys: tuple = ()) -> int:
    answers = checkout.memo.setdefault("kinds", _Answers())
    return answers.of((what, file.path, node.start_byte, node.end_byte, node.type, keys), checkout, work_out)


def _kind(node: Node | None, file: File, checkout: Checkout) -> int:
    """What an expression is, of the kinds in the module's docstring."""
    if node is None:
        return UNKNOWN
    return _ask("value", node, file, checkout, lambda: _value_kind(node, file, checkout))


def _value_kind(node: Node, file: File, checkout: Checkout) -> int:
    if node.type in ("spread_element", "parenthesized_expression", "non_null_expression", "await_expression"):
        return _kind(_inner(node), file, checkout)
    if node.type == "member_expression" and _ENVIRONMENT.fullmatch(ts_scope.text(node)):
        return PLAIN
    # Each side by itself, so that its name counts. What `&&` gives of its left is falsy.
    sides = ("consequence", "alternative") if node.type == "ternary_expression" else ()
    if node.type == "binary_expression":
        sides = {"&&": ("right",), "||": ("left", "right"), "??": ("left", "right")}.get(
            ts_scope.text(node.child_by_field_name("operator")), ()
        )
    if sides:
        return max(_kind(node.child_by_field_name(side), file, checkout) for side in sides)
    casts, values = [], []
    terms = checkout.terms(node, file)
    for term in terms:
        kind = _term_kind(term, checkout)
        (casts if term.form == "type" else values).append(kind)
    # A written value says more than the type beside it, except that the type
    # may name a function the value does not show.
    if max(casts, default=PLAIN) >= CARRIES or not values:
        kind = max(casts, default=UNKNOWN)
    else:
        kind = max(values)
        if kind == UNKNOWN and casts and UNKNOWN not in casts:
            kind = max(casts)
    if kind == PLAIN and (UNKNOWN in casts or node.type == "member_expression") and all(
        t.form == "type" or (t.node is not None and t.node.type in ("null", "undefined")) for t in terms
    ) and node.type not in ("null", "undefined"):
        kind = UNKNOWN  # a slot still empty, written where this does not see it
    if node.type == "identifier":  # `o.onResult = show` before `o` is handed over
        written = [(name, _kind(value, file, checkout)) for name, value in checkout.written_members(node, file)]
        kind = max(kind, _members_kind(written))
    if kind in (HOLDS, UNKNOWN) and _named_context(node):  # never one that is a function
        return ASSUMED
    return kind


def _names_context(name: str | None, called: bool = False) -> bool:
    words = [w.lower() for w in _WORDS.findall(name or "")]
    if not words or words[-1] not in _CONTEXT_WORDS or _CALLBACK_KEY.fullmatch(name) is not None:
        return False
    first = words[0]
    if len(words) == 1:
        return True
    if words[-1] == "id" and first in _NOUNS:
        return True
    if first in _BUILDS:
        return called
    return first not in _VERBS and (first not in _NOUNS or first in ("request", "order"))


def _named_context(node: Node) -> bool:
    if node.type in WRAPPED and node.named_children:
        return _named_context(node.named_children[-1 if node.type == "type_assertion" else 0])
    if node.type in ("call_expression", "new_expression"):
        made = node.child_by_field_name("function") or node.child_by_field_name("constructor")
        return _names_context(_name(made), called=True)
    name = ts_refers.member_name(node) if node.type in ("member_expression", "subscript_expression") else (
        ts_scope.text(node) if node.type in ("identifier", "shorthand_property_identifier") else None
    )
    return _names_context(name)


def _term_kind(term: Term, checkout: Checkout) -> int:
    node, file = term.node, term.file
    if term.form == "type":
        return _type_kind(node, file, checkout, term.keys)
    if term.form == "parameter":
        return _parameter_kind(term, checkout)
    if term.form != "value":
        return UNKNOWN
    kind = node.type
    if term.keys:
        hook = _name(node.child_by_field_name("function")) if kind == "call_expression" else None
        return FUNCTION if term.keys == ("1",) and hook in ("useState", "useReducer") else UNKNOWN
    if kind in FUNCTIONS:
        return PLAIN if _supplies(node) else FUNCTION
    if kind in ts_refers.CLASSES:
        return HOLDS
    if kind in _LITERALS:
        return PLAIN
    if kind == "object":
        return _object_kind(node, file, checkout)
    if kind == "array":
        worst = max((_kind(c, file, checkout) for c in node.named_children if c.type != "comment"), default=PLAIN)
        return worst
    if kind == "new_expression":
        return _new_kind(node, file, checkout)
    if kind == "call_expression":
        callee = node.child_by_field_name("function")
        name = _name(callee)
        if ts_scope.text(callee) in _MAKES_FUNCTION:
            return FUNCTION
        given = [_kind(a, file, checkout) for a in arguments(node)] if name in _WRAPS_FUNCTION else []
        if name == "bind" or FUNCTION in given:
            return FUNCTION
        # The customer's word that the call does nothing they need: it hands back no callback.
        return PLAIN if name in inert_calls.declared() else UNKNOWN
    return UNKNOWN


def _new_kind(node: Node, file: File, checkout: Checkout) -> int:
    """The kind of ``new C(…)``. What an instance may call back is not read off
    its class: a constructor argument, ``super(…)``, a prototype or a method
    of any name can do it. So only the built-ins that cannot are known."""
    constructor = node.child_by_field_name("constructor")
    name = _name(constructor)
    if name in inert_calls.declared():
        return PLAIN
    handed = max((_kind(a, file, checkout) for a in arguments(node)), default=PLAIN)
    # Its class may call a function it is handed, but as itself it is an object.
    handed = HOLDS if handed >= CARRIES else handed
    if constructor is not None and constructor.type == "identifier" and not file.binders(constructor):
        if name in _INERT_CLASSES:
            return PLAIN
        if name in _COLLECTIONS:
            return handed
    return handed if handed == HOLDS else UNKNOWN


def _supplies(function: Node) -> bool:
    """A function with no parameter whose whole body is a literal, or nothing:
    ``() => false`` supplies a default and has no way to take an answer."""
    held = function.child_by_field_name("parameters")
    body = function.child_by_field_name("body")
    if held is None or [p for p in held.named_children if p.type != "comment"] or body is None:
        return False
    if body.type == "statement_block":
        inside = [c for c in body.named_children if c.type != "comment"]
        if not inside:
            return True
        if len(inside) > 1 or inside[0].type != "return_statement":
            return False
        body = next((c for c in inside[0].named_children if c.type != "comment"), None)
    while body is not None and body.type in WRAPPED and body.type not in ("await_expression", "type_assertion"):
        body = _inner(body)
    return body is None or body.type in ("true", "false", "null", "undefined", "number", "string") or (
        body.type == "unary_expression" and body.child_by_field_name("argument").type in ("number", "true", "false")
    )


def _object_kind(node: Node, file: File, checkout: Checkout) -> int:
    members = []
    for part in node.named_children:
        if part.type == "comment":
            continue
        if part.type == "spread_element":
            members.append(("", _kind(part, file, checkout)))
            continue
        name = part.child_by_field_name("key") or part.child_by_field_name("name") or part
        if part.type == "method_definition":
            accessor = any(c.type in ("get", "set") for c in part.children)
            kind = UNKNOWN if accessor else PLAIN if _supplies(part) else FUNCTION
        else:
            kind = _kind(part.child_by_field_name("value") if part.type == "pair" else part, file, checkout)
        members.append((ts_scope.text(name).strip("'\""), kind))
    return _members_kind(members)


def _members_kind(members: list[tuple[str, int]]) -> int:
    """The kind of an object from its members': a function counts as one that
    gets the answer only where a callback goes, and a logger's never does."""
    logger = any(name in _LOG_METHODS for name, _kind in members)
    worst = PLAIN
    for name, kind in members:
        called = _CALLBACK_KEY.fullmatch(name) is not None and not (logger and name in ("error", "success"))
        if kind == FUNCTION and name:
            kind = CARRIES if called else HOLDS
        elif kind == ASSUMED and called:
            kind = UNKNOWN
        worst = max(worst, kind)
    return worst


def _parameter_kind(term: Term, checkout: Checkout) -> int:
    """A parameter is a function, whatever its type leaves open, when its function calls it, when it is
    a ``new Promise`` executor's, or when the file hands one over."""
    binder, file = term.node, term.file
    function = ts_refers.enclosing(binder, FUNCTIONS)
    if function is None:
        return UNKNOWN
    typed = _contextual(function, binder, term, checkout)
    if typed is not None and typed != UNKNOWN:
        return typed
    name = ts_scope.text(binder)
    whole = binder.type == "identifier" and not term.keys
    if whole and _executor(function):
        return FUNCTION
    if term.keys and not (binder.type == "shorthand_property_identifier_pattern" or binder.parent.type == "pair_pattern"):
        return UNKNOWN
    for call in cross_file_keys.walk(function):
        callee = call.child_by_field_name("function") if call.type == "call_expression" else None
        if callee is not None and callee.type == "identifier" and ts_scope.text(callee) == name and any(
            b.id == binder.id for b in file.binders(callee)
        ):
            return FUNCTION
    return FUNCTION if whole and _handed_a_function(function, binder, file, checkout) else UNKNOWN


def _contextual(function: Node, binder: Node, term: Term, checkout: Checkout) -> int | None:
    """The kind of a parameter from the type its function is declared as
    (``const g: Handler = (cb) => …``, ``const G: FC<Props> = ({ onToggle }) => …``)."""
    held = function.parent
    declared = held.child_by_field_name("type") if held is not None and held.type == "variable_declarator" else None
    index = _place(function, binder)
    if declared is None or index is None:
        return None
    node, file = next(iter(declared.named_children), None), term.file
    if node is not None and node.type == "generic_type":
        name = ts_scope.text(node.child_by_field_name("name")).rpartition(".")[2]
        given = node.child_by_field_name("type_arguments")
        if name in _COMPONENTS and index == 0 and given is not None and given.named_children:
            return _type_kind(given.named_children[0], file, checkout, term.keys)
        return None
    if node is not None and node.type == "type_identifier":
        found = checkout.type_named(ts_scope.text(node), file)
        if found is None or not isinstance(found[0], Node):
            return None
        node, file = found[0].child_by_field_name("value"), found[1]
    if node is None or node.type != "function_type":
        return None
    places = [p for p in node.child_by_field_name("parameters").named_children if p.type != "comment"]
    if index >= len(places):
        return None
    return _type_kind(places[index].child_by_field_name("type"), file, checkout, term.keys)


def _place(function: Node, binder: Node) -> int | None:
    """Which parameter of ``function`` the binding ``binder`` is part of."""
    held = function.child_by_field_name("parameters")
    if held is None:
        return 0
    places = [p for p in held.named_children if p.type != "comment"]
    return next(
        (i for i, p in enumerate(places) if p.start_byte <= binder.start_byte and binder.end_byte <= p.end_byte), None
    )


def _handed_a_function(function: Node, binder: Node, file: File, checkout: Checkout) -> bool:
    """Whether a call in the file hands ``function`` a function as the parameter ``binder``."""
    named = function.child_by_field_name("name")
    if named is None and function.parent is not None and function.parent.type == "variable_declarator":
        named = function.parent.child_by_field_name("name")
    index = _place(function, binder)
    if named is None or index is None:
        return False
    return _ask("handed", binder, file, checkout, lambda: FUNCTION if any(
        call.type == "call_expression" and _name(call.child_by_field_name("function")) == ts_scope.text(named)
        and len(given := arguments(call)) > index and _kind(given[index], file, checkout) >= CARRIES
        for call in cross_file_keys.walk(file.root)
    ) else PLAIN) == FUNCTION


def _type_kind(node: Node | None, file: File, checkout: Checkout, keys: tuple[str, ...]) -> int:
    """The kind of a value declared as the type ``node``, or of its member ``keys``."""
    if node is None:
        return UNKNOWN
    return _ask("type", node, file, checkout, lambda: _declared_kind(node, file, checkout, keys), keys)


def _declared_kind(node: Node, file: File, checkout: Checkout, keys: tuple[str, ...]) -> int:
    kind = node.type
    inner = [c for c in node.named_children if c.type != "comment"]
    if kind in ("type_annotation", "parenthesized_type", "readonly_type", "optional_type"):
        return _type_kind(inner[0] if inner else None, file, checkout, keys)
    if kind in ("union_type", "intersection_type"):
        given = [c for c in inner if ts_scope.text(c) not in ("null", "undefined", "void")]
        kinds = [_type_kind(c, file, checkout, keys) for c in given]
        return max(kinds, default=PLAIN)
    if kind in ("function_type", "constructor_type"):
        return FUNCTION if not keys else UNKNOWN
    if kind == "predefined_type":
        return PLAIN if ts_scope.text(node) in _PLAIN_TYPES else UNKNOWN
    if kind == "literal_type":
        return PLAIN
    if kind in ("object_type", "interface_body", "class_body"):
        members = []
        for part in inner:
            name = part.child_by_field_name("name")
            if part.type == "call_signature" and not keys:
                return FUNCTION
            if name is None:
                continue
            word = ts_scope.text(name).strip("'\"")
            if keys and word != keys[0]:
                continue
            if part.type in ("method_signature", "method_definition", "abstract_method_signature"):
                one = UNKNOWN if any(c.type in ("get", "set") for c in part.children) else FUNCTION
            else:
                one = _type_kind(part.child_by_field_name("type"), file, checkout, keys[1:])
            if keys:
                return one
            members.append((word, HOLDS if one == CARRIES else one))  # an object of its own
        return UNKNOWN if keys else _members_kind(members)
    if kind in ("generic_type", "type_identifier"):
        name = ts_scope.text(node.child_by_field_name("name") or node)
        declared = checkout.type_named(name, file)
        if declared is not None and isinstance(declared[0], Node):
            held, there = declared
            body = held.child_by_field_name("value") or held.child_by_field_name("body")
            if held.type in ts_refers.CLASSES and not keys:
                return UNKNOWN  # an instance: see `_new_kind`
            found = _type_kind(body, there, checkout, keys)
            for clause in held.named_children if held.type == "interface_declaration" else ():
                for base in clause.named_children if clause.type == "extends_type_clause" else ():
                    one = _type_kind(base, there, checkout, keys)
                    # A member the interface does not declare is its base's.
                    found = one if keys and found == UNKNOWN else max(found, one)
            return found
        if not keys and declared is None and name in _INERT_CLASSES:
            return PLAIN
        return FUNCTION if not keys and _FUNCTION_TYPE.fullmatch(name) else UNKNOWN
    return UNKNOWN


# --- whether anything takes the read's value ----------------------------------


def discarded(call: Node, file: File) -> bool:
    """Whether nothing takes the call's value, for certain: it is a statement
    of its own, what an operator, a ternary or a comma gives such a statement,
    a ``for``'s first or last part, under ``void``, or a ``const`` nothing
    reads. Every other position counts as using it."""
    node, parent = call, call.parent
    while parent is not None:
        kind = parent.type
        if kind == "unary_expression":
            return ts_scope.text(parent.child_by_field_name("operator")) == "void"
        if kind == "ternary_expression":
            if parent.child_by_field_name("condition").id == node.id:
                return False
        elif kind == "binary_expression":
            operator = ts_scope.text(parent.child_by_field_name("operator"))
            if operator not in ("&&", "||", "??") or parent.child_by_field_name("right").id != node.id:
                return False
        elif kind not in WRAPPED and kind != "sequence_expression":
            break
        node, parent = parent, parent.parent
    if parent is None:
        return False
    if parent.type == "expression_statement":
        # A `for`'s condition is held in one.
        outer = parent.parent
        return outer is None or outer.type != "for_statement" or outer.child_by_field_name("condition") != parent
    if parent.type == "for_statement":
        return parent.child_by_field_name("condition") != node
    if parent.type == "variable_declarator" and parent.parent.type == "lexical_declaration":
        name = parent.child_by_field_name("name")
        constant = ts_scope.text(parent.parent.children[0]) == "const"
        return constant and name.type == "identifier" and _never_read(name, file)
    return False


def _never_read(name: Node, file: File) -> bool:
    """Whether nothing in the file mentions the local ``name`` declares."""
    declarator = name.parent
    holder = declarator.parent.parent if declarator.parent is not None else None
    if holder is None or holder.type in ("export_statement", "for_in_statement"):
        return False
    return not any(
        n.type in ("identifier", "shorthand_property_identifier") and n.id != name.id
        and ts_scope.text(n) == ts_scope.text(name) and any(b.id == name.id for b in file.binders(n))
        for n in cross_file_keys.walk(file.root)
    )


def _executor(function: Node) -> bool:
    held = function.parent
    made = held.parent if held is not None and held.type == "arguments" else None
    return (
        made is not None and made.type == "new_expression"
        and ts_scope.text(made.child_by_field_name("constructor")) == "Promise"
    )


# --- reads proven to be an SDK's own ------------------------------------------


@dataclass(frozen=True)
class _Sdk:
    """An SDK whose reads take no callback in the slots after the key."""

    packages: re.Pattern[str]
    #: The exports a client is made with or typed as.
    clients: re.Pattern[str]
    slots: Mapping[str, frozenset[int]]
    hooks: frozenset[str] = frozenset()


_SDKS = (
    _Sdk(
        re.compile("|".join(sorted(re.escape(p) for p in ts_async_reads._FEATUREFLIP_SYNC_PACKAGES))), re.compile(r"\w+"),
        {"boolVariation": frozenset({1, 2}), "useFeatureFlag": frozenset({1})}, frozenset({"useFeatureFlag"}),
    ),
    _Sdk(
        re.compile(r"@openfeature/.+"), re.compile("OpenFeature|Client"),
        {"getBooleanValue": frozenset({1, 2, 3}), "useBooleanFlagValue": frozenset({1, 2})}, frozenset({"useBooleanFlagValue"}),
    ),
    _Sdk(
        re.compile("unleash-client"), re.compile("initialize|startUnleash|Unleash"), {"isEnabled": frozenset({1, 2})},
        frozenset({"isEnabled"}),
    ),
)


def _sdk_slots(call: Node, found: Gone) -> frozenset[int]:
    """The context and default slots of a read proven to be an SDK's own: a
    hook the file imports, or a method of a client it imports, makes or types."""
    callee = call.child_by_field_name("function")
    name = _name(callee)
    sdk = next((s for s in _SDKS if name in s.slots), None)
    return sdk.slots[name] if sdk is not None and _proven(callee, name, sdk, found) else frozenset()


def _proven(callee: Node, name: str, sdk: _Sdk, found: Gone) -> bool:
    if callee.type == "identifier":
        terms = found.checkout.terms(callee, found.file)
        return name in sdk.hooks and all(
            t.form == "package" and not t.keys and sdk.packages.fullmatch(t.package[0]) and t.package[1] == name for t in terms
        )
    return _client(callee.child_by_field_name("object"), found.file, found.checkout, sdk, 0)


def _client(node: Node | None, file: File, checkout: Checkout, sdk: _Sdk, depth: int) -> bool:
    """Whether everything ``node`` may stand for is a client of ``sdk``, a value still unset aside."""
    if node is None or depth > 4:
        return False
    proven, terms = False, checkout.terms(node, file)
    typed = any(t.form == "type" for t in terms)
    for term in terms:
        if term.form == "parameter" and typed:
            continue
        if term.form == "value" and term.node.type in ("null", "undefined", "identifier"):
            continue
        if not _client_term(term, checkout, sdk, depth):
            return False
        proven = True
    return proven


def _client_term(term: Term, checkout: Checkout, sdk: _Sdk, depth: int) -> bool:
    if term.form == "type":
        names = [
            ts_scope.text(n) for n in cross_file_keys.walk(term.node)
            if n.type == "type_identifier" or (n.type == "predefined_type" and ts_scope.text(n) not in _PLAIN_TYPES)
        ]
        found = [checkout.type_named(n, term.file) for n in names]
        return not term.keys and bool(found) and all(
            f is not None and isinstance(f[0], tuple) and _from(f[0], sdk) for f in found
        )
    if term.form != "value" or term.keys or term.node.type not in ("call_expression", "new_expression"):
        return False
    maker = term.node.child_by_field_name("function") or term.node.child_by_field_name("constructor")
    while maker is not None and maker.type == "member_expression":
        maker = maker.child_by_field_name("object")
    if maker is None:
        return False
    made = checkout.terms(maker, term.file)
    if all(t.form == "package" and _from(t.package, sdk) for t in made):
        return True
    # A function of the repository: what it returns is judged in its own terms.
    return all(t.form == "value" and t.node.type in FUNCTIONS and not t.keys for t in made) and all(
        _client(value, t.file, checkout, sdk, depth + 1) for t in made for value in ts_refers.returned(t.node) or [None]
    )


def _from(package: tuple[str, str | None], sdk: _Sdk) -> bool:
    return sdk.packages.fullmatch(package[0]) is not None and (
        package[1] is None or package[1] == "default" or sdk.clients.fullmatch(package[1]) is not None
    )


# --- functions that never get the answer --------------------------------------


def _harmless(call: Node, index: int, found: Gone) -> bool:
    callee = call.child_by_field_name("function")
    if callee is None or any(a.type == "spread_element" for a in arguments(call)):
        return False
    # The fallback is given the name and the context, and supplies the default.
    if index == 2 and _name(callee) == "isEnabled" and _proven(callee, "isEnabled", _SDKS[2], found):
        return True
    terms = found.checkout.terms(callee, found.file)
    if len(terms) != 1 or terms[0].form != "value" or terms[0].keys or terms[0].node.type not in FUNCTIONS:
        return False
    held = callee.child_by_field_name("object")
    if held is not None and held.type != "identifier":
        return False
    return _ignores(terms[0].node, index) and _only_implementation(callee, terms[0].file, found)


_DECLARES = frozenset(
    {"function_declaration", "generator_function_declaration", "function_signature", "method_definition",
     "method_signature", "abstract_method_signature", "property_signature", "public_field_definition", "pair",
     "variable_declarator", "function_expression"}
)
_SCRIPTS = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts")


def _only_implementation(callee: Node, there: File, found: Gone) -> bool:
    """Whether the checkout shows nothing that could put another function in
    the resolved one's place: the name is declared once, no code writes it or
    spells it as a string (``o["isEnabled"]``, ``spyOn(o, "isEnabled")``), and
    the object holding it is only ever read by plain member access
    (``Object.assign(flags, …)``, ``flags[name] = …`` and ``{ ...flags }`` are
    something else). Any doubt is a no. ``there`` declares the function."""
    held = callee.child_by_field_name("object")
    asked = (_name(callee), ts_scope.text(held) if held is not None else None, there.path)
    memo = found.checkout.memo.setdefault("only implementation", {})
    if asked not in memo:
        memo[asked] = asked[0] is not None and _declared_once(*asked, found.checkout)
    return memo[asked]


def _declared_once(name: str, holder: str | None, module: str, checkout: Checkout) -> bool:
    # What a file says is kept for the run, checked against its text.
    known = source_index.run_memo(f"callback reads {name} {holder} {module}")
    count = 0
    for file in source_index.files(checkout.repo_dir, _SCRIPTS, with_ignored=True):
        text = checkout.text(str(file.path))
        if text is None:
            return False
        if file.resolved != module and name not in text and (holder is None or holder not in text) and "ock" not in text:
            continue
        kept = known.get(file.resolved) if known is not None else None
        if kept is None or kept[0] != text:
            kept = (text, _declarations(name, holder, module, file.resolved, text))
            if known is not None:
                known[file.resolved] = kept
        if kept[1] is None:
            return False
        declared, mocked = kept[1]
        # Resolved now: which file a path means changes as files are deleted.
        if any(ts_scope.resolve(file.resolved, m, checkout.repo_dir) == module for m in mocked):
            return False
        count += declared
    return count == 1


def _declarations(name: str, holder: str | None, module: str, path: str, text: str) -> tuple[int, tuple[str, ...]] | None:
    """How often a file declares ``name`` and the modules it mocks; ``None``
    when it may replace the declared function."""
    tree = ts_scope.parse(text, path)
    if tree.has_error:
        return None
    declared, mocked = 0, []
    for node in cross_file_keys.walk(tree):
        if node.type in ("string_fragment", "template_string") and name in ts_scope.text(node).strip("`"):
            return None
        if node.type in _DECLARES:
            own = node.child_by_field_name("name") or node.child_by_field_name("key")
            declared += own is not None and ts_scope.text(own).strip("'\"") == name
        elif node.type in ("assignment_expression", "augmented_assignment_expression"):
            left = node.child_by_field_name("left")
            if left is not None and any(
                n.type in ("identifier", "property_identifier", "shorthand_property_identifier_pattern")
                and ts_scope.text(n) == name for n in cross_file_keys.walk(left)
            ):
                return None
            if path == module and left is not None and left.type == "subscript_expression" and (
                ts_scope.text(left.child_by_field_name("object")) == "this"
            ):
                return None
        elif node.type == "call_expression" and (given := arguments(node)):
            if path == module and ts_scope.text(node.child_by_field_name("function")).startswith("Object.") and (
                ts_scope.text(given[0]) == "this"
            ):
                return None
            source = cross_file_ts._string_value(given[0])
            if source is not None and "ock" in (_name(node.child_by_field_name("function")) or ""):
                mocked.append(source)
        elif holder is not None and node.type == "import_specifier" and node.child_by_field_name("alias") is not None and (
            ts_scope.text(node.child_by_field_name("name")) == holder
        ):
            return None
        if holder is not None and node.type in ("identifier", "shorthand_property_identifier") and (
            ts_scope.text(node) == holder and not _plain_use(node)
        ):
            return None
    return declared, tuple(mocked)


def _plain_use(node: Node) -> bool:
    """A mention of the holding object that cannot change it: its declaration,
    an import or export of the name, or the receiver of ``holder.member``."""
    parent = node.parent
    if parent is None:
        return False
    if parent.type == "member_expression":
        return parent.child_by_field_name("object") == node and not (
            parent.parent is not None and parent.parent.type in ("assignment_expression", "augmented_assignment_expression")
            and parent.parent.child_by_field_name("left") == parent
        )
    if parent.type == "variable_declarator":
        return parent.child_by_field_name("name") == node
    return parent.type in ("import_specifier", "export_specifier", "import_clause")


def _ignores(function: Node, index: int) -> bool:
    """Whether ``function`` never mentions its parameter ``index``."""
    held = function.child_by_field_name("parameters")
    if held is None or function.has_error or any(c.type in ("get", "set") for c in function.children):
        return False
    parameters = [p for p in held.named_children if p.type != "comment"]
    if any(n.type in ("rest_pattern", "this") for p in parameters for n in cross_file_keys.walk(p)):
        return False
    if any(n.type == "identifier" and ts_scope.text(n) in ("arguments", "eval", "Function") for n in cross_file_keys.walk(function)):
        return False
    if index >= len(parameters):
        return True
    pattern = parameters[index].child_by_field_name("pattern") or parameters[index]
    if pattern.type != "identifier":
        return False
    name = ts_scope.text(pattern)
    return sum(
        n.type in ("identifier", "shorthand_property_identifier") and ts_scope.text(n) == name
        for n in cross_file_keys.walk(function)
    ) == 1
