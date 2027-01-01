"""A TS/JS test that uses the shared flag client only with other flags' keys.

:mod:`flag_cleanup.ts_driven_clients` refuses a flag when a test uses the
client its read goes through for anything but a read: such a test may choose
what the read answers. Some only ever set flags of their own::

    const feature = `test-feature-${++n}`
    features.setFeatures({[feature]: {defaultValue: true}})
    expect(ax.features.enabled(feature)).toBe(true)

The removal then goes ahead and the pull request names the test, which may
still render code that read the removed flag (off there, since the test never
set it). Every condition below is a whitelist; whatever it does not know
leaves the refusal in place:

* **The client is GrowthBook's**, reached by the read with nothing in between
  that could answer by itself (:meth:`Judge.chain`): the accessor is the SDK
  instance's own method (``features.isOn.bind(features)``), and the instance
  is made by ``new GrowthBook(...)`` or by a function returning one.
* **The removed key cannot occur in the test**: neither it nor a name declared
  for it is spelled there, no template or concatenation can come out as it,
  and nothing is taken from the application that may hold it.
* **The client keeps answering by key**: only known methods are used on it, a
  flag map handed to one can be read, and no module on the way to the SDK is
  replaced, except by a factory returning a new, empty instance of the SDK's
  own class.

The same is asked of every test helper the test loads and of every setup file,
and no place where the application itself sets flags may name the removed one.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from tree_sitter import Node

from flag_cleanup import cross_file_keys, mock_stubs, ts_mock_config, ts_scope
from flag_cleanup import wrapper_ts as wt
from flag_cleanup.ts_scope import text as _text

if TYPE_CHECKING:
    from flag_cleanup import ts_live_content

#: The packages whose ``GrowthBook`` class is the client this knows.
SDK = frozenset({"@growthbook/growthbook", "@growthbook/growthbook-react"})
_CLASS = "GrowthBook"

#: Its methods that answer for the flag their first argument names.
_READS = frozenset({"isOn", "isOff", "getFeatureValue", "evalFeature"})
#: Its methods that set flags, by where the keys are: a map, a payload whose
#: ``features`` is one, options whose ``payload`` is one (``init`` asks the
#: network when they have none), or a ``Map``.
_SETS = {
    "setFeatures": "map", "setPayload": "payload", "initSync": "options", "init": "init", "setForcedFeatures": "forced",
}
#: Its methods that neither set a flag nor answer for one.
_NEUTRAL = frozenset(
    {
        "setAttributes", "updateAttributes", "getAttributes", "setRenderer", "setTrackingCallback",
        "setFeatureUsageCallback", "setDeferredTrackingCalls", "getDeferredTrackingCalls", "fireDeferredTrackingCalls",
        "getAllResults", "getFeatures", "getPayload", "getDecryptedPayload", "getExperiments",
        "subscribe", "destroy", "onDestroy", "isDestroyed",
    }
)
#: Those among them that hand out what it holds itself, not a copy.
_HELD = frozenset({"getFeatures", "getPayload", "getDecryptedPayload", "getForcedFeatures"})
#: Its method that loads flags from the network.
_REFRESHES = "refreshFeatures"
#: What a file may take from the SDK: its client, the provider and the hooks.
_SDK_PARTS = re.compile(r"GrowthBook(?:Provider)?|use[A-Z]\w*")
#: Its methods and options that change what it answers in a way this does not read.
_UNREAD = frozenset(
    {
        "setEncryptedFeatures", "setEncryptedExperiments", "setEncryptedPayload", "setForcedVariations", "forceVariation",
        "setAttributeOverrides", "setURL", "setExperiments", "loadFeatures", "decryptPayload", "encryptedFeatures",
        "encryptedExperiments", "decryptionKey", "forcedVariations", "forcedFeatureValues", "attributeOverrides",
    }
)
#: The setters among them, looked for in the application.
_SETTERS = (frozenset(_SETS) - {"init"}) | {n for n in _UNREAD if n.startswith(("set", "force", "load")) and n != "forcedVariations"}
_APPLICATION_WORDS = re.compile(
    r"(?<![\w$])(?:" + "|".join(sorted(_SETTERS | _HELD | _READS | {_CLASS})) + r")(?![\w$])|(?<![\w$])init(?:['\"]\])?\s*(?:\?\.\s*)?\("
    r"|[{,]\s*init\s*[,}:=]"
)
#: Calls that write members of their first argument.
_WRITES_MEMBERS = frozenset(
    {"Object.assign", "Object.defineProperty", "Object.defineProperties", "Reflect.set", "Reflect.defineProperty"}
)

#: Methods that make a string no literal of the file spells.
_COMPOSES = frozenset(
    {
        "join", "concat", "replace", "replaceAll", "toLowerCase", "toUpperCase", "toLocaleLowerCase",
        "toLocaleUpperCase", "fromCharCode", "fromCodePoint", "padStart", "padEnd", "normalize", "reverse",
        "raw", "atob", "decodeURI", "decodeURIComponent", "unescape", "eval",
    }
)
_COMPOSING_GLOBALS = frozenset({"atob", "decodeURI", "decodeURIComponent", "unescape", "eval"})
_ENUMERATES = frozenset({"keys", "values", "entries", "getOwnPropertyNames", "getOwnPropertyDescriptors", "fromEntries"})
_REWRITES = frozenset({"assign", "defineProperty", "defineProperties", "setPrototypeOf", "getPrototypeOf", "create"})
#: Built-in modules that bring text from outside the checkout's code.
_OUTSIDE = frozenset(
    {"fs", "fs/promises", "child_process", "module", "vm", "net", "http", "https", "process", "worker_threads"}
)
#: Calls that only look at what they are given; methods that change, and that
#: only look at, what they are called on.
_LOOKS = re.compile(r"(?:expect|Object\.keys|JSON\.stringify|Boolean|(?:assert|console)(?:\.\w+)?)\Z")
_WRITES = frozenset({"set", "delete", "clear", "push", "pop", "shift", "unshift", "splice", "sort", "reverse", "fill"})
_ASKS = frozenset({"has", "hasOwnProperty", "toString"})
_FAKES = re.compile(r"mock|sinon|testdouble|proxyquire|rewire|stub", re.I)
_TITLED = frozenset({"it", "test", "describe", "context", "suite"})
_FUNCTIONS = frozenset({"arrow_function", "function_expression", "function", "function_declaration"})
_SCOPES = _FUNCTIONS | {"method_definition", "generator_function", "generator_function_declaration"}
#: Methods that hand a callback their receiver's own content.
_HANDS_ITS_OWN = frozenset({"then", "catch", "finally", "forEach", "map", "filter", "some", "every", "find", "flatMap"})
#: What gives a name its value unchanged, or a member of it.
_KEEPS = frozenset({"variable_declarator", "assignment_expression", "augmented_assignment_expression"})
_BLOCKS = frozenset({"statement_block", "for_in_statement", "for_statement", "catch_clause", "class_body", "program"})
_TAGS = frozenset({"jsx_opening_element", "jsx_closing_element", "jsx_self_closing_element"})
_UNMOCKS = frozenset({"unmock", "deepUnmock", "doUnmock", "dontMock"})
#: The numbers a substitution or an operand proven numeric can print.
_NUMBER = r"-?(?:\d[\d.]*(?:e[+-]?\d+)?|Infinity|NaN)"
_ANY = r"[\s\S]*"
_ACTUAL = re.compile(
    r"(?:await\s+)?\(?\s*(?:await\s+)?(?P<runner>[\w$]+)\s*\.\s*(?:requireActual|importActual)\s*"
    r"(?:<\s*typeof\s+import\(\s*(?:'[^'\n]*'|\"[^\"\n]*\")\s*\)\s*,?\s*>)?\s*"
    r"\(\s*(?P<quote>['\"])(?P<spec>[^'\"\n]+)(?P=quote)\s*,?\s*\)\s*\)?\Z"
)
#: What undoes a module mock, or puts one in place while the tests run.
_CHANGES_MOCKS = re.compile(r"(?<![\w$])(?:unmock|deepUnmock|dontMock|doUnmock|doMock|unstable_mockModule|resetModules)(?![\w$])")
#: What brings the module a mock replaces: in a factory, and anywhere.
_ACTUAL_WORDS = re.compile(r"(?<![\w$])(?:requireActual|importActual|importOriginal)(?![\w$])")
_LOADS = re.compile(r"(?<![\w$])(?:import|require)\s*\(")
_LOADS_ACTUAL = re.compile(
    r"(?<![\w$])(?:requireActual|importActual)\s*(?:<[^()]*(?:\([^()]*\)[^()]*)?>)?\s*\(\s*(?P<quote>['\"])(?P<spec>[^'\"\n]+)(?P=quote)"
)
_CODE = ts_scope.FAMILY_EXTENSIONS
#: How many declarations one proof follows before it gives up.
_LIMIT = 2000


class _Unproven(Exception):
    """What keeps the refusal: a line of the file and why."""

    def __init__(self, node: Node | None, why: str) -> None:
        super().__init__(why)
        self.line = node.start_point[0] + 1 if node is not None else None
        self.why = why


def _bare(node: Node | None) -> Node | None:
    """``node`` without parentheses, casts and ``await``."""
    while node is not None and (node.type in wt._TRANSPARENT or node.type == "await_expression"):
        node = _first(node) if node.type == "await_expression" else wt._operand(node)
    return node


def _entries(node: Node) -> list[Node]:
    return [c for c in node.named_children if c.type != "comment"]


def _first(node: Node) -> Node | None:
    return next(iter(_entries(node)), None)


def _property(node: Node | None) -> str | None:
    """The member ``node`` takes: ``a.b``, ``a?.b`` or ``a["b"]``."""
    if node is None:
        return None
    if node.type == "member_expression":
        name = node.child_by_field_name("property")
        return _text(name) if name is not None else None
    if node.type == "subscript_expression":
        return ts_mock_config.plain_string(node.child_by_field_name("index"))
    return None


def _label(entry: Node) -> str | None:
    """The spelled name of an object's entry; ``None`` for a computed one."""
    if entry.type == "shorthand_property_identifier":
        return _text(entry)
    name = entry.child_by_field_name("name" if entry.type == "method_definition" else "key")
    if name is None or name.type == "computed_property_name":
        return None
    return ts_mock_config.plain_string(name) if name.type == "string" else _text(name)


def _only_looked_at(node: Node) -> bool:
    """Whether a value the client holds is only read or compared where ``node``
    takes it: a write into it, or into anything it was stored in or handed to,
    would set flags."""
    while (parent := node.parent) is not None:
        if (
            parent.type in wt._TRANSPARENT or parent.type == "await_expression"
            or (parent.type in ("member_expression", "subscript_expression") and parent.child_by_field_name("object") == node)
            or (parent.type == "binary_expression" and any(c.type in ("&&", "||", "??") for c in parent.children))
            or (parent.type == "ternary_expression" and parent.child_by_field_name("condition") != node)
        ):
            node = parent
            continue
        break
    if parent is None:
        return False
    if parent.type == "call_expression":
        return _property(node) in _ASKS
    if parent.type == "arguments":
        call = parent.parent
        return call is not None and call.type == "call_expression" and _LOOKS.match(mock_stubs.ts_callee(call) or "") is not None
    if parent.type == "for_in_statement":
        return parent.child_by_field_name("right") == node and any(c.type == "in" for c in parent.children)
    if parent.type == "unary_expression":
        return not any(c.type == "delete" for c in parent.children)
    return parent.type in (
        "expression_statement", "binary_expression", "ternary_expression", "template_substitution", "subscript_expression",
        "if_statement", "while_statement", "do_statement",
    )


def _default_export(file: ts_scope.File, name: str) -> bool:
    return re.search(
        rf"export\s+default\s+(?:async\s+)?(?:function\s+)?{re.escape(name)}(?![\w$])|(?<![\w$]){re.escape(name)}\s+as\s+default(?![\w$])",
        file.source,
    ) is not None


def _every_name(file: ts_scope.File) -> dict[str, list[Node]]:
    """Every place an identifier stands in the file, from one pass kept with it."""
    kept = file.__dict__.setdefault("_every_name", {})
    if not kept:
        kept[""] = []
        for node in cross_file_keys.walk(file.root):
            if node.type in ("identifier", "shorthand_property_identifier"):
                kept.setdefault(_text(node), []).append(node)
    return kept


def _init_sets(arguments: list[Node]) -> bool:
    """Whether ``init(...)`` is given a payload, or options that cannot be read
    here; without one it asks the network."""
    options = _bare(arguments[0]) if arguments else None
    if options is None:
        return False
    return options.type != "object" or any(_label(e) in (None, "payload") for e in _entries(options))


def _root(node: Node | None) -> Node | None:
    """What a chain of members starts from: ``a`` of ``(a.b as any)["c"]``."""
    node = _bare(node)
    while node is not None and node.type in ("member_expression", "subscript_expression"):
        node = _bare(node.child_by_field_name("object"))
    return node


def _way(node: Node, child: Node, way: Node | bool) -> Node | bool:
    """How ``child`` gets to where flags are set, if ``node`` gets there by
    ``way``: ``True`` as it is, or in an object; ``False`` as anything else;
    or through a call of a function, which that call then has to answer for."""
    if node.type == "arguments":
        return way
    if node.type == "call_expression" and child.type == "arguments":
        function = _bare(node.child_by_field_name("function"))
        return node if way is not False and function is not None and function.type == "identifier" else False
    if node.type in ("member_expression", "subscript_expression"):
        return way if child == node.child_by_field_name("object") else False
    if node.type == "spread_element":
        return way if node.parent is not None and node.parent.type == "object" else False
    if node.type == "binary_expression":
        return way if _text(node.child_by_field_name("operator") or node) in ("&&", "||", "??") else False
    return way if node.type in wt._TRANSPARENT | {"await_expression", "ternary_expression", "pair", "object"} else False


def _put_into(bound: Node, bindings: list[Node], file: ts_scope.File) -> Iterator[Node]:
    """What is put into the value a variable keeps after it was made:
    ``m.set(k, true)``, ``all[k] = v``."""
    if bound.parent is None or bound.parent.type != "variable_declarator":
        return
    for use in _every_name(file).get(_text(bound), ()):
        member = use.parent
        if member is None or _property(member) in _NEUTRAL or member.child_by_field_name("object") != use or bound not in _meant(use, bindings):
            continue
        outer = member.parent
        if outer is not None and outer.type == "call_expression" and outer.child_by_field_name("function") == member:
            yield from mock_stubs.ts_arguments(outer)
        elif outer is not None and wt._write_target(outer) == member:
            yield from filter(None, (member.child_by_field_name("index"), outer.child_by_field_name("right")))


def _returns(function: Node) -> list[Node] | None:
    """Every expression ``function`` returns (nested functions aside), or
    ``None`` when one ``return`` has none."""
    body = function.child_by_field_name("body")
    if body is None:
        return None
    if body.type != "statement_block":
        return [body]
    found: list[Node] = []
    todo = list(body.named_children)
    while todo:
        node = todo.pop()
        if node.type in _SCOPES or node.type in ("class_declaration", "class"):
            continue
        if node.type == "return_statement":
            value = _first(node)
            if value is None:
                return None
            found.append(value)
            continue
        todo += node.named_children
    return found


def _around(node: Node, types: frozenset[str]) -> Node | None:
    current = node.parent
    while current is not None and current.type not in types:
        current = current.parent
    return current


def _top_statement(node: Node | None) -> Node | None:
    while node is not None and node.parent is not None and node.parent.type != "program":
        node = node.parent
    return node


def _at_top(name: Node) -> bool:
    """Whether the declaration binding ``name`` stands at the top of its file."""
    node = name.parent
    if node is not None and node.type == "variable_declarator":
        node = node.parent
    return node is not None and node.type not in _SCOPES - {"function_declaration", "generator_function_declaration"} and (
        ts_scope.top_level(node)
    )


def _meant(use: Node, bound: list[Node]) -> list[Node]:
    """Those of a name's bindings ``use`` may mean: the declarations of the
    innermost scope around it that has one, and every write inside that scope."""
    scopes: list[tuple[Node, Node | None]] = []
    writes: list[Node] = []
    for name in bound:
        holder = _around(name, _SCOPES | _BLOCKS | {"assignment_expression", "augmented_assignment_expression"})
        parent = name.parent
        if holder is not None and holder.type.endswith("assignment_expression"):
            writes.append(name)
        elif holder is not None and holder.child_by_field_name("name") == name:
            scopes.append((name, _around(holder, _SCOPES | _BLOCKS)))
        elif parent is not None and parent.type == "function_declaration":
            scopes.append((name, _around(parent, _SCOPES | _BLOCKS)))
        else:
            scopes.append((name, holder))
    around = [
        (name, scope) for name, scope in scopes
        if scope is not None and scope.start_byte <= use.start_byte and use.end_byte <= scope.end_byte
    ]
    if not around:
        return bound
    inner = max((scope for _, scope in around), key=lambda scope: scope.start_byte)
    return [name for name, scope in around if scope == inner] + [
        w for w in writes if inner.start_byte <= w.start_byte and w.end_byte <= inner.end_byte
    ]


def _of_sdk(spec: str) -> bool:
    return any(spec == s or spec.startswith(s + "/") for s in SDK)


def _place(function: Node, bound: Node) -> int:
    """Which parameter of ``function`` binds ``bound``; ``-1 - n`` for a rest
    parameter at ``n``, which takes every later argument too."""
    listed = function.child_by_field_name("parameters")
    for at, parameter in enumerate(_entries(listed) if listed is not None else ()):
        if parameter.start_byte <= bound.start_byte and bound.end_byte <= parameter.end_byte:
            return -1 - at if any(n.type == "rest_pattern" for n in cross_file_keys.walk(parameter)) else at
    return 0


def _is_const(declarator: Node) -> bool:
    statement = declarator.parent
    return (
        statement is not None and statement.type == "lexical_declaration" and any(c.type == "const" for c in statement.children)
    )


def _bindings(file: ts_scope.File, name: str) -> list[Node]:
    """:func:`ts_scope.bindings` of a name but for the JSX tags it counts, from
    one pass kept with the file."""
    kept = file.__dict__.setdefault("_every_binding", {})
    if not kept:
        kept.update(ts_scope._collected(file.root, None))
        kept.setdefault("", [])
    return [n for n in kept.get(name, []) if n.parent is None or n.parent.type not in _TAGS]


def _binding(file: ts_scope.File, name: str) -> Node | None:
    """The file's one binding of ``name``; ``None`` for none or several."""
    found = _bindings(file, name)
    return found[0] if len(found) == 1 else None


def _import(file: ts_scope.File, name: str) -> ts_scope.Import | None:
    """The import that is the file's only binding of ``name``."""
    bound = _binding(file, name)
    found = [i for i in file.imports if i.local == name] if bound is not None and ts_scope._in_import(bound) else []
    return found[0] if len(found) == 1 else None


def _const(file: ts_scope.File, name: str) -> Node | None:
    """The ``const`` declarator that is the file's one binding of ``name``."""
    bound = _binding(file, name)
    declarator = bound.parent if bound is not None else None
    if declarator is None or declarator.type != "variable_declarator" or not _is_const(declarator):
        return None
    return declarator


def _function(file: ts_scope.File, name: str) -> Node | None:
    """The function that is the file's one binding of ``name``."""
    bound = _binding(file, name)
    holder = bound.parent if bound is not None else None
    if holder is not None and holder.type == "function_declaration":
        return holder
    declarator = _const(file, name)
    value = _bare(declarator.child_by_field_name("value")) if declarator is not None else None
    return value if value is not None and value.type in _FUNCTIONS else None


def _parameters(function: Node) -> list[str]:
    """The names of a function's parameters, ``""`` for one that is no plain name."""
    single = function.child_by_field_name("parameter")
    if single is not None:
        return [_text(single)]
    listed = function.child_by_field_name("parameters")
    names = []
    for parameter in _entries(listed) if listed is not None else ():
        pattern = parameter.child_by_field_name("pattern") or parameter
        plain = pattern.type == "identifier" and parameter.child_by_field_name("value") is None
        names.append(_text(pattern) if plain else "")
    return names


def _binds(node: Node) -> bool:
    """Whether ``node`` is where its name is bound, forwarded or declared."""
    parent = node.parent
    if parent is None:
        return False
    if parent.type in wt._NOT_A_USE or parent.type == "import_require_clause":
        return True
    return parent.type in ("variable_declarator", "function_declaration", "class_declaration") and (
        parent.child_by_field_name("name") == node
    )


@dataclass
class Judge:
    """Decides, for one flag, which test files keep to other flags' keys."""

    files: ts_scope.Files
    #: The checkout's scripts by resolved path.
    texts: dict[str, str]
    every: list[str]
    #: The flag's key as the code spells it.
    key: str
    #: The names declared for the key: a constant's, an enum entry's.
    names: frozenset[str]
    #: What holds such an entry: the enum's or object's name.
    holders: frozenset[str]
    accessors: frozenset[str]
    #: Modules on the reads' way to the client, and each read's callee.
    route: frozenset[str]
    reads: list[tuple[str, Node]]
    #: The runner's setup files, or ``None`` when they cannot be told.
    setups: frozenset[str] | None
    #: The module a specifier loads: a file of the checkout, ``""`` for a
    #: package, ``None`` when unknown.
    load: Callable[[str, str], str | None]
    #: Whether an unknown one is a bare name no file of the checkout answers.
    outside: Callable[[str, str], bool]
    #: For an unknown one, every file it may be (one per platform), or none.
    variants: Callable[[str, str], list[str]]
    #: Whether a file is code only tests load.
    test_code: Callable[[str], bool]
    #: The text of a data file a specifier names, or ``None``.
    data: Callable[[str, str], str | None]
    #: A file's mock API, and its module mocks as ``(call, arguments, method)``.
    api: Callable[[ts_scope.File], object]
    mocks: Callable[[ts_scope.File, object], list[tuple[Node, list[Node], str]]]
    unescape: Callable[[str], str]
    #: Whether a file's imports may reach one of the given modules.
    reaching: Callable[[str, set[str]], bool]
    #: Whether a script may load something its code does not spell.
    doubtful: Callable[[ts_scope.File], bool]
    #: The modules on the way from a read to the SDK, filled by :meth:`chain`.
    modules: set[str] = field(default_factory=set)
    #: ``(module, name)`` of each SDK instance, of each function making one,
    #: and of each application function that sets flags its caller hands it,
    #: with the places of the parameters it sets them from (:func:`_place`).
    clients: set[tuple[str, str]] = field(default_factory=set)
    makers: set[tuple[str, str]] = field(default_factory=set)
    setters: dict[tuple[str, str], set[int]] = field(default_factory=dict)
    _sealed: bool = False
    _chain: str | None = None
    _own: dict[str, tuple[str | None, frozenset[str]]] = field(default_factory=dict)
    _apis: dict[str, object] = field(default_factory=dict)
    _flow: "ts_live_content.Flow | None" = None
    #: Every value the application sets flags from, and how it gets there
    #: (:func:`_way`), for :meth:`ts_live_content.Flow.settle` to judge.
    set_from: "list[tuple[Node, ts_scope.File, Node | bool]]" = field(default_factory=list)

    # --- entry point ---------------------------------------------------------

    def against(self, path: str) -> str | None:
        """Why the test at ``path`` may set the removed flag, or ``None`` when
        it is shown to keep to other flags."""
        if self._chain is None:
            try:
                self.chain()
                self._chain = ""
            except _Unproven as why:
                self._chain = why.why if why.line is None else f"{why.why} (line {why.line})"
        return self._chain or self._judged(path)

    def _judged(self, path: str) -> str | None:
        """:meth:`_alone` of ``path`` and of every test helper it loads."""
        todo, seen = [path], {path}
        while todo:
            why, helpers = self._alone(todo.pop())
            if why:
                return why
            todo += helpers - seen
            seen |= helpers
        return None

    def _alone(self, path: str) -> tuple[str | None, frozenset[str]]:
        """``(why the file itself may set the flag, the helpers it loads)``."""
        if path not in self._own:
            helpers: set[str] = set()
            why = None
            try:
                file = self._file(path)
                if file.root.has_error:
                    raise _Unproven(None, "it does not parse")
                with ts_scope.indexed(file.root):
                    _File(self, file, helpers).judge()
            except _Unproven as unproven:
                at = f" line {unproven.line}" if unproven.line is not None else ""
                why = f"{Path(path).name}{at}: {unproven.why}"
            self._own[path] = (why, frozenset(helpers))
        return self._own[path]

    # --- from the read to the SDK --------------------------------------------

    def chain(self) -> None:
        """Follow every read to the SDK's instance, and check that nothing
        outside the tests can answer or set flags wholesale."""
        if self.setups is None:
            raise _Unproven(None, "the runner's setup files cannot be told")
        if not self.reads:
            raise _Unproven(None, "no read was followed")
        self.modules |= self.route
        defined = False
        for path in sorted(self.route):
            file = self._file(path)
            for name, value in self._definitions(file):
                if not self.direct(value, file):
                    raise _Unproven(value, f"`{name}` in {Path(path).name} is not the SDK's own method")
                defined = True
        for path, callee in self.reads:
            method = _property(callee)
            receiver = _bare(callee.child_by_field_name("object")) if method is not None else None
            if (
                method in _READS and receiver is not None and receiver.type == "identifier"
                and self.client(_text(receiver), self._file(path))
            ):
                continue
            if not defined or (method or _text(callee)) not in self.accessors:
                raise _Unproven(callee, f"the read in {Path(path).name} is not followed to the SDK")
        if not self.clients:
            raise _Unproven(None, "no read was followed to the SDK")
        for spec in SDK:
            for path in self.modules:
                if spec in self.texts.get(path, "") and self.load(path, spec) != "":
                    raise _Unproven(None, f"{spec} may be another module here")
        self._sealed = True
        self.flow.clients()
        named = "|".join(re.escape(a) for a in sorted(self.accessors))
        written = re.compile(rf"(?<![\w$])(?:{named})(?:['\"]\])?\s*=(?![=>])|(?:Object|Reflect)\s*\.\s*(?:assign|define|set)|\]\)?\s*\(")
        for path in self.every:
            text = self.texts.get(path, "")
            if not (_APPLICATION_WORDS.search(text) or written.search(text)) or "/__mocks__/" in path or self.test_code(path):
                continue
            self._application(self._file(path))
        self.flow.settle()
        for path in self.every:
            tail = path.rpartition("/__mocks__/")[2] if "/__mocks__/" in path else ""
            if tail and re.sub(r"(?:/index)?\.[cm]?[jt]sx?$", "", tail) in SDK:
                raise _Unproven(None, "the SDK has a manual mock")
            if wt._setup_file(path, self.setups):
                why = self._judged(path)
                if why:
                    raise _Unproven(None, why)

    def _file(self, path: str) -> ts_scope.File:
        file = self.files.file(path, self.texts.get(path))
        if file is None:
            raise _Unproven(None, f"{Path(path).name} cannot be read")
        return file

    def _definitions(self, file: ts_scope.File) -> list[tuple[str, Node]]:
        """Everything in ``file`` named like an accessor that may be called:
        a value that is a literal, a comparison or a negation answers nothing."""
        found = []
        for node in cross_file_keys.walk(file.root):
            if node.type == "pair":
                name, value = _label(node), node.child_by_field_name("value")
            elif node.type in ("method_definition", "shorthand_property_identifier"):
                name, value = _label(node), node
            elif node.type == "function_declaration":
                name, value = _text(node.child_by_field_name("name") or node), node
            elif node.type in ("variable_declarator", "public_field_definition"):
                declared = node.child_by_field_name("name")
                name = _text(declared) if declared is not None and declared.type != "object_pattern" else None
                value = node.child_by_field_name("value")
            elif node.type == "assignment_expression":
                name, value = _property(node.child_by_field_name("left")), node.child_by_field_name("right")
            else:
                continue
            bare = _bare(value)
            if name in self.accessors and bare is not None and bare.type not in (
                "true", "false", "null", "undefined", "number", "string", "unary_expression", "object", "array"
            ):
                found.append((name, bare))
        return found

    def direct(self, value: Node, file: ts_scope.File) -> bool:
        """Whether ``value`` is the SDK instance's own read: ``x.isOn.bind(x)``,
        or a function that only returns ``x.isOn(<its first parameter>, ...)``."""
        node = _bare(value)
        if node is None:
            return False
        if node.type == "call_expression":
            function = _bare(node.child_by_field_name("function"))
            taken = _bare(function.child_by_field_name("object")) if function is not None and _property(function) == "bind" else None
            owner = _bare(taken.child_by_field_name("object")) if taken is not None and _property(taken) in _READS else None
            arguments = mock_stubs.ts_arguments(node)
            return (
                owner is not None and owner.type == "identifier" and len(arguments) == 1
                and _text(_bare(arguments[0]) or arguments[0]) == _text(owner) and self.client(_text(owner), file)
            )
        if node.type not in _FUNCTIONS:
            return False
        body = node.child_by_field_name("body")
        if body is not None and body.type == "statement_block" and len(_entries(body)) != 1:
            return False
        returned = _returns(node)
        call = _bare(returned[0]) if returned is not None and len(returned) == 1 else None
        if call is None or call.type != "call_expression":
            return False
        function = _bare(call.child_by_field_name("function"))
        owner = _bare(function.child_by_field_name("object")) if function is not None and _property(function) in _READS else None
        arguments = mock_stubs.ts_arguments(call)
        return (
            owner is not None and owner.type == "identifier" and bool(arguments)
            and _text(_bare(arguments[0]) or arguments[0]) in [n for n in _parameters(node)[:1] if n]
            and self.client(_text(owner), file)
        )

    def _follow(self, trail: set[str], known: set[tuple[str, str]], found: tuple[str, str]) -> None:
        """Keep a followed instance or maker; the modules passed on the way
        count only while the reads themselves are followed."""
        known.add(found)
        if not self._sealed:
            self.modules |= trail | {found[0]}

    def client(self, name: str, file: ts_scope.File) -> bool:
        """Whether ``name`` is, in ``file``, a ``const`` holding an SDK
        instance, its own or another module's."""
        trail: set[str] = set()
        home = self.home(name, file, trail)
        if home is None:
            return False
        module, declared = home
        if (module.path, declared) not in self.clients:
            declarator = _const(module, declared)
            value = _bare(declarator.child_by_field_name("value")) if declarator is not None else None
            if value is None or not self.makes(value, module):
                return False
        self._follow(trail, self.clients, (module.path, declared))
        return True

    def makes(self, value: Node, file: ts_scope.File) -> bool:
        """Whether ``value`` is a new SDK instance, or a call of a function
        that returns one."""
        if value.type == "new_expression":
            return self.sdk_class(value.child_by_field_name("constructor"), file)
        function = _bare(value.child_by_field_name("function")) if value.type == "call_expression" else None
        if function is None or function.type != "identifier":
            return False
        trail: set[str] = set()
        home = self.home(_text(function), file, trail)
        if home is None:
            return False
        module, name = home
        if (module.path, name) not in self.makers:
            made = _function(module, name)
            returned = _returns(made) if made is not None else None
            if not returned:
                return False
            for node in returned:
                node = _bare(node)
                if node is not None and node.type == "identifier":
                    binding = module.binding_of(node)
                    declarator = binding.parent if binding is not None else None
                    constant = declarator is not None and declarator.type == "variable_declarator" and _is_const(declarator)
                    node = _bare(declarator.child_by_field_name("value")) if constant and declarator is not None else None
                if node is None or node.type != "new_expression" or not self.sdk_class(
                    node.child_by_field_name("constructor"), module
                ):
                    return False
        self._follow(trail, self.makers, (module.path, name))
        return True

    def sdk_class(self, node: Node | None, file: ts_scope.File) -> bool:
        """Whether ``node`` is the SDK's own class: imported, or taken from the
        actual package by the runner's loader."""
        node = _bare(node)
        if node is None or node.type != "identifier" or _CLASS not in file.source:
            return False
        imported = next((i for i in file.imports if i.local == _text(node) and i.specifier in SDK), None)
        if imported is not None:
            return (
                imported == _import(file, _text(node)) and imported.imported == _CLASS
                and self.load(file.path, imported.specifier or "") == ""
            )
        binding = file.binding_of(node)
        if binding is None or binding.parent is None:
            return False
        entry = binding.parent if binding.parent.type == "pair_pattern" else binding
        taken = _text(binding) if entry == binding else _text(entry.child_by_field_name("key") or entry)
        pattern = entry.parent
        declarator = pattern.parent if pattern is not None and pattern.type == "object_pattern" else None
        if taken != _CLASS or declarator is None or declarator.type != "variable_declarator" or not _is_const(declarator):
            return False
        return self.actual(declarator.child_by_field_name("value"), file)

    def actual(self, value: Node | None, file: ts_scope.File) -> bool:
        """Whether ``value`` is the SDK package as it is (``jest.requireActual``).
        Read from the text: the grammar splits a call with ``typeof import()``
        type arguments into comparisons."""
        match = _ACTUAL.match(_text(value)) if value is not None else None
        return (
            match is not None and match["spec"] in SDK and match["runner"] in self.api_of(file).objects  # type: ignore[attr-defined]
            and self.load(file.path, match["spec"]) == ""
        )

    def api_of(self, file: ts_scope.File) -> object:
        if file.path not in self._apis:
            self._apis[file.path] = self.api(file)
        return self._apis[file.path]

    def home(
        self, name: str, file: ts_scope.File, trail: set[str] | None = None, depth: int = 0
    ) -> tuple[ts_scope.File, str] | None:
        """The module declaring what ``name`` means in ``file``, and its name
        there, through named re-exports, whose modules are added to ``trail``."""
        imported = _import(file, name)
        if imported is None:
            bound = _binding(file, name)
            return (file, name) if bound is not None and _at_top(bound) else None
        if imported.imported in (None, "=", "default") or not imported.specifier:
            return None
        return self._exported(file, imported.specifier, imported.imported or "", trail if trail is not None else set(), depth)

    def _exported(
        self, file: ts_scope.File, spec: str, name: str, trail: set[str], depth: int
    ) -> tuple[ts_scope.File, str] | None:
        target = self.load(file.path, spec)
        if not target or depth > 8 or not target.endswith(_CODE):
            return None
        module = self.files.file(target, self.texts.get(target))
        if module is None:
            return None
        trail.add(module.path)
        for node in module.root.named_children:
            if node.type != "export_statement":
                continue
            source = node.child_by_field_name("source")
            for clause in (c for c in node.named_children if c.type == "export_clause"):
                for entry in (c for c in clause.named_children if c.type == "export_specifier"):
                    inner, outer = entry.child_by_field_name("name"), entry.child_by_field_name("alias")
                    if inner is None or _text(outer or inner) != name:
                        continue
                    if source is None:
                        return self.home(_text(inner), module, trail, depth + 1)
                    onward = ts_mock_config.plain_string(source)
                    return self._exported(module, onward, _text(inner), trail, depth + 1) if onward else None
        bound = _binding(module, name)
        if bound is not None and _at_top(bound):
            return (module, name)
        found = {}
        for node in module.root.named_children:
            source = node.child_by_field_name("source") if node.type == "export_statement" else None
            if bound is None and source is not None and any(c.type == "*" for c in node.children):
                onward = ts_mock_config.plain_string(source)
                home = self._exported(module, onward, name, trail, depth + 1) if onward else None
                if home is not None:
                    found[home[0].path, home[1]] = home
        return next(iter(found.values())) if len(found) == 1 else None

    # --- the application -----------------------------------------------------

    @property
    def flow(self) -> "ts_live_content.Flow":
        """Follows the client, and what it holds, through the application."""
        if self._flow is None:
            from flag_cleanup import ts_live_content

            self._flow = ts_live_content.Flow(self)
        return self._flow

    def _application(self, file: ts_scope.File) -> None:
        """Every place where the application sets flags must not name the
        removed one, nor what holds it: a test calling such code would turn
        the flag on without spelling it. Flags a function is handed are
        followed to its callers. Nor may it replace what the client answers
        or, in a file that reaches the client, do anything but read what the
        client holds (:mod:`flag_cleanup.ts_live_content`)."""
        for node in cross_file_keys.walk(file.root):
            if node.type == "new_expression":
                if self.sdk_class(node.child_by_field_name("constructor"), file):
                    self._site(node, file, set())
                continue
            if node.type in ("assignment_expression", "augmented_assignment_expression", "call_expression"):
                self._rewritten(node, file)
                chosen = _bare(node.child_by_field_name("function"))
                if chosen is not None and chosen.type == "subscript_expression" and _property(chosen) is None:
                    owner = _bare(chosen.child_by_field_name("object"))
                    if owner is not None and owner.type == "identifier" and self.client(_text(owner), file):
                        raise _Unproven(node, f"{Path(file.path).name} calls a method of the client it chooses while it runs")
                continue
            if node.type == "object_pattern":
                self._taken_off(node, file)
                continue
            name = _property(node)
            if name != "init" and name not in _SETTERS and name not in _HELD:
                continue
            call = node.parent
            called = call is not None and call.type == "call_expression" and call.child_by_field_name("function") == node
            if name in _SETTERS:
                if not called or call is None:
                    raise _Unproven(node, f"{Path(file.path).name} takes `{name}` other than by calling it")
                self._site(call, file, set())
                continue
            if wt._in_type(node) or (
                name == "init" and (not called or call is None or not _init_sets(mock_stubs.ts_arguments(call)))
            ):
                continue
            owner = _bare(node.child_by_field_name("object"))
            ours = owner is not None and owner.type == "identifier" and self.client(_text(owner), file)
            if not ours and (self.elsewhere(owner, file, name) or not self._reaches(file.path)):
                continue
            if not called or call is None:
                raise _Unproven(node, f"{Path(file.path).name} takes `{name}` other than by calling it")
            if name == "init":
                self._site(call, file, set())
            else:
                self.flow.follow((call, file, "payload" if name in ("getPayload", "getDecryptedPayload") else "value"))

    def _taken_off(self, pattern: Node, file: ts_scope.File) -> None:
        """Refuse a pattern that takes a method which sets flags, or hands out
        what the client holds, off what may be the client."""
        for entry in _entries(pattern):
            name = _text(entry.child_by_field_name("key") or entry.child_by_field_name("left") or entry)
            if name != "init" and name not in _SETTERS and name not in _HELD:
                continue
            holder = pattern.parent
            source = holder.child_by_field_name("value") if holder is not None and holder.type == "variable_declarator" else None
            if self.other_source(source, file, name) or not self._reaches(file.path):
                continue
            raise _Unproven(entry, f"{Path(file.path).name} takes `{name}` other than by calling it")

    def _reaches(self, path: str) -> bool:
        """Whether a file may have the client: it loads it, or names the SDK,
        whose type a parameter or a property of it may have."""
        return path in self.modules or any(s in self.texts.get(path, "") for s in SDK) or self.reaching(path, self.modules)

    def loads_shared(self, starts: list[str], replaced: set[str]) -> bool:
        """Whether loading ``starts`` may load the module of a shared client.
        A module of ``replaced`` counts as not loaded, except where a file asks
        for the actual one, and not at all once a file loaded on the way undoes
        or changes module mocks."""
        shared = {module for module, _name in self.clients}
        seen, todo = set(starts), list(starts)
        while todo:
            path = todo.pop()
            if path in shared or len(seen) > _LIMIT:
                return True
            file = self.files.file(path, self.texts.get(path))
            if file is None or file.root.has_error or self.doubtful(file):
                return True
            if replaced and _CHANGES_MOCKS.search(file.source):
                return self.loads_shared(starts, set())
            actual = {m["spec"] for m in _LOADS_ACTUAL.finditer(file.source)}
            whole = len(_ACTUAL_WORDS.findall(file.source)) != len(list(_LOADS_ACTUAL.finditer(file.source)))
            for spec in dict.fromkeys(wt._loaded_specifiers(file.root, path)):
                target = self.load(path, spec)
                if target == "" or (target in replaced and not whole and spec not in actual) or (
                    target is None and self.outside(path, spec)
                ):
                    continue
                found = [target] if target else self.variants(path, spec)
                if not found and self.data(path, spec) is None:
                    return True
                new = {f for f in found if f.endswith(_CODE)} - seen
                seen |= new
                todo += new
        return False

    def _rewritten(self, node: Node, file: ts_scope.File) -> None:
        """Refuse a write that replaces what the client, or an object between
        a read and it, answers."""
        if node.type != "call_expression":
            target = _bare(node.child_by_field_name("left"))
            names = [_property(target)]
        elif (callee := mock_stubs.ts_callee(node)) in _WRITES_MEMBERS:
            arguments = mock_stubs.ts_arguments(node)
            target = arguments[0] if arguments else None
            if callee in ("Object.assign", "Object.defineProperties"):
                parts = [p for a in arguments[1:] for p in cross_file_keys.walk(a)]
                names = [self._spelled_label(p) for p in parts if p.type in ("pair", "method_definition", "shorthand_property_identifier")]
                whole = _bare(target)
                if whole is not None and whole.type == "identifier" and any(
                    (_bare(a) or a).type != "object" for a in arguments[1:]
                ) and self.client(_text(whole), file):
                    raise _Unproven(node, f"{Path(file.path).name} writes something it does not spell into the client")
            else:
                names = [ts_mock_config.plain_string(arguments[1]) if len(arguments) > 1 else None]
        else:
            return
        if _READS.intersection(n for n in names if n) or (
            self.accessors.intersection(n for n in names if n) and self._from_route(target, file)
        ):
            raise _Unproven(node, f"{Path(file.path).name} replaces one of the client's methods")

    @staticmethod
    def _spelled_label(entry: Node) -> str | None:
        """:func:`_label`, and the literal of a computed one (``["isOn"]``)."""
        name = entry.child_by_field_name("name" if entry.type == "method_definition" else "key")
        if name is not None and name.type == "computed_property_name":
            return ts_mock_config.plain_string(_bare(_first(name)))
        return _label(entry)

    def _from_route(self, target: Node | None, file: ts_scope.File) -> bool:
        """Whether ``target`` starts from something a module between the reads
        and the SDK exports."""
        root = _root(target)
        if root is None or root.type != "identifier":
            return False
        for imported in file.imports:
            if imported.local == _text(root) and imported.specifier:
                home = self.home(imported.local, file)
                if self.load(file.path, imported.specifier) in self.modules or (home is not None and home[0].path in self.modules):
                    return True
        return False

    def elsewhere(self, owner: Node | None, file: ts_scope.File, method: str) -> bool:
        """Whether ``owner``, which ``method`` is called on, is shown to be
        something other than the client: an installed package's export, bare
        ``this``, or an object, a class or an instance written out where it is
        declared, with a ``method`` of its own. A member of ``this`` is not:
        a class that wraps the client keeps it there."""
        owner = _bare(owner)
        root = _root(owner)
        if owner is None or root is None:
            return False
        if root.type in ("this", "super"):
            return root == owner
        if root.type == "new_expression":
            return root == owner and self._other_class(root.child_by_field_name("constructor"), file, method)
        if root.type != "identifier":
            return False
        imported = _import(file, _text(root))
        if imported is not None and self.of_package(imported, file):
            return True
        home = self.home(_text(root), file)
        if root != owner or home is None:
            return False
        module, name = home
        if _function(module, name) is not None or ts_scope.top_declarations(module.root, ("class_declaration",), name):
            return True
        declarator = _const(module, name)
        value = _bare(declarator.child_by_field_name("value")) if declarator is not None else None
        if value is None:
            return False
        if value.type == "new_expression":
            return self._other_class(value.child_by_field_name("constructor"), module, method)
        return value.type == "object" and self._own_method(_entries(value), module, method)

    def of_package(self, imported: ts_scope.Import, file: ts_scope.File) -> bool:
        """Whether an import comes from an installed package that is not the SDK."""
        spec = imported.specifier
        if not spec or _of_sdk(spec):
            return False
        target = self.load(file.path, spec)
        return target == "" or (target is None and self.outside(file.path, spec))

    @staticmethod
    def _own_method(members: list[Node], file: ts_scope.File, method: str) -> bool:
        """Whether an object or a class body writes ``method`` out as a
        function, and nothing in it may put another in its place."""
        found = False
        for member in members:
            if member.type == "spread_element":
                return False
            if member.type in ("public_field_definition", "field_definition"):
                name = _text(member.child_by_field_name("name") or member.child_by_field_name("property") or member)
            elif member.type in ("pair", "method_definition", "shorthand_property_identifier"):
                label = _label(member)
                if label is None or label == "__proto__":
                    return False
                name = label
            else:
                continue
            if name != method:
                continue
            value = _bare(member.child_by_field_name("value"))
            found = (
                (member.type == "method_definition" and not any(c.type in ("get", "set") for c in member.children))
                or (value is not None and value.type in _FUNCTIONS)
                or (member.type == "shorthand_property_identifier" and _function(file, name) is not None)
            )
            if not found:
                return False
        return found

    def _other_class(self, made: Node | None, file: ts_scope.File, method: str, depth: int = 0) -> bool:
        """Whether an instance of the class ``made`` has a ``method`` that is
        shown not to be the client's: the class writes it out, or it, or what
        it extends, is a global's or an installed package's."""
        made = _bare(made)
        if made is None or made.type != "identifier" or depth > 4 or self.sdk_class(made, file):
            return False
        name = _text(made)
        if not _bindings(file, name):
            return True
        imported = _import(file, name)
        if imported is not None and self.of_package(imported, file):
            return True
        home = self.home(name, file)
        declared = ts_scope.top_declarations(home[0].root, ("class_declaration",), home[1]) if home is not None else []
        if home is None or len(declared) != 1:
            return False
        body = declared[0].child_by_field_name("body")
        if body is not None and self._own_method(_entries(body), home[0], method):
            return True
        heritage = next((c for c in declared[0].named_children if c.type == "class_heritage"), None)
        clause = next((c for c in heritage.named_children if c.type == "extends_clause"), heritage) if heritage is not None else None
        return clause is not None and self._other_class(_first(clause), home[0], method, depth + 1)

    def other_source(self, source: Node | None, file: ts_scope.File, method: str) -> bool:
        """Whether ``source``, which a pattern takes ``method`` off, is shown to
        be something other than the client: as in :meth:`elsewhere`, or an
        installed package loaded there."""
        source = _bare(source)
        if source is None:
            return False
        if source.type != "call_expression":
            return self.elsewhere(source, file, method)
        given = mock_stubs.ts_arguments(source)
        spec = ts_mock_config.plain_string(given[0]) if len(given) == 1 else None
        if spec is None or mock_stubs.ts_callee(source) not in ("require", "import") or _of_sdk(spec):
            return False
        target = self.load(file.path, spec)
        return target == "" or (target is None and self.outside(file.path, spec))

    def _site(self, site: Node, file: ts_scope.File, seen: set[tuple[str, str]]) -> None:
        """One call that sets flags, or that hands them to one that does."""
        top = _top_statement(site)
        if top is not None:
            self.keyless(top, file, set())
        for function, bound in self._handed(mock_stubs.ts_arguments(site), file):
            name = self._named(function)
            if name is None:
                raise _Unproven(site, f"where {Path(file.path).name} takes the flags it sets from is not followed")
            self.setters.setdefault((file.path, name), set()).add(_place(function, bound))
            if (file.path, name) in seen or len(seen) > 50:
                continue
            seen.add((file.path, name))
            self._callers(file, name, seen)

    def _handed(self, values: list[Node], file: ts_scope.File) -> list[tuple[Node, Node]]:
        """The functions whose parameters ``values`` come from, each with the
        parameter's name. What is met on the way is kept in ``set_from``."""
        found: list[tuple[Node, Node]] = []
        done: set[tuple[int, int | bool]] = set()
        todo: list[tuple[Node, Node | bool]] = [(value, True) for value in values]
        while todo:
            node, way = todo.pop()
            place = (node.id, way if isinstance(way, bool) else way.id)
            if place in done:
                continue
            done.add(place)
            self.set_from.append((node, file, way))
            function = _bare(node.child_by_field_name("function")) if node.type == "call_expression" else None
            if function is not None and _property(function) in _NEUTRAL:
                continue  # what the client holds already
            if node.type in ("identifier", "shorthand_property_identifier") and not wt._in_type(node):
                bindings = _bindings(file, _text(node))
                for bound in _meant(node, bindings):
                    todo += [(v, way if v.parent is not None and v.parent.type in _KEEPS else False) for v in self._source(bound, found)]
                    todo += [(v, False) for v in _put_into(bound, bindings, file)]
                continue
            todo += [(child, _way(node, child, way)) for child in node.named_children]
        return found

    @staticmethod
    def _source(bound: Node, found: list[tuple[Node, Node]]) -> list[Node]:
        """What a binding of a name takes its value from; a parameter's
        function is added to ``found`` instead, when its caller chooses."""
        holder = _around(
            bound, _SCOPES | {"formal_parameters", "variable_declarator", "assignment_expression",
                              "augmented_assignment_expression", "for_in_statement", "program"}
        )
        if holder is None or holder.type == "program":
            return []
        if holder.type == "variable_declarator":
            value = holder.child_by_field_name("value")
        elif holder.type in ("assignment_expression", "augmented_assignment_expression", "for_in_statement"):
            value = holder.child_by_field_name("right")
        else:
            owner = holder.parent if holder.type == "formal_parameters" else holder
            if owner is None or owner.child_by_field_name("name") == bound:
                return []
            arguments = owner.parent
            call = arguments.parent if arguments is not None and arguments.type == "arguments" else None
            by = _bare(call.child_by_field_name("function")) if call is not None else None
            if by is None or _property(by) not in _HANDS_ITS_OWN:
                found.append((owner, bound))
                return []
            value = by.child_by_field_name("object")
        return [value] if value is not None else []

    @staticmethod
    def _named(function: Node) -> str | None:
        """The name of a function declared at the top of its file."""
        holder = function if function.type == "function_declaration" else function.parent
        if holder is None or holder.type not in ("function_declaration", "variable_declarator"):
            return None
        name = holder.child_by_field_name("name")
        return _text(name) if name is not None and name.type == "identifier" and _at_top(name) else None

    def _callers(self, declaring: ts_scope.File, name: str, seen: set[tuple[str, str]]) -> None:
        """Every application call of a function that sets what it is handed."""
        if _default_export(declaring, name):
            raise _Unproven(None, f"{Path(declaring.path).name} exports `{name}`, which sets the flags it is given, without a name")
        word = re.compile(rf"(?<![\w$]){re.escape(name)}(?![\w$])")
        for path in self.every:
            if not word.search(self.texts.get(path, "")) or "/__mocks__/" in path or self.test_code(path):
                continue
            file = self._file(path)
            locals_ = {
                i.local for i in file.imports
                if i.imported == name and not i.type_only and (h := self.home(i.local, file)) is not None
                and (h[0].path, h[1]) == (declaring.path, name)
            }
            if path == declaring.path:
                locals_.add(name)
            for node in cross_file_keys.walk(file.root):
                if node.type == "export_specifier" and _text(node.child_by_field_name("name") or node) == name and (
                    node.child_by_field_name("alias") is not None
                ):
                    raise _Unproven(node, f"{Path(path).name} exports `{name}` under another name")
                if node.type in ("member_expression", "subscript_expression"):
                    if _property(node) != name:
                        continue
                elif node.type not in ("identifier", "shorthand_property_identifier") or _text(node) not in locals_ or (
                    wt._in_type(node) or _binds(node)
                ):
                    continue
                call = node.parent
                if call is None or call.type != "call_expression" or call.child_by_field_name("function") != node:
                    raise _Unproven(node, f"{Path(path).name} hands `{name}` on, which sets the flags it is given")
                self._site(call, file, seen)

    def keyless(self, node: Node, file: ts_scope.File, seen: set[tuple[str, str]]) -> None:
        """No declaration ``node`` leans on names the removed flag or its holder."""
        todo = [(node, file)]
        while todo:
            node, file = todo.pop()
            for part in cross_file_keys.walk(node):
                if part.type in ("string", "template_string") and self.key.lower() in self.unescape(_text(part)).lower():
                    raise _Unproven(part, f"{Path(file.path).name} names the removed flag where flags are set or taken")
                if part.type not in ("identifier", "property_identifier", "shorthand_property_identifier", "type_identifier"):
                    continue
                name = _text(part)
                if name in self.names or (name in self.holders and part.type != "type_identifier" and not wt._in_type(part)):
                    raise _Unproven(part, f"{Path(file.path).name} uses what holds the removed flag where flags are set or taken")
                if part.type in ("property_identifier", "type_identifier") or wt._in_type(part) or (file.path, name) in seen:
                    continue
                seen.add((file.path, name))
                if len(seen) > _LIMIT:
                    raise _Unproven(part, f"what {Path(file.path).name} sets flags from is not followed")
                imported = next((i for i in file.imports if i.local == name), None)
                if imported is None:
                    bound = _binding(file, name)
                    declared = _top_statement(bound) if bound is not None and _at_top(bound) else None
                    if declared is not None and declared != node:
                        todo.append((declared, file))
                    continue
                target = self.load(file.path, imported.specifier) if imported.specifier else None
                if target == "" or imported.type_only:
                    continue
                home = self.home(name, file)
                if home is not None:
                    declared = _top_statement(_binding(home[0], home[1]))
                    if home[1] in self.holders | self.names:
                        raise _Unproven(part, f"{Path(file.path).name} uses what holds the removed flag where flags are set or taken")
                    if declared is not None and (home[0].path, home[1]) not in seen:
                        seen.add((home[0].path, home[1]))
                        todo.append((declared, home[0]))
                    continue
                files = [target] if target else self.variants(file.path, imported.specifier or "")
                texts = [self.texts.get(f) for f in files] or [self.data(file.path, imported.specifier or "")]
                if any(text is None or self.spelled(text) for text in texts):
                    raise _Unproven(part, f"what `{name}` in {Path(file.path).name} holds is not followed")

    def spelled(self, text: str) -> bool:
        """Whether ``text`` names the flag, a name declared for it or its holder."""
        return self.holds_key(text) or any(
            re.search(rf"(?<![\w$]){re.escape(w)}(?![\w$])", text) for w in (*self.names, *self.holders)
        )


    def holds_key(self, text: str) -> bool:
        """Whether ``text`` has the key, as it is or with escapes in it."""
        return self.key.lower() in text.lower() or ("\\" in text and self.key.lower() in self.unescape(text).lower())


class _File:
    """One test, helper or setup file."""

    def __init__(self, judge: Judge, file: ts_scope.File, helpers: set[str]) -> None:
        self.on = judge
        self.file = file
        self.helpers = helpers
        self.api = judge.api_of(file)
        self.answers = judge.accessors | _READS
        self.mocked = [m for m in judge.mocks(file, self.api) if m[2] not in _UNMOCKS]
        #: Names holding an SDK instance or a function making one, and every
        #: other name bound from a module between the reads and the SDK.
        self.clients: set[str] = set()
        self.bound: set[str] = set()
        #: The application's functions that set what they are handed, by name.
        self.setting: dict[str, set[int]] = {}
        for (_module, name), places in judge.setters.items():
            self.setting.setdefault(name, set()).update(places)
        self._used: dict[str, list[Node]] | None = None
        self._with: bool | None = None
        self._shared: bool | None = None

    def judge(self) -> None:
        self._unspelled()
        self._loads()
        self._holding()
        for home in self.on.flow.functions:
            self._content_of(home)
        for node in cross_file_keys.walk(self.file.root):
            handler = getattr(self, "_on_" + node.type, None)
            if handler is not None:
                handler(node)
        for call, arguments, method in self.mocked:
            self._module_mock(call, arguments, method)

    # --- the key cannot occur ------------------------------------------------

    def _unspelled(self) -> None:
        source = self.file.source
        if self.on.key.lower() in source.lower():
            raise _Unproven(None, "it spells the removed key")
        for name in sorted(self.on.names):
            if re.search(rf"(?<![\w$]){re.escape(name)}(?![\w$])", source):
                raise _Unproven(None, f"it names `{name}`, declared for the removed key")

    def _loads(self) -> None:
        """What the file loads: another test file is judged the same way, a
        data file must not spell the key, and an unknown module refuses."""
        for spec in dict.fromkeys(wt._loaded_specifiers(self.file.root, self.file.path)):
            target = self.on.load(self.file.path, spec)
            if target == "" or (target is None and self.on.outside(self.file.path, spec)):
                if spec.removeprefix("node:") in _OUTSIDE or (_FAKES.search(spec) and not self._mocks_only(spec)):
                    raise _Unproven(None, f"it loads `{spec}`")
                continue
            if target is not None and target.endswith(_CODE):
                if target != self.file.path and self.on.test_code(target):
                    self.helpers.add(target)
                continue
            files = self.on.variants(self.file.path, spec) if target is None else []
            if files and not any(self.on.spelled(self.on.texts.get(f, self.on.key)) or f in self.on.modules for f in files):
                continue
            data = self.on.data(self.file.path, spec)
            if data is None or self.on.holds_key(data):
                raise _Unproven(None, f"what `{spec}` holds may name the removed flag")
        for imported in self.file.imports:
            if imported.type_only or not imported.specifier:
                continue
            target = self.on.load(self.file.path, imported.specifier)
            if target and target.endswith(_CODE) and not self.on.test_code(target):
                self._taken(imported, target)

    def _mocks_only(self, spec: str) -> bool:
        """Whether a package named like a mock is loaded only as another
        package's stand-in (``jest.mock("x", () => require("x/jest/mock"))``)."""
        head = "/".join(spec.split("/")[: 2 if spec.startswith("@") else 1])
        return any(
            arguments and (named := wt._mock_specifier(arguments[0])) is not None
            and named not in SDK and (named == head or named.startswith(head + "/"))
            for _call, arguments, _method in self.mocked
        ) and not any(i.specifier == spec for i in self.file.imports)

    def _taken(self, imported: ts_scope.Import, target: str) -> None:
        """A value taken from the application: a function,
        a class or a component runs its code; anything else must not hold the
        key. None may come from a module with an answer of its own."""
        home = self.on.home(imported.local, self.file)
        if (home[1] if home is not None else imported.imported) in self.on.holders:
            for use in self._uses(imported.local):
                parent = use.parent
                holds = parent is not None and parent.child_by_field_name("object") == use
                if not holds or parent is None or _property(parent) is None or self._written(use):
                    raise _Unproven(use, f"it takes `{_text(use)}` whole, which holds the removed key")
            return
        if home is None:
            if self.on.spelled(self.on.texts.get(target, "")):
                raise _Unproven(None, f"`{imported.local}` comes from a module naming the removed flag")
            return
        module, declared = home
        if module.path not in self.on.modules:
            for name, value in self.on._definitions(module):
                if not self.on.direct(value, module):
                    raise _Unproven(None, f"`{imported.local}` comes from a module with a `{name}` of its own")
        if _function(module, declared) is None and not ts_scope.top_declarations(
            module.root, ("class_declaration", "abstract_class_declaration"), declared
        ) and (module.path, declared) not in self.on.clients:
            statement = _top_statement(_binding(module, declared))
            if statement is not None:
                self.on.keyless(statement, module, set())

    def _uses(self, name: str) -> list[Node]:
        if self._used is None:
            self._used = {}
            for n in cross_file_keys.walk(self.file.root):
                if n.type in ("identifier", "shorthand_property_identifier") and not wt._in_type(n) and not _binds(n):
                    self._used.setdefault(_text(n), []).append(n)
        return self._used.get(name, [])

    def _loads_shared(self) -> bool:
        """Whether the file, or a setup file run before it, may load the module
        of a client the application shares. One that loads only the function
        making a client has clients of its own, and what those take from the
        network reaches no read. A module the file replaces for good is not
        loaded (:meth:`_stands_in`)."""
        if self._shared is None:
            replaced = {
                target for call, arguments, method in self.mocked
                if self._stands_in(call, arguments, method) and (spec := wt._mock_specifier(arguments[0])) is not None
                and (target := self.on.load(self.file.path, spec))
            }
            setups = [p for p in self.on.every if wt._setup_file(p, self.on.setups or frozenset())]
            self._shared = self.on.loads_shared([self.file.path, *setups], replaced)
        return self._shared

    def _stands_in(self, call: Node, arguments: list[Node], method: str) -> bool:
        """Whether a module mock keeps the module from loading at all: a
        hoisted call, at the top of the file, whose factory is written out and
        neither is given nor asks for the module it replaces."""
        factory = _bare(arguments[1]) if len(arguments) == 2 else None
        if method != "mock" or factory is None or factory.type not in _FUNCTIONS or _parameters(factory):
            return False
        statement = call.parent
        if statement is None or statement.type != "expression_statement" or statement.parent != self.file.root:
            return False
        return not _ACTUAL_WORDS.search(_text(factory)) and not _LOADS.search(_text(factory))

    def _has_with(self) -> bool:
        if self._with is None:
            self._with = any(n.type == "with_statement" for n in cross_file_keys.walk(self.file.root))
        return self._with

    def _on_string(self, node: Node) -> None:
        written = _text(node)
        if "\\" in written and self.on.key.lower() in self.on.unescape(written).lower():
            raise _Unproven(node, "it spells the removed key")
        if _of_sdk(written[1:-1]) and node.type == "string" and not wt._in_type(node):
            self._sdk_named(node)

    def _sdk_named(self, node: Node) -> None:
        """Of the SDK a file may take its client, the provider and the hooks:
        anything else (``setPolyfills``, ``helpers``) may choose what a client
        loads. A mock of it is judged with the others."""
        statement = _around(node, _SCOPES | {"import_statement", "export_statement", "variable_declarator", "program"})
        taken: list[str | None] = [None]
        if statement is not None and statement.type == "import_statement":
            taken = [
                i.imported for i in self.file.imports
                if i.specifier is not None and _of_sdk(i.specifier) and not i.type_only and self._uses(i.local)
            ]
        elif statement is not None and statement.type == "export_statement":
            clauses = [c for c in statement.named_children if c.type == "export_clause"]
            if clauses:
                taken = [_text(e.child_by_field_name("name") or e) for c in clauses for e in _entries(c)]
        elif statement is not None and statement.type == "variable_declarator":
            pattern = statement.child_by_field_name("name")
            if pattern is not None and pattern.type == "object_pattern":
                taken = [_text(e.child_by_field_name("key") or e) for e in _entries(pattern)]
        if any(name is None or not _SDK_PARTS.fullmatch(name) for name in taken) and (
            not self._mock_call(node) and self._loads_shared()
        ):
            raise _Unproven(node, "it takes a part of the SDK that may choose what a client loads")

    def _mock_call(self, node: Node) -> bool:
        """Whether a specifier is the one a module mock, or its undoing, names."""
        call = node.parent.parent if node.parent is not None and node.parent.type == "arguments" else None
        return call is not None and (
            any(call == mock for mock, _arguments, _method in self.mocked)
            or _property(_bare(call.child_by_field_name("function"))) in _UNMOCKS
        )

    def _on_template_string(self, node: Node) -> None:
        self._on_string(node)
        if any(c.type == "template_substitution" for c in node.named_children):
            self._composed(node, self._pattern(node))

    def _on_binary_expression(self, node: Node) -> None:
        if not any(c.type == "+" for c in node.children):
            return
        up = node.parent
        while up is not None and up.type in wt._TRANSPARENT:
            up = up.parent
        if up is not None and up.type == "binary_expression" and any(c.type == "+" for c in up.children):
            return  # judged with the whole sum
        if not self._numeric(node):
            self._composed(node, self._pattern(node))

    def _on_augmented_assignment_expression(self, node: Node) -> None:
        right = node.child_by_field_name("right")
        if any(c.type == "+=" for c in node.children) and not self._numeric(right):
            self._composed(node, _ANY + self._pattern(right))

    def _composed(self, node: Node, pattern: str) -> None:
        if re.fullmatch(pattern, self.on.key, re.I) and not self._title(node):
            raise _Unproven(node, "a string put together here may be the removed key")

    def _title(self, node: Node) -> bool:
        """Whether ``node`` is only a test's title."""
        arguments = node.parent
        call = arguments.parent if arguments is not None and arguments.type == "arguments" else None
        if call is None or mock_stubs.ts_arguments(call)[0] != node:
            return False
        function = call.child_by_field_name("function")
        while function is not None and function.type in ("member_expression", "call_expression"):
            function = function.child_by_field_name("object" if function.type == "member_expression" else "function")
        return function is not None and _text(function) in _TITLED

    def _pattern(self, node: Node | None, depth: int = 0) -> str:
        """A regular expression matching every string ``node`` may be."""
        node = _bare(node)
        if node is None or depth > 8:
            return _ANY
        if node.type == "string":
            return re.escape(self.on.unescape(_text(node)[1:-1]))
        if node.type == "template_string":
            inner = node.text or b""  # root-text-ok: offsets below are relative to this node's own bytes
            parts, at = [], 1
            for child in node.named_children:
                if child.type == "template_substitution":
                    start = child.start_byte - node.start_byte
                    parts.append(re.escape(self.on.unescape(inner[at:start].decode("utf-8", "replace"))))
                    parts.append(self._pattern(_first(child), depth + 1))
                    at = child.end_byte - node.start_byte
            parts.append(re.escape(self.on.unescape(inner[at:-1].decode("utf-8", "replace"))))
            return "".join(parts)
        if self._numeric(node):
            return _NUMBER
        if node.type == "binary_expression" and any(c.type == "+" for c in node.children):
            return self._pattern(node.child_by_field_name("left"), depth + 1) + self._pattern(
                node.child_by_field_name("right"), depth + 1
            )
        if node.type == "identifier":
            declarator = _const(self.file, _text(node))
            if declarator is not None:
                return self._pattern(declarator.child_by_field_name("value"), depth + 1)
        return _ANY

    def _numeric(self, node: Node | None, depth: int = 0) -> bool:
        node = _bare(node)
        if node is None or depth > 8:
            return False
        if node.type in ("number", "update_expression"):
            return True
        if node.type == "unary_expression":
            return any(c.type in ("-", "+", "~") for c in node.children)
        if node.type == "binary_expression":
            if any(c.type in ("-", "*", "/", "%", "**", "|", "&", "^", "<<", ">>", ">>>") for c in node.children):
                return True
            return any(c.type == "+" for c in node.children) and all(
                self._numeric(node.child_by_field_name(side), depth + 1) for side in ("left", "right")
            )
        if node.type == "call_expression":
            return mock_stubs.ts_callee(node) in ("Date.now", "performance.now", "Math.random")
        if node.type == "identifier":
            declarator = _const(self.file, _text(node))
            return declarator is not None and self._numeric(declarator.child_by_field_name("value"), depth + 1)
        return False

    def _on_for_in_statement(self, node: Node) -> None:
        if any(c.type == "in" for c in node.children) and not self._plain(node.child_by_field_name("right")):
            raise _Unproven(node, "it goes through the names of an object it did not write")

    def _plain(self, node: Node | None, depth: int = 0) -> bool:
        """Whether ``node`` is an object or array the file writes out itself."""
        node = _bare(node)
        if node is None or depth > 4:
            return False
        if node.type == "identifier":
            declarator = _const(self.file, _text(node))
            return declarator is not None and self._plain(declarator.child_by_field_name("value"), depth + 1)
        return node.type in ("object", "array") and all(
            c.type != "spread_element" or self._plain(_first(c), depth + 1) for c in _entries(node)
        )

    def _on_member_expression(self, node: Node) -> None:
        name = _property(node)
        owner = node.child_by_field_name("object")
        written = "".join(_text(owner).split()) if owner is not None else ""
        if written in ("process", "import.meta", "globalThis.process", "Deno", "Bun") and name in ("env", "argv"):
            top = node.parent if node.parent is not None and node.parent.child_by_field_name("object") == node else node
            if top.parent is None or wt._write_target(top.parent) != top:
                raise _Unproven(node, "it takes a value from outside the checkout")
        call = node.parent if node.parent is not None and node.parent.type == "call_expression" else None
        called = call is not None and call.child_by_field_name("function") == node
        if written in ("Object", "Reflect"):
            arguments = mock_stubs.ts_arguments(call) if called and call is not None else []
            if name in _REWRITES or written == "Reflect" or (
                name in _ENUMERATES and (name == "fromEntries" or not arguments or not self._plain(arguments[0]))
            ):
                raise _Unproven(node, f"`{written}.{name}` may copy, change or list what holds the removed flag")
        if name in _COMPOSES:
            raise _Unproven(node, f"`{name}` may put the removed key together")
        if name in ("prototype", "__proto__", "constructor"):
            raise _Unproven(node, f"it reaches for a `{name}`")
        if name in _UNREAD:
            raise _Unproven(node, f"`{name}` is not read")
        if name == _REFRESHES and self._loads_shared():
            raise _Unproven(node, f"`{name}` takes flags from the network")
        if name in _HELD and (not called or call is None or not _only_looked_at(call)):
            raise _Unproven(node, f"what `{name}` returns is the client's own, and is not only read here")
        if name in _SETS and not (name == "init" and self.on.elsewhere(owner, self.file, name)):
            if not called or call is None:
                raise _Unproven(node, f"`{name}` is taken other than by a call")
            self._sets(_SETS[name], mock_stubs.ts_arguments(call), node)
        if name in self.setting and not self.on.elsewhere(owner, self.file, name or ""):
            self._hands(node, self.setting[name])
        if name in self.answers and called and call is not None:
            arguments = mock_stubs.ts_arguments(call)
            if arguments and not self._other_key(arguments[0], reading=True):
                raise _Unproven(call, "the key it reads cannot be told")

    _on_subscript_expression = _on_member_expression

    def _on_identifier(self, node: Node) -> None:
        name = _text(node)
        if _binds(node) or wt._in_type(node):
            return
        if name in _COMPOSING_GLOBALS:
            raise _Unproven(node, f"`{name}` may put the removed key together")
        if name == "Proxy":
            raise _Unproven(node, "a proxy may answer for every flag")
        imported = next((i for i in self.file.imports if i.local == name), None) if self.setting else None
        if imported is not None and not imported.type_only:
            home = self.on.home(name, self.file)
            places = self.on.setters.get((home[0].path, home[1])) if home is not None else self.setting.get(imported.imported or "")
            if places:
                self._hands(node, places)
        if name in self.clients:
            self._client_use(node)
        elif name in self.bound:
            self._route_use(node)
        elif self.on.sdk_class(node, self.file):
            parent = node.parent
            if parent is None or parent.type not in ("new_expression", "pair_pattern"):
                raise _Unproven(node, "it uses the SDK's class other than to make a client")

    _on_shorthand_property_identifier = _on_identifier

    def _content_of(self, home: tuple[str, str]) -> None:
        """What an application function returns of the client's own content is
        only read, as what the client returns itself."""
        flow = self.on.flow
        if flow.takes_whole(self.file.path, flow.functions[home]):
            raise _Unproven(None, f"it takes the module of `{home[1]}`, which returns what the client holds, as an object")
        for call in flow.calls(home, self.file):
            if not _only_looked_at(call):
                raise _Unproven(call, f"what `{home[1]}` returns is the client's own, and is not only read here")

    def _hands(self, node: Node, places: set[int]) -> None:
        """An application function that sets the flags it is handed is called
        with keys that can be told, as the client's own setters are, unless the
        only clients here are the file's own."""
        if not self._loads_shared():
            return
        call = node.parent
        if call is None or call.type != "call_expression" or call.child_by_field_name("function") != node:
            raise _Unproven(node, f"it hands `{_text(node)}` on, which sets the flags it is given")
        arguments = mock_stubs.ts_arguments(call)
        given = [a for at, a in enumerate(arguments) if at in places or any(-1 - p <= at for p in places if p < 0)]
        if any(a.type == "spread_element" for a in arguments) or not all(self._told(a) for a in given):
            raise _Unproven(call, f"the flags it hands to `{_text(node)}` cannot be told")

    def _told(self, node: Node | None, depth: int = 0) -> bool:
        """Whether every string in ``node``, a key or a value holding keys, can
        be told, and none is the removed one."""
        if self._other_key(node):
            return True
        value = self._value(node)
        if value is None or depth > 6:
            return False
        if value.type in ("true", "false", "null", "undefined") or _text(value) == "undefined":
            return True
        if value.type == "array":
            return all(self._told(e, depth + 1) for e in _entries(value))
        if value.type == "new_expression" and _text(value.child_by_field_name("constructor") or value) in ("Map", "Set"):
            return all(self._told(e, depth + 1) for e in mock_stubs.ts_arguments(value))
        if value.type != "object":
            return False
        for entry in _entries(value):
            if entry.type == "spread_element":
                told = self._told(_first(entry), depth + 1)
            elif entry.type == "pair":
                computed = entry.child_by_field_name("key")
                told = (_label(entry) is not None or (computed is not None and self._other_key(_first(computed)))) and (
                    self._told(entry.child_by_field_name("value"), depth + 1)
                )
            else:
                told = entry.type == "shorthand_property_identifier" and self._told(entry, depth + 1)
            if not told:
                return False
        return True

    def _on_new_expression(self, node: Node) -> None:
        if self.on.sdk_class(node.child_by_field_name("constructor"), self.file):
            self._sets("constructor", mock_stubs.ts_arguments(node), node)

    # --- the client keeps answering by key -----------------------------------

    def _holding(self) -> None:
        """Sort the names bound from the modules between the reads and the SDK."""
        for imported in self.file.imports:
            if imported.type_only or not imported.specifier:
                continue
            target = self.on.load(self.file.path, imported.specifier)
            if not target:
                continue
            home = self.on.home(imported.local, self.file)
            if home is not None and home[1] in self.on.holders:
                continue
            if home is not None and self.on.client(imported.local, self.file):
                self.clients.add(imported.local)
            elif target in self.on.modules or (home is not None and home[0].path in self.on.modules):
                self.bound.add(imported.local)
        for node in cross_file_keys.walk(self.file.root):
            if node.type == "variable_declarator":
                left, right = node.child_by_field_name("name"), node.child_by_field_name("value")
            elif node.type == "assignment_expression":
                left, right = node.child_by_field_name("left"), node.child_by_field_name("right")
            else:
                continue
            value = _bare(right)
            if value is None or not self.on.makes(value, self.file):
                continue
            if left is None or left.type != "identifier":
                raise _Unproven(node, "it keeps a client where its uses are not followed")
            self.clients.add(_text(left))

    def _client_use(self, node: Node) -> None:
        """A client may have a known method called, be handed to application
        code, to ``expect`` or to a spy, or be bound to its own method."""
        name = _text(node)
        parent = node.parent
        while parent is not None and parent.type in wt._TRANSPARENT:
            node, parent = parent, parent.parent
        if parent is None:
            return
        if parent.type == "assignment_expression" and parent.child_by_field_name("left") == node:
            value = _bare(parent.child_by_field_name("right"))
            if value is not None and self.on.makes(value, self.file):
                return
            raise _Unproven(node, "it puts something else in the client's place")
        if parent.type == "member_expression" and parent.child_by_field_name("object") == node:
            method = _property(parent)
            outer = parent.parent
            if outer is not None and method in _READS | _NEUTRAL | {_REFRESHES} | set(_SETS):
                if outer.type == "call_expression" and outer.child_by_field_name("function") == parent:
                    return
                if method in _READS and _property(outer) == "bind":
                    bound = outer.parent
                    given = mock_stubs.ts_arguments(bound) if bound is not None and bound.type == "call_expression" else []
                    if len(given) == 1 and _text(given[0]) == name:
                        return
            raise _Unproven(node, f"`{method}` of the client is not known, or not called")
        call = parent.parent if parent.type == "arguments" else None
        if call is not None and call.type == "call_expression":
            function = call.child_by_field_name("function")
            if self.api.method(call) == "spyOn":  # type: ignore[attr-defined]
                return  # `_on_call_expression`
            if _property(function) == "bind" or mock_stubs.ts_callee(call) == "expect":
                return
            if function is not None and function.type == "identifier":
                home = self.on.home(_text(function), self.file)
                if home is not None and home[0].path != self.file.path and not self.on.test_code(home[0].path):
                    given = _entries(parent)
                    if any(a.type == "spread_element" for a in given):
                        raise _Unproven(node, "it hands the client on")
                    self.on.flow.given(function, given.index(node), self.file)
                    return
        raise _Unproven(node, "it hands the client on")

    def _route_use(self, node: Node) -> None:
        """Anything else those modules export may be called, rendered or read."""
        parent = node.parent
        if parent is None or parent.type in ("jsx_opening_element", "jsx_closing_element", "jsx_self_closing_element"):
            return
        if parent.type == "call_expression" and parent.child_by_field_name("function") == node:
            return
        if parent.type in ("member_expression", "subscript_expression") and parent.child_by_field_name("object") == node:
            if _property(parent) is not None and not self._written(node):
                return
        raise _Unproven(node, f"it uses `{_text(node)}` other than by calling, rendering or reading it")

    def _on_call_expression(self, node: Node) -> None:
        method = self.api.method(node)  # type: ignore[attr-defined]
        arguments = mock_stubs.ts_arguments(node)
        function = _bare(node.child_by_field_name("function"))
        if function is not None and function.type == "subscript_expression" and _property(function) is None:
            if not self._plain(function.child_by_field_name("object")):
                raise _Unproven(node, "it calls a method it chooses while it runs")
        if method in ("spyOn", "replaceProperty", "method", "getter", "setter"):
            name = ts_mock_config.plain_string(arguments[1]) if len(arguments) > 1 else None
            client = _bare(arguments[0]) if arguments else None
            on_client = client is not None and client.type == "identifier" and _text(client) in self.clients
            if name is None or name in self.answers or (
                on_client and (method != "spyOn" or name not in _NEUTRAL | {_REFRESHES})
            ):
                raise _Unproven(node, "it may replace what the client answers")
        elif method in ("requireMock", "importMock", "createMockFromModule", "genMockFromModule", "enableAutomock"):
            raise _Unproven(node, f"`{method}` is not followed")

    def _answering(self, node: Node, name: str | None, value: Node | None) -> None:
        """An entry named like an accessor may stand in for the client: only
        the client's own answer, taken apart from what it was read from, may."""
        if name not in self.answers:
            return
        value = _bare(value)
        if value is not None and value.type in ("identifier", "shorthand_property_identifier"):
            bound = _bindings(self.file, _text(value))
            declarator = _around(bound[0], frozenset({"variable_declarator"}) | _SCOPES) if len(bound) == 1 else None
            pattern = declarator.child_by_field_name("name") if declarator is not None else None
            held = _bare(declarator.child_by_field_name("value")) if declarator is not None else None
            if (
                declarator is not None and declarator.type == "variable_declarator" and pattern is not None
                and pattern.type == "object_pattern" and held is not None and held.type == "member_expression"
            ):
                return
        elif value is not None and self.on.direct(value, self.file):
            return
        raise _Unproven(node, f"it has a `{name}` of its own")

    def _on_pair(self, node: Node) -> None:
        self._answering(node, _label(node), node.child_by_field_name("value"))
        if _label(node) in _UNREAD:
            raise _Unproven(node, f"`{_label(node)}` is not read")

    def _on_method_definition(self, node: Node) -> None:
        self._answering(node, _label(node), None)

    def _on_public_field_definition(self, node: Node) -> None:
        self._answering(node, _text(node.child_by_field_name("name") or node), None)

    _on_field_definition = _on_public_field_definition

    def _on_object(self, node: Node) -> None:
        for entry in _entries(node):
            if entry.type == "shorthand_property_identifier":
                self._answering(entry, _text(entry), entry)
                if _text(entry) in _UNREAD:
                    raise _Unproven(entry, f"`{_text(entry)}` is not read")

    def _on_object_pattern(self, node: Node) -> None:
        for entry in _entries(node):
            name = _text(entry.child_by_field_name("key") or entry)
            holder = node.parent
            source = holder.child_by_field_name("value") if holder is not None and holder.type == "variable_declarator" else None
            if name in _UNREAD | _HELD | {_REFRESHES} or (name in _SETS and name != "init") or (
                name == "init" and self._loads_shared() and not self._of_others(source)
            ):
                raise _Unproven(entry, f"it takes `{name}` off what may be the client")
            if name in self.setting:
                declarator = node.parent
                value = declarator.child_by_field_name("value") if declarator is not None else None
                if value is not None and re.search(r"(?:require|import|Actual)\s*\(", _text(value)):
                    raise _Unproven(entry, f"it takes `{name}`, which sets the flags it is given, off its module")

    def _of_others(self, source: Node | None) -> bool:
        """Whether a pattern takes its names off a package or a global."""
        root = _root(source)
        if root is None or root.type != "identifier":
            return root is not None and root.type == "call_expression" and self.on.other_source(root, self.file, "")
        if _bindings(self.file, _text(root)):
            imported = _import(self.file, _text(root))
            return imported is not None and self.on.of_package(imported, self.file)
        return _text(root) not in ("window", "globalThis", "self", "global")

    def _on_assignment_expression(self, node: Node) -> None:
        name = _property(_bare(node.child_by_field_name("left")))
        if name in self.answers or name in _UNREAD or name in _SETS:
            raise _Unproven(node, f"it replaces `{name}`")

    def _on_class_heritage(self, node: Node) -> None:
        if any(
            n.type == "identifier" and (self.on.sdk_class(n, self.file) or _text(n) in self.bound)
            for n in cross_file_keys.walk(node)
        ):
            raise _Unproven(node, "it extends the client's class")

    # --- flag maps -----------------------------------------------------------

    def _sets(self, how: str, arguments: list[Node], node: Node) -> None:
        first = arguments[0] if arguments else None
        if first is None:
            if how in ("options", "constructor") or (how == "init" and not self._loads_shared()):
                return
            raise _Unproven(node, "the flags it sets cannot be read" if how != "init" else "`init` takes flags from the network")
        if how == "map":
            self._map(first)
        elif how == "forced":
            made = self._value(first)
            if made is None or made.type != "new_expression" or _text(made.child_by_field_name("constructor") or made) != "Map":
                raise _Unproven(first, "the flags it forces cannot be read")
            given = mock_stubs.ts_arguments(made)
            for entry in _entries(self._literal(given[0], "array")) if given else ():
                pair = _bare(entry)
                key = _first(pair) if pair is not None and pair.type == "array" else None
                if not self._other_key(key):
                    raise _Unproven(entry, "the flags it forces cannot be read")
        else:
            options = how in ("options", "init")
            inside = "payload" if options else "features"
            entries = self._object_entries(first)
            if how == "init" and not any(_label(e) == inside for e in entries) and self._loads_shared():
                raise _Unproven(node, "`init` takes flags from the network")
            for entry in entries:
                if _label(entry) is None:
                    raise _Unproven(entry, "the payload it sets cannot be read")
                if _label(entry) != inside:
                    continue
                value = entry.child_by_field_name("value") if entry.type == "pair" else entry
                if value is None or not options:
                    self._map(value)
                else:
                    self._sets("payload", [value], node)

    def _map(self, node: Node | None) -> None:
        for entry in self._object_entries(node):
            if _label(entry) is not None:
                continue  # a name the file spells, so not the removed one
            computed = entry.child_by_field_name("key")
            if computed is None or not self._other_key(_first(computed)):
                raise _Unproven(entry, "a flag it sets cannot be told")

    def _object_entries(self, node: Node | None, depth: int = 0) -> list[Node]:
        found = []
        for entry in _entries(self._literal(node, "object")):
            if entry.type == "spread_element" and depth < 6:
                found += self._object_entries(_first(entry), depth + 1)
            else:
                found.append(entry)
        return found

    def _value(self, node: Node | None) -> Node | None:
        """What a name stands for, when it is a ``const`` nothing writes into."""
        node = _bare(node)
        for _ in range(6):
            if node is None or node.type not in ("identifier", "shorthand_property_identifier"):
                return node
            name = _text(node)
            declarator = _const(self.file, name)
            if declarator is None or not all(self._only_read(use) for use in self._uses(name)):
                return None
            node = _bare(declarator.child_by_field_name("value"))
        return None

    def _only_read(self, use: Node) -> bool:
        """Whether a use of a flag map leaves it as it was written: it is
        spread, handed to a setter or to ``expect``, or a member of it is read."""
        if self._written(use):
            return False
        parent = use.parent
        while parent is not None and parent.type in wt._TRANSPARENT:
            parent = parent.parent
        if parent is None or parent.type in ("spread_element", "pair", "object"):
            return parent is not None
        if parent.type in ("member_expression", "subscript_expression"):
            outer = parent.parent
            return outer is None or outer.type != "call_expression" or outer.child_by_field_name("function") != parent
        call = parent.parent if parent.type == "arguments" else None
        if call is None:
            return False
        return _property(call.child_by_field_name("function")) in _SETS or mock_stubs.ts_callee(call) == "expect" or (
            call.type == "new_expression"
        )

    @staticmethod
    def _written(use: Node) -> bool:
        chain = use
        while chain.parent is not None and (
            chain.parent.type in wt._TRANSPARENT or chain.parent.child_by_field_name("object") == chain
        ):
            chain = chain.parent
        return chain.parent is not None and wt._write_target(chain.parent) == chain

    def _literal(self, node: Node | None, kind: str) -> Node:
        value = self._value(node)
        if value is None or value.type != kind:
            raise _Unproven(node, "the flags it sets cannot be read")
        return value

    def _other_key(self, node: Node | None, reading: bool = False, depth: int = 0) -> bool:
        """Whether the key ``node`` can be told, and is not the removed one.
        :meth:`judge` shows that no string of the file is; this asks where the
        key comes from. Reading a flag sets none, so a parameter then only has
        to be one."""
        node = _bare(node)
        if node is None or depth > 6:
            return False
        if node.type in ("string", "number"):
            return True
        if node.type in ("template_string", "binary_expression"):
            return not re.fullmatch(self._pattern(node), self.on.key, re.I)
        if node.type in ("member_expression", "subscript_expression"):
            owner = _bare(node.child_by_field_name("object"))
            return owner is not None and owner.type == "identifier" and self._other_entry(_text(owner), _property(node))
        if node.type == "ternary_expression":
            return all(self._other_key(node.child_by_field_name(s), reading, depth + 1) for s in ("consequence", "alternative"))
        if node.type == "call_expression":
            function = _bare(node.child_by_field_name("function"))
            made = _function(self.file, _text(function)) if function is not None and function.type == "identifier" else None
            returned = _returns(made) if made is not None else None
            return bool(returned) and all(self._other_key(r, reading, depth + 1) for r in returned or ())
        if node.type != "identifier":
            return False
        binding = self.file.binding_of(node)
        if binding is None:  # a name several functions of the file declare
            meant = _meant(node, _bindings(self.file, _text(node)))
            alone = len(meant) == 1 and not self._has_with()
            binding = meant[0] if alone else None
        declarator = binding.parent if binding is not None else None
        if binding is None or declarator is None:
            return False
        if declarator.type == "variable_declarator":
            return _is_const(declarator) and self._other_key(declarator.child_by_field_name("value"), reading, depth + 1)
        function = _around(binding, _FUNCTIONS)
        names = _parameters(function) if function is not None else []
        if function is None or _text(node) not in names:
            return False
        return reading or self._every_call(function, names.index(_text(node)), depth)

    def _every_call(self, function: Node, at: int, depth: int) -> bool:
        """Whether every call of a function of this file passes another key."""
        holder = function if function.type == "function_declaration" else function.parent
        name = holder.child_by_field_name("name") if holder is not None and holder.type in (
            "function_declaration", "variable_declarator"
        ) else None
        if name is None or _function(self.file, _text(name)) != function:
            return False
        if _around(function, frozenset({"export_statement"})) is not None or re.search(
            rf"export\s*(?:default\b|\{{)[^}}]*(?<![\w$]){re.escape(_text(name))}(?![\w$])", self.file.source
        ):
            return False  # another file may call it
        for use in self._uses(_text(name)):
            call = use.parent
            if call is None or call.type != "call_expression" or call.child_by_field_name("function") != use:
                return False
            arguments = mock_stubs.ts_arguments(call)
            if len(arguments) <= at or any(a.type == "spread_element" for a in arguments) or not self._other_key(
                arguments[at], depth=depth + 1
            ):
                return False
        return True

    def _other_entry(self, local: str, entry: str | None) -> bool:
        """Whether an entry of the key's own enum or object is spelled there
        with another value."""
        home = self.on.home(local, self.file)
        if entry is None or home is None or home[1] not in self.on.holders or entry in self.on.names:
            return False
        statement = _top_statement(_binding(home[0], home[1]))
        values = []
        for node in cross_file_keys.walk(statement) if statement is not None else ():
            if node.type not in ("enum_assignment", "pair"):
                continue
            label = node.child_by_field_name("name" if node.type == "enum_assignment" else "key")
            if label is not None and _text(label).strip("'\"") == entry:
                values.append(ts_mock_config.plain_string(_bare(node.child_by_field_name("value"))))
        return len(values) == 1 and values[0] is not None and self.on.unescape(values[0]).lower() != self.on.key.lower()

    # --- module mocks --------------------------------------------------------

    def _module_mock(self, call: Node, arguments: list[Node], method: str) -> None:
        """A module on the way to the SDK may only be replaced by an empty
        instance of the SDK's class; the SDK itself never."""
        spec = wt._mock_specifier(arguments[0]) if arguments else None
        if spec is not None and _of_sdk(spec):
            raise _Unproven(call, "it replaces the SDK")
        target = self.on.load(self.file.path, spec) if spec is not None else None
        if spec is not None and target is None:
            files = self.on.variants(self.file.path, spec)
            if self.on.outside(self.file.path, spec) or (files and not self.on.modules.intersection(files)):
                return  # what it replaces is not on the way to the SDK
        if spec is None or target is None:
            raise _Unproven(call, "which module it replaces cannot be told")
        if target in self.on.modules:
            made = {name for module, name in self.on.makers if module == target}
            if method not in ("mock", "doMock", "unstable_mockModule") or len(arguments) != 2 or not self._fresh(
                arguments[1], made
            ):
                raise _Unproven(call, "it replaces a module between the read and the SDK")
        elif target and len(arguments) == 1:
            beside = Path(target).parent / "__mocks__"
            self.helpers.update(m for s in _CODE if (m := str(beside / (Path(target).stem + s))) in self.on.texts)

    def _fresh(self, factory: Node, made: set[str]) -> bool:
        """Whether a factory's module makes a new, empty SDK instance wherever
        the real one makes a client, and exports nothing else that answers."""
        function = _bare(factory)
        if function is None or function.type not in _FUNCTIONS or _parameters(function) or not made:
            return False
        returned = self._only_returned(function)
        if returned is None or returned.type != "object":
            return False
        seen = set()
        for entry in _entries(returned):
            name, value = _label(entry), _bare(entry.child_by_field_name("value")) if entry.type == "pair" else None
            if name is None or value is None:
                return False
            if name in made:
                fresh = self._only_returned(value) if value.type in _FUNCTIONS else None
                if fresh is None or fresh.type != "new_expression" or not self.on.sdk_class(
                    fresh.child_by_field_name("constructor"), self.file
                ):
                    return False
                options = mock_stubs.ts_arguments(fresh)
                if len(options) > 1 or (options and (options[0].type != "object" or _entries(options[0]))):
                    return False
                seen.add(name)
            elif not (name == "__esModule" and value.type == "true") and not self._idle(value):
                return False
        return seen == made

    def _only_returned(self, function: Node) -> Node | None:
        """What ``function`` returns when, before that, it only takes the
        SDK's class from the actual package."""
        body = function.child_by_field_name("body")
        if body is None or body.type != "statement_block":
            return _bare(body)
        statements = _entries(body)
        for statement in statements[:-1]:
            declarators = _entries(statement) if statement.type == "lexical_declaration" else []
            if not declarators or not all(self.on.actual(d.child_by_field_name("value"), self.file) for d in declarators):
                return None
        if not statements or statements[-1].type != "return_statement":
            return None
        return _bare(_first(statements[-1]))

    def _idle(self, value: Node) -> bool:
        """Whether an export does nothing and answers nothing: ``jest.fn()``,
        ``() => {}`` or ``() => Promise.resolve()``."""
        if value.type == "call_expression":
            return self.api.method(value) == "fn" and not mock_stubs.ts_arguments(value)  # type: ignore[attr-defined]
        if value.type not in _FUNCTIONS:
            return False
        body = value.child_by_field_name("body")
        if body is not None and body.type == "statement_block":
            return not _entries(body)
        returned = _bare(body)
        return returned is not None and "".join(_text(returned).split()) in ("Promise.resolve()", "undefined", "null")
