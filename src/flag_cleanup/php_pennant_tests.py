"""Which branch a PHP test is written for, as its Laravel Pennant calls say.

A test is deleted only when all of this holds, over the hooks that run before it
(outermost first) and then the test:

* the last thing done to the flag is a write of the removed value, in the
  function itself (not in a closure it may never call), standing on no condition;
* nothing is asserted before the test's own write, unless the flag had the
  removed value already, and something is asserted after it. A test that asserts
  first ran the kept branch, or whatever the application's default is. An
  expectation (``shouldReceive``, ``->throws(…)``) counts when a statement follows
  the write;
* the test itself does nothing else to the flag, but for a write that the
  removed value overrides before any other code runs.

Everything else that can change the flag ends the proof: a write for one scope,
in an array, on a condition or of a value or key that cannot be read, a
``purge``, a ``flushCache`` that empties the store of the tests, a ``...ForEveryone`` with nothing stored (it only
rewrites what is), another user signed in after the write (a write is for the
user of the moment), a helper of the tests that writes flags, itself or through
others, a dataset by name that may, and the key handed to a call that is no read
and no assertion. So does a request the test may send while a route middleware
that asks for the flag stays (:mod:`flag_cleanup.php_page_requests`). Only
Pennant's own facade counts, resolved through the file's imports. What is not
proven stays, and the line that sets the removed value is listed for the customer
to run.

Known limits: a service of the application a test calls to set the flag, and
code a test runs before its write without asserting on it, are not looked at.
"""

from __future__ import annotations

import functools
import re
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from tree_sitter import Node

from flag_cleanup import cross_file_php as cp
from flag_cleanup import source_index, syntax

FACADE = "laravel\\pennant\\feature"
#: What the flag is once the code before a test's last line has run.
OFF, ON, UNKNOWN = "removed", "kept", "unknown"

_SETS = {"activate": True, "activateForEveryone": True, "deactivate": False, "deactivateForEveryone": False}
_FORGETS = frozenset({"purge", "forget", "flushCache"})
#: Writes the scopes that have a value, and no other.
_STORED_ONLY = "ForEveryone"
#: Who the default scope is, changed.
_SIGNS_IN = frozenset(
    {
        "actingAs", "actingAsGuest", "be", "login", "loginUsingId", "loginAs", "logout", "onceUsingId", "setUser",
        "forgetUser", "resolveScopeUsing",
    }
)
#: Calls that say what the code just run did.
_ASSERTS = re.compile(r"(?i:\w*assert\w*|expect|(?:expects|doesntExpect)Output\w*|should(?:Not)?HaveReceived|fail)")
#: And, after a write, these: Prophecy's, Phake's and Dusk's.
_VERIFIES = re.compile(r"(?i:should\w+|verify\w*|waitFor\w*)")
#: Calls that say what the code still to run has to do.
_EXPECTS = re.compile(r"(?i:\w*expect\w+|throws\w*|should(?!(?:Not)?Have)\w+|never|once)")
#: How deep a helper that writes the flag through others is followed.
_DEPTH = 10
#: Among the helpers' names: they go deeper.
_TOO_DEEP = "*"
_FUNCTIONS = frozenset({"anonymous_function", "arrow_function", "method_declaration", "function_definition"})
CALLS = frozenset(
    {"function_call_expression", "member_call_expression", "nullsafe_member_call_expression", "scoped_call_expression"}
)
_CONDITIONS = frozenset(
    {
        "if_statement", "switch_statement", "match_expression", "conditional_expression", "while_statement",
        "for_statement", "foreach_statement", "do_statement", "catch_clause", "binary_expression",
    }
)
#: Marks a helper, among their names, that writes a flag for one scope.
_SCOPED = "for "
#: A call given the key that only looks at the flag.
_LOOKS = re.compile(r"(?i:assert\w*|expect|it|test|describe|active|inactive|value|values|when|unless|someAre\w+|allAre\w+|load\w*|fail|dump|dd)")

_CHECKOUT: ContextVar[str | None] = ContextVar("php_checkout", default=None)
_OWN_READS: ContextVar[bool] = ContextVar("php_own_reads", default=False)
_GATED: ContextVar[bool] = ContextVar("php_gated", default=False)
#: The file whose tests are judged, while ``_GATED``.
_FILE: ContextVar[str | None] = ContextVar("php_file", default=None)


@contextmanager
def checkout(repo_dir: str) -> Iterator[None]:
    """Where a test's helpers and base classes are looked up."""
    token = _CHECKOUT.set(str(repo_dir))
    for cached in (_php_files, _helpers, _one_scope, _keeps_store, _dataset_writes):
        cached.cache_clear()
    _is_no_test_case.cache_clear()
    from flag_cleanup import php_page_requests

    php_page_requests._project.cache_clear()
    try:
        yield
    finally:
        _CHECKOUT.reset(token)


@contextmanager
def own_reads(only: bool) -> Iterator[None]:
    """``only``: the run folded no read outside tests, so the removed branch is
    still in the code, and just a test that itself reads the flag runs it."""
    token = _OWN_READS.set(only)
    try:
        yield
    finally:
        _OWN_READS.reset(token)


@contextmanager
def gated(stays: bool) -> Iterator[None]:
    """``stays``: a route middleware asks for the flag after the run too, so a
    test not proven to ask for no page is not one of the removed branch only."""
    token, file = _GATED.set(stays), _FILE.set(None)
    try:
        yield
    finally:
        _FILE.reset(file)
        _GATED.reset(token)


def reading(path: str) -> None:
    """``path`` is the file judged next."""
    if _GATED.get():
        _FILE.set(path)


def only_own_reads() -> bool:
    return _OWN_READS.get()


@functools.lru_cache(maxsize=64)
def _names(data: bytes) -> tuple[list, list]:
    root = syntax._parse(data.decode("utf-8", "replace"), "php")
    return cp._sections(root), cp._imports(root)


def facade(scope: Node | None, data: bytes) -> bool:
    """Whether the class name ``scope`` is Pennant's facade. Laravel aliases it
    to a global ``Feature``, which a file without a namespace may use."""
    if scope is None or cp._text(scope).rsplit("\\", 1)[-1] != "Feature":
        return False
    return cp._resolve_class(*_names(data), scope) in (FACADE, "feature")


def _base(call: Node) -> tuple[Node, bool]:
    """The call a chain starts with, and whether the chain is longer."""
    node = call
    while node.type in ("member_call_expression", "nullsafe_member_call_expression"):
        inner = node.child_by_field_name("object")
        if inner is None or inner.type not in CALLS:
            break
        node = inner
    return node, node.id != call.id


def pennant_call(call: Node, data: bytes) -> bool:
    """Whether ``call`` is made on Pennant's facade, straight or in a chain."""
    base, _ = _base(call)
    return base.type == "scoped_call_expression" and facade(base.child_by_field_name("scope"), data)


def on_facade(statement: Node, data: bytes) -> bool:
    return any(n.type in CALLS and pennant_call(n, data) for n in _walk(statement))


def _literal_bool(node: Node | None) -> bool | None:
    """The boolean ``node`` is, or answers as a closure of one ``return``."""
    if node is not None and node.type == "arrow_function":
        node = node.child_by_field_name("body")
    elif node is not None and node.type == "anonymous_function":
        body = node.child_by_field_name("body")
        code = [c for c in body.named_children if c.type != "comment"] if body is not None else []
        node = code[0].named_children[0] if len(code) == 1 and code[0].type == "return_statement" and code[0].named_children else None
    text = cp._text(node).lower() if node is not None and node.type == "boolean" else None
    return {"true": True, "false": False}.get(text)


def _other_key(node: Node) -> bool:
    """Whether ``node`` spells one key, written out."""
    return cp._literal(node) is not None or node.type in (
        "class_constant_access_expression", "integer", "name", "qualified_name"
    ) or (node.type == "member_access_expression" and node.named_children[0].type == "class_constant_access_expression")


def _keys(node: Node | None, key: re.Pattern[str]) -> bool | None:
    """Whether ``node``, a write's first argument, names the flag: ``None``
    when it cannot be read."""
    if node is None:
        return None
    if key.fullmatch(cp._text(node)):
        return True
    if node.type == "array_creation_expression":
        named = [
            _keys(item.named_children[0], key) if len(item.named_children) == 1 else None
            for item in node.named_children if item.type != "comment"
        ]
        return True if True in named else None if None in named else False
    return False if _other_key(node) else None


@functools.lru_cache(maxsize=1)
def _php_files(repo_dir: str) -> tuple[Path, ...]:
    paths = (Path(file.resolved) for file in source_index.files(repo_dir) if file.resolved.endswith(".php"))
    return tuple(path for path in paths if not cp.vendored(path))


def _sources(repo_dir: str) -> Iterator[bytes]:
    for path in _php_files(repo_dir):
        try:
            yield path.read_bytes()
        except OSError:
            continue


@functools.lru_cache(maxsize=4)
def _helpers(repo_dir: str, key: str) -> frozenset[str]:
    return _spread(lambda: _sources(repo_dir), key, _keeps_store(repo_dir))


def _spread(sources: Callable[[], Iterable[bytes]], key: str, kept: bool) -> frozenset[str]:
    """The names of the functions, and of the methods of test classes and
    traits, that write a flag through Pennant or call one that does, and
    ``Class::method`` for a static one of any class."""
    found: set[str] = set()
    for data in sources():
        if b"Feature::" in data:
            found |= _writers(data, key, kept)
    new = set(found)
    for _ in range(_DEPTH):
        plain = {n for n in new if not n.startswith(_SCOPED)}
        if not plain:
            return frozenset(found)
        called = re.compile(rf"\b(?:{'|'.join(sorted({re.escape(n.rsplit(':', 1)[-1]) for n in plain}))})\s*\(".encode())
        callers = set()
        for data in sources():
            if called.search(data) is not None:
                callers |= _callers(data, frozenset(new))
        new = callers - found
        found |= new
    return frozenset(found | {_TOO_DEEP}) if new else frozenset(found)


def _callers(data: bytes, helpers: frozenset[str]) -> set[str]:
    """The names, as :func:`_spread` gives them, of what calls ``helpers``."""
    found = set()
    for call in _walk(syntax._parse(data.decode("utf-8", "replace"), "php")):
        helper = _helper(call, helpers) if call.type in CALLS else None
        if helper is not None:
            found |= _named(call, f"{_SCOPED}{helper}" in helpers)
    return found


def _called(call: Node) -> str:
    name = call.child_by_field_name("name") or call.child_by_field_name("function")
    return cp._text(name).rsplit("\\", 1)[-1] if name is not None else ""


def _helper(call: Node, helpers: frozenset[str]) -> str | None:
    """Which of ``helpers`` ``call`` calls: a function or a method of the test
    itself by its name, a static method by its class's too."""
    called = _called(call)
    target = call.child_by_field_name("object") or call.child_by_field_name("scope")
    own = target is None or cp._text(target).lower() in ("$this", "self", "static", "parent")
    scope = call.child_by_field_name("scope")
    static = f"{cp._text(scope).rsplit(chr(92), 1)[-1]}::{called}" if scope is not None else ""
    return next((h for h in (called if own else "", static) if h in helpers), None)


@functools.lru_cache(maxsize=64)
def _writers(data: bytes, key: str, kept: bool) -> frozenset[str]:
    """What writes a flag in one file. A write of another key counts only when
    it is spelled through a constant, which may hold this one, and
    ``flushCache`` not when the store is ``kept`` (:func:`_keeps_store`)."""
    found, mine = set(), re.compile(key)
    writes = {*_SETS, *_FORGETS, "define"} - ({"flushCache"} if kept else set())
    for call in _walk(syntax._parse(data.decode("utf-8", "replace"), "php")):
        name = call.child_by_field_name("name") if call.type in CALLS else None
        if name is None or cp._text(name) not in writes or not pennant_call(call, data):
            continue
        first = next(iter(cp._arguments(call)), None)
        if _keys(first, mine) is False and (cp._literal(first) is not None or cp._text(first).lower().endswith("::class")):
            continue
        found |= _named(call, _base(call)[1])
    return frozenset(found)


def _named(call: Node, scoped: bool) -> set[str]:
    """The names a test calls the function around ``call`` by."""
    node = call.parent
    while node is not None and node.type not in ("method_declaration", "function_definition"):
        node = node.parent
    if node is None:
        return set()
    names = set()
    owner = node.parent.parent if node.type == "method_declaration" else None
    named = owner.child_by_field_name("name") if owner is not None else None
    name = cp._text(node.child_by_field_name("name"))
    if named is not None and any(c.type == "static_modifier" for c in node.children):
        # `Flags::enable();`, on whatever class: told by the class's name.
        names.add(f"{cp._text(named)}::{name}")
    if owner is None or owner.type == "trait_declaration" or any(
        c.type == "base_clause" and cp._text(c).endswith(("TestCase", "Test")) for c in owner.children
    ):
        names.add(name)  # else a method of the application's own
    return names | {f"{_SCOPED}{n}" for n in names} if scoped else names


@functools.lru_cache(maxsize=4)
def _one_scope(repo_dir: str) -> bool:
    """Whether the application answers every flag for the same scope:
    ``Feature::resolveScopeUsing(fn () => null)``."""
    fixed = re.compile(rb"Feature::resolveScopeUsing\(\s*(?:static\s+)?fn\s*\([^()]*\)\s*(?::\s*\??\w+\s*)?=>\s*null\s*\)")
    found = [data for data in _sources(repo_dir) if b"resolveScopeUsing" in data]
    return bool(found) and all(len(fixed.findall(data)) == data.count(b"resolveScopeUsing") for data in found)


@functools.lru_cache(maxsize=4)
def _keeps_store(repo_dir: str) -> bool:
    """Whether the tests' store outlives ``Feature::flushCache()``, which empties
    the ``array`` store but only drops what was read from the database."""
    configs = [path for path in _php_files(repo_dir) if path.parts[-2:] == ("config", "pennant.php")]
    default = re.compile(rb"""['"]default['"]\s*=>\s*(?:env\(\s*['"]PENNANT_STORE['"]\s*,\s*)?['"]database['"]""")
    try:
        if not configs or not all(default.search(path.read_bytes()) for path in configs):
            return False
        settings = [file.read_bytes() for path in configs for file in path.parent.parent.glob("phpunit*.xml*")]
    except OSError:
        return False
    chosen = re.compile(rb"""set\(\s*['"]pennant\.default['"]|['"]pennant\.default['"]\s*=>""")
    return not any(b"PENNANT_STORE" in text for text in settings) and not any(
        chosen.search(data) for data in _sources(repo_dir)
    )


@functools.lru_cache(maxsize=64)
def _dataset_writes(repo_dir: str, name: str, helpers: frozenset[str]) -> bool:
    """Whether Pest's dataset ``name`` may write a flag, or is not found."""
    seen = False
    for data in _sources(repo_dir):
        if b"dataset(" not in data or name.encode() not in data:
            continue
        for call in _walk(syntax._parse(data.decode("utf-8", "replace"), "php")):
            if call.type != "function_call_expression" or _called(call) != "dataset":
                continue
            arguments = cp._arguments(call)
            if not arguments or cp._literal(arguments[0]) != name:
                continue
            seen = True
            for inner in _walk(call):
                if inner.type in CALLS and (_helper(inner, helpers) is not None or pennant_call(inner, data)):
                    return True
    return not seen


def _walk(node: Node) -> Iterator[Node]:
    stack = [node]
    while stack:
        current = stack.pop()
        yield current
        stack.extend(reversed(current.children))


@functools.lru_cache(maxsize=256)
def _is_no_test_case(repo_dir: str, fqn: str) -> bool:
    """Whether the class ``fqn``, followed through its parents in the checkout,
    ends at one that extends nothing: PHPUnit runs no method of its heirs."""
    seen: set[str] = set()
    while fqn not in seen:
        seen.add(fqn)
        short = fqn.rsplit("\\", 1)[-1]
        parent = _declared_parent(repo_dir, fqn, short)
        if parent is None:
            return False
        if parent == "":
            return True
        fqn = parent
    return False


def _declared_parent(repo_dir: str, fqn: str, short: str) -> str | None:
    """What the checkout's class ``fqn`` extends, ``""`` for nothing, ``None``
    when no file named after it declares it."""
    for file in source_index.files(repo_dir):
        if Path(file.resolved).name.lower() != f"{short}.php" or cp.vendored(Path(file.resolved)):
            continue
        try:
            data = Path(file.resolved).read_bytes()
        except OSError:
            continue
        root = syntax._parse(data.decode("utf-8", "replace"), "php")
        sections, imports = cp._sections(root), cp._imports(root)
        for node in _walk(root):
            if node.type != "class_declaration":
                continue
            section = cp._section_at(sections, node.start_byte)
            if section is None or cp._join(section.namespace, [cp._text(node.child_by_field_name("name"))]) != fqn:
                continue
            clause = next((c for c in node.children if c.type == "base_clause"), None)
            if clause is None:
                return ""
            base = next((c for c in clause.named_children if c.type != "comment"), None)
            return cp._resolve_class(sections, imports, base) if base is not None else None
    return None


def no_test_class(owner: Node, data: bytes) -> bool:
    """Whether the class ``owner`` is proven to be no PHPUnit test case."""
    repo_dir = _CHECKOUT.get()
    clause = next((c for c in owner.children if c.type == "base_clause"), None)
    base = next((c for c in clause.named_children if c.type != "comment"), None) if clause is not None else None
    fqn = cp._resolve_class(*_names(data), base) if repo_dir is not None and base is not None else None
    return fqn is not None and _is_no_test_case(repo_dir, fqn)


class Tests:
    """The Pennant calls of one file, asked about its tests."""

    def __init__(self, data: bytes, key: str, treatment: bool, reads: str):
        self.data = data
        self.key = re.compile(key)
        self.treatment = treatment
        self.reads = re.compile(rf"(?:{reads})")
        repo_dir = _CHECKOUT.get()
        self.repo_dir = repo_dir
        self.kept_store = repo_dir is not None and _keeps_store(repo_dir)
        self.helpers = _spread(lambda: (data,), key, self.kept_store) | (
            _helpers(repo_dir, key) if repo_dir is not None else frozenset()
        )

    def _events(self, body: Node) -> Iterator[tuple[str, bool | None, bool, Node]]:
        """``(what, value, for everyone, call)`` for each thing ``body`` does to
        the flag, in order: ``set``, ``define`` or ``forget``."""
        for call in _walk(body):
            if call.type not in CALLS:
                continue
            method = _called(call)
            arguments = cp._arguments(call)
            first = arguments[0] if arguments else None
            if method in _SIGNS_IN and not (self.repo_dir is not None and _one_scope(self.repo_dir)):
                yield "sign in", None, True, call
                continue
            if not pennant_call(call, self.data):
                handed = any(a is not None and _keys(a, self.key) for a in arguments)
                helper = _helper(call, self.helpers)
                if helper is not None or (handed and not _LOOKS.fullmatch(method) and not self.reads.fullmatch(method)):
                    yield "set", None, f"{_SCOPED}{helper}" not in self.helpers, call
                continue
            if method == "flushCache" and self.kept_store:
                continue
            if method in _FORGETS:
                if not arguments or _keys(first, self.key) is not False:
                    yield "forget", None, not self._conditional(call, body), call
                continue
            if method != "define" and method not in _SETS:
                continue
            mine = _keys(first, self.key)
            if mine is False:
                continue
            given = arguments[1] if len(arguments) > 1 else None
            if method == "define":
                value = _literal_bool(given)
            elif len(arguments) > 1 and method.startswith("activate"):
                value = _literal_bool(given)
            else:
                value = _SETS[method]
            if mine is None or self._conditional(call, body):
                value = None
            what = "define" if method == "define" else "rewrite" if method.endswith(_STORED_ONLY) else "set"
            yield what, value, not _base(call)[1], call

    def _next(self, first: Node, then: Node) -> bool:
        """Whether only calls on Pennant's facade stand between the statements
        ``first`` and ``then``, so no code ran in between."""
        a, b = first.parent, then.parent
        if a is None or b is None or {a.type, b.type} != {"expression_statement"} or a.parent.id != b.parent.id:
            return False
        return all(
            c.type == "comment" or (c.type == "expression_statement" and pennant_call(c.named_children[0], self.data))
            for c in a.parent.named_children
            if a.end_byte <= c.start_byte and c.end_byte <= b.start_byte
        )

    @staticmethod
    def _conditional(call: Node, body: Node) -> bool:
        """Whether ``call`` may not run: on a condition, or in a function other
        than the one ``body`` is (a method) or gives Pest."""
        node, function = call.parent, call if call.type in _FUNCTIONS else None
        while node is not None and node.id != body.id:
            if node.type in _CONDITIONS or (function is not None and node.type in _FUNCTIONS):
                return True
            function = node if node.type in _FUNCTIONS else function
            node = node.parent
        if body.type == "method_declaration":
            return function is not None
        entry = body.named_children[0]
        while entry.type == "member_call_expression":
            entry = entry.child_by_field_name("object")
        return function is None or function.parent.parent.parent.id != entry.id

    def _asserted(self, body: Node, before: Node) -> bool:
        """Whether ``body`` asserts something ahead of ``before``."""
        return any(
            call.type in CALLS
            and _ASSERTS.fullmatch(_called(call)) is not None
            and call.end_byte <= before.start_byte
            for call in _walk(body)
        )

    def _asserts(self, test: Node, after: Node) -> bool:
        """Whether ``test`` says what the code after ``after`` did or has to
        do. An expectation says so only with a statement left to meet it."""
        nodes = list(_walk(test))
        follows = any(
            node.start_byte >= after.end_byte and node.parent.type == "compound_statement" and node.type != "comment"
            for node in nodes
            if node.is_named
            and node.parent is not None
            and not (node.type == "expression_statement" and pennant_call(node.named_children[0], self.data))
        )
        return any(
            (follows and _EXPECTS.fullmatch(called) is not None)
            or (
                call.end_byte > after.end_byte
                and (_ASSERTS.fullmatch(called) is not None or _VERIFIES.fullmatch(called) is not None)
            )
            for call in nodes
            if call.type in CALLS
            for called in (_called(call),)
        )

    def _dataset_may_write(self, test: Node) -> bool:
        """Whether a dataset ``test`` takes by name (``->with('flags')``, on it
        or on a ``describe`` around it) may do something to the flag."""
        node: Node | None = test
        while node is not None:
            call = node.named_children[0] if node.type == "expression_statement" and node.named_children else None
            while call is not None and call.type == "member_call_expression":
                if _called(call) == "with":
                    for argument in cp._arguments(call):
                        if argument is None or argument.type in ("variable_name", "string", "encapsed_string"):
                            name = cp._literal(argument)
                            if name is None or self.repo_dir is None or _dataset_writes(self.repo_dir, name, self.helpers):
                                return True
                call = call.child_by_field_name("object")
            node = node.parent
        return False

    def branch(self, test: Node) -> str:
        """The branch ``test`` is written for: ``OFF`` only when proven."""
        if _TOO_DEEP in self.helpers or self._dataset_may_write(test):
            return UNKNOWN
        stored: str | None = None
        defined: bool | None = None
        some = False  # the kept value is set for one scope at least
        unsure = False  # and it may be: no later write for everyone tells
        mixed = False  # the test itself does more than set the removed value
        for body in (*self._hooks(test), test):
            above: Node | None = None  # a write the next one may override
            own: Node | None = None  # the last write of the removed value here
            for what, value, everyone, call in self._events(body):
                if what == "define":
                    defined = value
                    continue
                if what == "sign in":
                    # What is stored stays with the user it was stored for.
                    some |= stored == ON
                    stored = None if stored is None else UNKNOWN
                    continue
                if what == "rewrite" and value is not None:
                    if stored not in (ON, OFF):
                        # Nothing is known to be stored for this user.
                        stored = UNKNOWN
                        mixed |= body == test and value == self.treatment
                        continue
                    some &= value == self.treatment
                if what == "forget":
                    # Forgotten again once set: the test goes on without it.
                    mixed |= body == test and stored == OFF
                    stored, some, unsure = (None, False, False) if everyone else (UNKNOWN, some, unsure)
                    continue
                state = UNKNOWN if value is None else ON if value == self.treatment else OFF
                if above is not None:
                    mixed |= not (everyone and self._next(above, call))
                    above = None
                if body == test and state != OFF:
                    if everyone and pennant_call(call, self.data):
                        above = call
                    else:
                        mixed = True
                if state == OFF and everyone and stored != OFF:
                    mixed |= self._asserted(body, call)
                    own = call
                unsure |= state == UNKNOWN and not everyone
                if everyone or state == UNKNOWN:
                    stored = state
                elif state == ON:
                    some = True
                elif stored != OFF:
                    stored = UNKNOWN
            mixed |= above is not None or (body == test and own is not None and not self._asserts(test, own))
        if stored == ON or some:
            return ON
        if stored is None and defined is not None:
            return ON if defined == self.treatment else UNKNOWN
        if stored != OFF or mixed or unsure or _OWN_READS.get() and not self._reads(test):
            return UNKNOWN
        from flag_cleanup import php_page_requests

        return UNKNOWN if _GATED.get() and php_page_requests.may_ask(test, self.data, self.repo_dir, _FILE.get()) else OFF

    def _reads(self, test: Node) -> bool:
        return any(
            call.type in CALLS
            and (name := call.child_by_field_name("name") or call.child_by_field_name("function")) is not None
            and self.reads.fullmatch(cp._text(name)) is not None
            and bool(arguments := cp._arguments(call))
            and _keys(arguments[0], self.key) is True
            for call in _walk(test)
        )

    def sets_only_kept(self, body: Node) -> bool:
        """Whether every value ``body`` stores is the kept one."""
        return all(value == self.treatment for what, value, _, _ in self._events(body) if what == "set")

    def _hooks(self, test: Node) -> list[Node]:
        """The hooks that run before ``test``, in their order."""
        if test.type == "method_declaration":
            named = {cp._text(m.child_by_field_name("name")): m for m in test.parent.named_children if m.type == "method_declaration"}
            return [named[n] for n in ("setUpBeforeClass", "setUp") if n in named]
        blocks, node = [], test.parent
        while node is not None:
            if node.type in ("compound_statement", "program"):
                blocks.append(node)
            node = node.parent
        found: tuple[list[Node], list[Node]] = ([], [])
        for block in reversed(blocks):
            for statement in block.named_children:
                call = statement.named_children[0] if statement.type == "expression_statement" and statement.named_children else None
                if call is None or call.type not in CALLS or call.id == test.id:
                    continue
                named = call.child_by_field_name("name") or call.child_by_field_name("function")
                name = cp._text(named) if named is not None else ""
                for at, hook in enumerate(("beforeAll", "beforeEach")):
                    if name == hook:
                        found[at].append(statement)
        return [*found[0], *found[1]]
