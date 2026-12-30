"""Whether a repository-declared accessor hands the key it is given, untouched, to a read.

``isEnabled("new-checkout")`` folds to the served value of ``new-checkout``
only if every function the call can reach reads THAT key. A declaration that
builds another key from it (``"android_" + key``, a template), decides by
the key itself (``switch key``, ``key == "x"``, ``key.startswith("x")``) or
never returns a read of it returns something else.

This is the language-neutral judge. Each language supplies a profile (its
grammar, scopes and test layout): Go in :mod:`flag_cleanup.go_scope`,
Python in :mod:`flag_cleanup.wrapper_python`, C# in
:mod:`flag_cleanup.wrapper_csharp`. Kotlin and Java keep their own
implementation of the same rules in :mod:`flag_cleanup.jvm_entry_accessors`,
which also answers the enum-entry form.

The rules, every one sound by construction rather than by a list of bad shapes:

* Every repository declaration of the accessor's name that can be handed a
  string at the key's position, and that a call with that many arguments can
  run, is judged; one in test code only for a call in test code.
* In its body the key may appear only as the whole argument of a read whose
  value is what the declaration returns (looking through what cannot turn one
  key's value into another's: parentheses, casts, ``await``, a literal
  fallback), at least once so, or in a statement whose value nothing reads.
* The read is ``m[key]``; or a repository function, judged the same way;
  or a known SDK's own function called through the file's import of it (Python);
  or a call the repository does not declare on a receiver that resolves to a
  parameter, local or property whose declared type (or the class its
  initializer constructs) is no string, pattern, collection or utility type,
  whose name is no string test, handed besides the key only boolean, number or
  null literals and names that resolve the same way to a non-string.
* Anything this cannot resolve refuses.
* A no-op provider is neutral (:func:`is_noop`): a declaration that never
  mentions the key and returns, on its only path, a literal or another of its
  parameters (``=> defaultValue``, ``return false``). It turns the flag off
  rather than reading another key, so it is left out of the judged set: beside a
  declaration that reads the key it refuses nothing, and with none beside it the
  accessor still refuses, since nothing reads the key at all, unless the call's
  receiver resolves to a type declared outside the repository that every no-op
  implements (:func:`external_receiver`): that type's own implementation, unseen,
  is the read. A no-op must mean "flag off": it returns ``false``, a null, or a
  parameter (whose default, if any, is a literal); one returning ``true`` is judged.
"""

from __future__ import annotations

import contextlib
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Protocol

from tree_sitter import Node

from flag_cleanup import source_index
from flag_cleanup.jvm_entry_accessors import KeyFinding

#: How deep a chain of repository calls handing the key on is followed.
DEPTH = 6

#: Method names that test a string rather than read a value under it, in every
#: language's spelling once lowercased with ``_`` dropped (``startsWith``,
#: ``startswith``, ``StartsWith``, ``HasPrefix``); any ``compare…`` too.
_PREDICATES = frozenset(
    {
        "equals", "equalsignorecase", "eq", "startswith", "endswith", "hasprefix", "hassuffix", "equalfold",
        "matches", "match", "fullmatch", "search", "ismatch", "matchstring", "isempty", "isblank",
        "isnullorempty", "isnullorblank", "isnullorwhitespace", "contentequals", "regionmatches",
    }
)


#: Word parts that make a read's name its flag's negation (GrowthBook's `isOff(key, ctx)`,
#: `isFeatureDisabled`, `featureOff`): folded to the flag's value it would serve the opposite.
NEGATION_WORDS = frozenset({"off", "disabled", "not"})


def negation(name: str) -> bool:
    """Whether a method name has ``off``, ``disabled`` or ``not`` as one of its words, in
    camelCase, PascalCase or snake_case, digits split off (``isOff``, ``is_off``, ``isOff2``,
    ``IsFeatureDisabled``, ``isNotEnabled``, ``featureOFF``)."""
    words = re.findall(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|[0-9]+", name)
    return any(word.lower() in NEGATION_WORDS for word in words)

#: Methods that change the object they are called on, in every profile's spelling.
MUTATORS = frozenset(
    {
        "put", "set", "add", "remove", "clear", "putifabsent", "putall", "addall", "removeall", "merge", "replace",
        "store", "delete", "loadorstore", "loadanddelete", "swap", "compareandswap", "update", "append", "pop",
        "popitem", "setdefault", "insert", "extend", "tryadd", "tryremove", "addorupdate", "getoradd", "push",
    }
)


def mutator(name: str) -> bool:
    folded = name.lower().replace("_", "")
    return folded in MUTATORS or folded.startswith("compute")


_ASSIGNMENT = re.compile(r"(?<![=!<>+\-*/%&|^:])([A-Za-z_$][\w$.\[\]\"'()]*?)\s*(?:[+\-*/%&|^]|<<|>>)?=(?![=>])")


def body_writes_beyond_locals(text: str, local_names: set[str]) -> bool:
    """Whether a function body's text may write something that is not one of its own locals:
    an assignment to any target but a bare local name, or a mutating method call
    (:func:`mutator`) on any receiver but one. A superset: a write it cannot place counts."""
    for match in _ASSIGNMENT.finditer(text):
        target = match.group(1).strip()
        if target in local_names:
            continue
        return True
    for match in re.finditer(r"([A-Za-z_$][\w$]*)\s*\.\s*([A-Za-z_]\w*)\s*\(", text):
        if mutator(match.group(2)) and match.group(1) not in local_names:
            return True
    return False


#: Per language, the call node and the nodes that hold code run later (a closure).
CALLS = {"go": "call_expression", "python": "call", "csharp": "invocation_expression"}
CLOSURES = {
    "go": frozenset({"func_literal"}),
    "python": frozenset({"lambda", "function_definition", "class_definition"}),
    "csharp": frozenset({"lambda_expression", "anonymous_method_expression", "local_function_statement"}),
}
PURE_DEPTH = 4


def calls_in(language: str, node: Node) -> list[Node]:
    """Every call under ``node``, closures' included."""
    kind = CALLS[language]
    found: list[Node] = []
    stack = [node]
    while stack:
        current = stack.pop()
        if current.type == kind:
            found.append(current)
        stack.extend(current.named_children)
    return found


def has_closure(language: str, node: Node) -> bool:
    kinds = CLOSURES[language]
    stack = list(node.named_children)
    while stack:
        current = stack.pop()
        if current.type in kinds:
            return True
        stack.extend(current.named_children)
    return False


def body_refusal(
    profile: "Profile", repo_dir: str, declaration: "Declaration", parameter: str | None,
    *, returns_read: bool = True, depth: int = 0, stack: tuple = (),
) -> str | None:
    """Why ``declaration``'s body is not a sequence of allowed statements followed by one
    return of the read (judged by the key proof), or, for a pure helper (``returns_read``
    false), of an inert value or nothing. Allowed before it, and nothing else:

    - a known logging or printing call as a statement, every argument inert
      (``profile.sink``), or a lock, unlock or deferred unlock (``profile.lock``);
    - a local bound to an inert value (literals, the key, plain-typed parameters, string
      operations on those), which later statements may read; or, once, bound to the read
      the final ``return`` hands back, with Go's ``if err != nil { return <literal> }``;
    - a call, as a statement, that can only run the repository's own pure functions
      (:func:`pure_call`), checked by this same rule to a depth of four.

    Any other statement (an assignment, a loop, a branch, a call bound or tested, a closure),
    or another ``return``, refuses."""
    parts = profile.body_parts(declaration)
    if parts is None:
        return "has a body this cannot read as statements"
    statements, expression = parts
    # The key, as a bare name, is inert (printing a string runs nothing); a Go typed handle
    # holding it is not (printing it runs its `String()`), so a profile may say so.
    bare = getattr(profile, "inert_parameter", None)
    base = frozenset({parameter} if parameter and (bare is None or bare(declaration, parameter)) else ())
    if expression is not None:
        if returns_read or profile.inert(expression, declaration, base) or _pure_value(profile, repo_dir, expression, declaration, depth, stack):
            return None
        return "returns a value this cannot prove inert"
    if not statements:
        return "returns nothing" if returns_read else None
    final = profile.classify(statements[-1], declaration)
    is_return = final[0] == "return"
    if returns_read and not is_return:
        return "does not end in a return of the read"
    returned = set(final[1]) if is_return else set()
    inert: set[str] = set(base)
    reads: set[str] = set()
    guards: set[int] = set()
    early: list = []
    read_value = None
    log_sink = getattr(profile, "log_sink", profile.sink)
    lock_step = getattr(profile, "lock_step", None)
    held: dict = {}  # lock -> how many times held, statement by statement (a release first panics)
    deferred: list = []
    for statement in statements[:-1] if is_return else statements:
        kind = profile.classify(statement, declaration)
        if kind[0] == "skip":
            continue
        if kind[0] == "early" and returns_read and not reads:
            early.append(statement)  # judged once the read is known, below
            continue
        if kind[0] == "bind":
            names, value = kind[1], kind[2]
            if value is not None and profile.inert(value, declaration, frozenset(inert)):
                inert |= set(names)
                continue
            if returns_read and not reads and value is not None and set(names) & returned and not has_closure(profile.language, value) and (
                parameter is not None and profile.mentions(value, parameter)
            ):
                reads |= set(names)  # `v := <read>; …; return v`
                read_value = value
                continue
            return f"binds `{', '.join(names)}` to a value that may run code"
        if kind[0] == "guard" and set(kind[1]) & reads:
            for call in kind[2] if len(kind) > 2 else ():
                if not log_sink(call, declaration, repo_dir, frozenset(inert | reads)):
                    return f"runs `{_node_text(call)[:60]}` when the read fails, which is no known logging call"
            guards.add(statement.id)  # Go `if err != nil { return false }` after the read
            continue
        if kind[0] == "call":
            call = kind[1]
            if profile.sink(call, declaration, repo_dir, frozenset(inert | reads)):
                step = lock_step(call, declaration) if lock_step is not None else None
                if step is not None:
                    held[step[0]] = held.get(step[0], 0) + step[1]
                    if held[step[0]] < 0:
                        return f"releases a lock it did not take (`{_node_text(call)[:60]}`), which panics"
                    if held[step[0]] > 1 and step[0][1] == "w":
                        return f"takes a lock it already holds (`{_node_text(call)[:60]}`), which deadlocks"
                continue
            why = pure_call(profile, repo_dir, call, declaration, frozenset(inert | reads), depth, stack)
            if why is None:
                continue
            return f"runs `{_node_text(call)[:60]}` beside the read, which {why}"
        if kind[0] == "defer" and profile.lock(kind[1], declaration):
            step = lock_step(kind[1], declaration) if lock_step is not None else None
            if step is not None:
                deferred.append(step)
            continue
        return f"runs a statement beside the read that may change what it returns (`{_node_text(statement).splitlines()[0][:60]}`)"
    for lock, step in deferred:
        held[lock] = held.get(lock, 0) + step
        if held[lock] < 0:
            return "releases a lock in a `defer` that it did not take, which panics"
    if early:
        read = read_value if read_value is not None else (final[2][0] if is_return and len(final[2]) == 1 else None)
        for statement in early:
            calls = profile.early_default(statement, declaration, read) if hasattr(profile, "early_default") else None
            if calls is None:
                # Not the read's own default on the client it reads through, nil or not
                # yet initialised: any other early statement may change what it returns.
                return f"runs a statement beside the read that may change what it returns (`{_node_text(statement).splitlines()[0][:60]}`)"
            for call in calls:
                if not log_sink(call, declaration, repo_dir, frozenset(inert)):
                    return f"runs `{_node_text(call)[:60]}` before an early return, which is no known logging call"
            guards.add(statement.id)
    if has_closure(profile.language, declaration.body):
        return "holds a closure"
    if profile.returns(declaration, guards) > (1 if is_return else 0):
        return "returns from more than one place"
    if not returns_read and is_return and not all(
        profile.inert(e, declaration, frozenset(inert)) or _pure_value(profile, repo_dir, e, declaration, depth, stack)
        for e in final[2]
    ):
        return "returns a value this cannot prove inert"
    return None


def _pure_value(profile: "Profile", repo_dir: str, node: Node, declaration: "Declaration", depth: int, stack: tuple) -> bool:
    node = profile.unwrap(node)
    return node.type == CALLS[profile.language] and pure_call(profile, repo_dir, node, declaration, frozenset(), depth, stack) is None


def pure_call(
    profile: "Profile", repo_dir: str, call: Node, declaration: "Declaration", inert: frozenset[str],
    depth: int = 0, stack: tuple = (),
) -> str | None:
    """Why a call is not one that can only run the repository's own pure functions, or None:
    it reaches nothing but the caller's own type's or package's functions
    (``profile.only_repository``), hands them only inert arguments, and every declaration
    of the name it may run passes :func:`body_refusal` as a helper, to a depth of four."""
    name = profile.callee_name(call)
    if not name:
        return "calls something this cannot name"
    if not profile.only_repository(call, declaration, repo_dir):
        return f"calls `{name}`, which is no known logging call and may run code outside the function's own repository functions"
    if not all(profile.inert(a, declaration, inert) for a in profile.arguments(call)):
        return f"hands `{name}` an argument that may run code"
    if depth >= PURE_DEPTH:
        return f"calls `{name}` through more functions than this follows"
    declarations, unparsed = profile.declarations(repo_dir, name)
    if unparsed is not None:
        return f"calls `{name}`, which a file that does not parse may declare"
    reached = [d for d in declarations if profile.reaches(call, d, declaration)]
    if not reached:
        return f"calls `{name}`, which is no known logging call and no function of the repository"
    for callee in reached:
        if callee.where in stack:
            return f"calls `{name}`, which calls itself"
        if callee.body is None:
            return f"calls `{name}`, whose body cannot be read"
        why = body_refusal(profile, repo_dir, callee, None, returns_read=False, depth=depth + 1, stack=stack + (callee.where,))
        if why is not None:
            return f"calls `{name}`, which {why}"
    return None


def is_predicate(name: str) -> bool:
    """Whether a method name tests a string (``startsWith``, ``startswith``, ``HasPrefix``)."""
    folded = name.lower().replace("_", "")
    return folded in _PREDICATES or folded.startswith("compare")


@dataclass(eq=False)
class Declaration:
    """One repository function or method of an accessor's (or a callee's) name."""

    path: str
    line: int
    #: Parameter names a caller's positional arguments reach, in order (``None``
    #: for one this cannot name); a receiver (``self``, Go's, C#'s ``this``) is not one.
    parameters: tuple[str | None, ...]
    #: Whether a String can be passed at each position.
    stringy: tuple[bool, ...]
    #: None for a declaration without a body (an interface or abstract member).
    body: Node | None
    node: Node
    #: How many arguments it takes at least and at most (None: any number).
    arity: tuple[int, int | None] = (0, None)
    #: Whatever the profile needs again (a parsed Go file, a Python module path).
    context: Any = None
    #: A function of the package or module rather than a method: a bare call may reach it.
    top_level: bool = False
    #: Its last parameter takes every argument from its position on (`...string`, `*args`,
    #: `params string[]`).
    variadic: bool = False

    def slot(self, position: int) -> int | None:
        """The parameter a positional argument at ``position`` lands in, or None."""
        if position < len(self.parameters):
            return position
        return len(self.parameters) - 1 if self.variadic and self.parameters else None

    def stringy_at(self, position: int) -> bool:
        index = self.slot(position)
        return index is not None and self.stringy[index]

    @property
    def where(self) -> tuple[str, int]:
        return (self.path, self.node.start_byte)


class Profile(Protocol):
    """What one language answers for :func:`key_refusal`."""

    language: str

    def is_test(self, path: str, repo_dir: str) -> bool: ...
    def test_only(self, declaration: Declaration, repo_dir: str) -> bool: ...
    def declarations(self, repo_dir: str, name: str) -> tuple[list[Declaration], str | None]: ...
    def uses(self, declaration: Declaration, parameter: str) -> list[Node]: ...
    def redeclares(self, node: Node) -> bool: ...
    def in_closure(self, node: Node, declaration: Declaration) -> bool: ...
    def unwrap(self, node: Node) -> Node: ...
    def index_read(self, node: Node) -> Node | None: ...
    def overrides_index(self, repo_dir: str, tests: bool) -> bool: ...
    def call_site(self, node: Node) -> tuple[str, int, Node] | None: ...
    def place(self, node: Node, declaration: Declaration) -> str | None: ...
    def arguments(self, call: Node) -> list[Node]: ...
    def reaches(self, call: Node, candidate: Declaration, caller: Declaration) -> bool: ...
    def on_own_receiver(self, call: Node, declaration: Declaration) -> bool: ...
    def declaration_refusal(self, declaration: Declaration, repo_dir: str) -> str | None: ...
    def value_bindings(self, repo_dir: str, name: str) -> list[tuple[str, int]]: ...
    def index_refusal(self, index: Node, declaration: Declaration) -> str | None: ...
    def visible(self, caller_path: str, declaration: Declaration) -> bool: ...
    def only_repository(self, call: Node, declaration: Declaration, repo_dir: str) -> bool: ...
    def receiver_refusal(self, call: Node, declaration: Declaration, repo_dir: str) -> str | None: ...
    def inert_sibling(self, argument: Node, declaration: Declaration, repo_dir: str) -> bool: ...
    def typed_sdk_read(self, call: Node, name: str, position: int, declaration: Declaration, repo_dir: str, extensions: bool = True) -> bool: ...
    def sink(self, call: Node, declaration: Declaration, repo_dir: str, inert: frozenset[str]) -> bool: ...
    def lock(self, call: Node, declaration: Declaration) -> bool: ...
    def callee_name(self, call: Node) -> str: ...
    def body_parts(self, declaration: Declaration) -> tuple[list[Node], Node | None] | None: ...
    def classify(self, statement: Node, declaration: Declaration) -> tuple: ...
    def inert(self, node: Node, declaration: Declaration, names: frozenset[str]) -> bool: ...
    def mentions(self, node: Node, name: str) -> bool: ...
    def returns(self, declaration: Declaration, allowed: set[int]) -> int: ...
    def declared_return(self, declaration: Declaration) -> tuple[str, bool] | None: ...
    def describe(self, node: Node) -> str: ...
    def base_names(self, declaration: Declaration, repo_dir: str) -> set[str] | None: ...
    def repository_declares(self, name: str, repo_dir: str) -> bool: ...


@dataclass
class _Run:
    profile: Profile
    repo_dir: str
    tests: bool
    memo: dict = field(default_factory=dict)
    #: The flag's key as the code spells it, for a judgment that depends on it (a Go flag
    #: registry must hold the key); None when the judgment is asked for any key.
    flag_key: str | None = None
    #: Whether an answer depended on :attr:`flag_key`.
    flag_specific: bool = False


def repository_extends_sdk(repo_dir: str, language: str, suffixes: tuple[str, ...] = ()) -> bool:
    """Whether the repository uses OpenFeature beyond reading through a vendor's provider, so
    any of its reads may run the repository's own code (:mod:`flag_cleanup.openfeature_use`:
    a whitelist of the SDK's API, plus provider and hook SPI method names anywhere)."""
    from flag_cleanup import openfeature_use

    return openfeature_use.repository_extends(repo_dir, language)


def openfeature_read_refused(repo_dir: str, family: str, name: str) -> bool:
    """Whether a read named ``name`` is one of OpenFeature's and the repository extends it."""
    from flag_cleanup import sdk_signatures

    suffixes = {"jvm": (".kt", ".kts", ".java"), "go": (".go",), "csharp": (".cs",), "python": (".py",)}[family]
    return name in sdk_signatures.OPENFEATURE_READS[family] and repository_extends_sdk(repo_dir, family, suffixes)


def repository_declares_type(repo_dir: str, suffixes: tuple[str, ...], name: str, pattern: str) -> bool:
    """Whether a file with one of ``suffixes`` declares a type ``name`` (``pattern`` is a
    format string with ``{name}``), once per run and name."""
    import re
    from pathlib import Path

    memo = source_index.run_memo("key_proof.repository_declares_type")
    key = (source_index.checkout_root(repo_dir), suffixes, name)
    if memo is not None and key in memo:
        return memo[key]
    compiled = re.compile(pattern.format(name=re.escape(name)), re.M)
    found = False
    for source in source_index.files(repo_dir, suffixes, with_ignored=True):
        try:
            text = Path(source.path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if name in text and compiled.search(text):
            found = True
            break
    if memo is not None:
        memo[key] = found
    return found


def _finding(declaration: Declaration, why: str) -> KeyFinding:
    return KeyFinding(declaration.path, declaration.line, why)


def _takes(declaration: Declaration, count: int) -> bool:
    low, high = declaration.arity
    return count >= low and (high is None or count <= high)


#: Literal node types, in every profile's grammar: a value no field, call or key decides.
_LITERALS = frozenset(
    {
        "boolean_literal", "null_literal", "integer_literal", "real_literal", "string_literal", "character_literal",
        "verbatim_string_literal", "raw_string_literal", "true", "false", "nil", "none", "integer", "float",
        "int_literal", "float_literal", "interpreted_string_literal", "rune_literal", "string",
    }
)
_COMMENTS = frozenset({"comment", "line_comment", "block_comment"})


def _plain(node: Node) -> Node:
    while node.type in ("parenthesized_expression", "parenthesized_list_splat") and node.named_children:
        node = node.named_children[0]
    return node


#: What a no-op provider may return as a literal: "flag off", never `true` or another value.
_OFF = frozenset({"false", "null", "nil", "none", "None"})


def _off(node: Node) -> bool:
    """Whether a literal reads as "off": ``false``, ``null``, ``nil`` or ``None``."""
    if node.type not in _LITERALS and node.type not in ("boolean_literal", "null_literal"):
        return False
    return node.text.decode("utf-8", "replace").strip() in ("false", "False", "null", "nil", "None")


def _returned(body: Node) -> list[Node] | None:
    """The values a body whose only statement is a ``return`` (or an expression
    body, ``=> x``) hands back, or None for any other body."""
    if body.type == "arrow_expression_clause":
        values = [c for c in body.named_children if c.type not in _COMMENTS]
        return values if len(values) == 1 else None
    if body.type != "block":
        return None
    statements = [c for c in body.named_children if c.type not in _COMMENTS]
    if len(statements) == 1 and statements[0].type == "statement_list":  # Go
        statements = [c for c in statements[0].named_children if c.type not in _COMMENTS]
    if (
        statements
        and statements[0].type == "expression_statement"  # a Python docstring
        and len(statements[0].named_children) == 1
        and statements[0].named_children[0].type == "string"
    ):
        statements = statements[1:]
    if len(statements) != 1 or statements[0].type != "return_statement":
        return None
    values = [c for c in statements[0].named_children if c.type not in _COMMENTS]
    if len(values) == 1 and values[0].type == "expression_list":  # Go
        values = [c for c in values[0].named_children if c.type not in _COMMENTS]
    return values or None


def is_noop(profile: Profile, repo_dir: str, declaration: Declaration, position: int) -> bool:
    """Whether ``declaration``, handed a key at ``position``, is a no-op provider: it never
    mentions the key (the parameter unused, ``_`` or unnamed) and its only path returns
    literals or its other parameters, so no field, call or branch decides its value."""
    if declaration.body is None or profile.declaration_refusal(declaration, repo_dir) is not None:
        return False
    values = _returned(declaration.body)
    if values is None:
        return False
    index = declaration.slot(position)
    if index is None:
        return False
    parameter = declaration.parameters[index]
    if parameter and parameter != "_" and profile.uses(declaration, parameter):
        return False
    others = {p for i, p in enumerate(declaration.parameters) if p and p != "_" and i != index}
    for value in values:
        value = _plain(value)
        if value.type == "string" and any(c.type == "interpolation" for c in value.named_children):
            return False  # a Python f-string
        if _off(value):
            continue
        if value.type == "identifier" and value.text.decode("utf-8", "replace") in others:
            default = _default_value(declaration, value.text.decode("utf-8", "replace"))
            if default is None or _plain(default).type in _LITERALS:
                continue  # (a Python default is evaluated once, and may read anything)
        return False
    return True


def _default_value(declaration: Declaration, name: str) -> Node | None:
    """A Python parameter's default value, if it declares one."""
    holder = declaration.node.child_by_field_name("parameters")
    for parameter in holder.named_children if holder is not None else ():
        if parameter.type in ("default_parameter", "typed_default_parameter"):
            ident = parameter.child_by_field_name("name")
            if ident is not None and ident.text.decode("utf-8", "replace") == name:
                return parameter.child_by_field_name("value")
    return None


def base_name(spelled: str) -> str:
    """A base type's simple name: ``Sdk.Features.IFeatureService`` → ``IFeatureService``,
    ``IFoo<int>`` → ``IFoo``, a Kotlin ``Base()`` → ``Base``."""
    spelled = re.sub(r"[<(].*", "", spelled, flags=re.S).strip().rstrip("?")
    return spelled.rsplit(".", 1)[-1].strip()


def declared_types(repo_dir: str, suffixes: tuple[str, ...], pattern: str) -> frozenset[str]:
    """Every type name a file with one of ``suffixes`` declares (``pattern`` captures it),
    once per run."""
    memo = source_index.run_memo("key_proof.declared_types")
    key = (source_index.checkout_root(repo_dir), suffixes, pattern)
    if memo is not None and key in memo:
        return memo[key]
    found: set[str] = set()
    compiled = re.compile(pattern, re.M)
    for source in source_index.files(repo_dir, suffixes, with_ignored=True):
        try:
            text = Path(source.path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for match in compiled.findall(text):
            found.update(m for m in match if m) if isinstance(match, tuple) else found.add(match)
    result = frozenset(found)
    if memo is not None:
        memo[key] = result
    return result


def declares_through_aliases(
    repo_dir: str, suffixes: tuple[str, ...], types: str, aliases: str, name: str, target_first: bool = False
) -> bool:
    """Whether the repository declares ``name``: a type of that name (``types`` captures
    type names), or an alias of it (``aliases`` captures ``(alias, target)``) whose target
    is a type the repository declares. An alias of a type from outside the repository
    (``using IFlags = Vendor.Sdk.IFlags;``) declares nothing. ``target_first``: the
    pattern captures ``(target, alias)``, as an import rename (``import a.B as C``) reads."""
    declared = declared_types(repo_dir, suffixes, types)
    if name in declared:
        return True
    memo = source_index.run_memo("key_proof.declared_aliases")
    key = (source_index.checkout_root(repo_dir), suffixes, aliases, target_first)
    table = memo.get(key) if memo is not None else None
    if table is None:
        table = {}
        compiled = re.compile(aliases, re.M)
        for source in source_index.files(repo_dir, suffixes, with_ignored=True):
            try:
                text = Path(source.path).read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            for first, second in compiled.findall(text):
                alias, target = (second, first) if target_first else (first, second)
                table.setdefault(alias, set()).add(base_name(target))
        if memo is not None:
            memo[key] = table
    # (`using IFlags = Vendor.IFlags;` names itself: only another alias, or a type, is the repository's)
    return any(target in declared or (target != name and target in table) for target in table.get(name, ()))


#: Types a class lists that say nothing of what it provides: never the type a flag is read through.
MARKER_TYPES = frozenset(
    {
        "IDisposable", "IAsyncDisposable", "Closeable", "AutoCloseable", "Serializable", "ABC", "ABCMeta",
        "Protocol", "Generic", "object", "Any", "Object", "Cloneable", "Comparable", "IComparable", "IEquatable",
        "ICloneable", "Exception", "Enum",
    }
)


def external_receiver(
    receivers: frozenset[str] | None,
    noops: list,
    declares: "Callable[[str], bool]",
    implements: "Callable[[Any, str], bool]",
) -> bool:
    """Whether a call that reaches only no-op providers reads through a type outside the
    repository: each of its key calls' receivers resolves (``receivers``, None when one
    does not) to a declared type the repository declares nowhere (``declares``, aliases
    included), no marker type, and every no-op implements or overrides that type's
    accessor (``implements``). Then the type's own implementation, which the repository
    cannot see, is what the call may run, as for an accessor the repository does not
    declare."""
    if not receivers:
        return False
    for kind in receivers:
        if not kind or kind in MARKER_TYPES or declares(kind):
            return False
        if not all(implements(n, kind) for n in noops):
            return False
    return True


def _split_noops(run: _Run, candidates: list[Declaration], position: int) -> tuple[list[Declaration], list[Declaration]]:
    """``(the rest, the no-op providers)`` of ``candidates``."""
    rest: list[Declaration] = []
    noops: list[Declaration] = []
    for candidate in candidates:
        (noops if is_noop(run.profile, run.repo_dir, candidate, position) else rest).append(candidate)
    return rest, noops


def _candidates(run: _Run, name: str, position: int, count: int | None) -> tuple[list[Declaration], str | None]:
    declarations, unparsed = run.profile.declarations(run.repo_dir, name)
    return (
        [
            d
            for d in declarations
            if d.stringy_at(position)
            and (count is None or _takes(d, count))
            and (run.tests or not run.profile.test_only(d, run.repo_dir))
        ],
        unparsed,
    )


def _use(run: _Run, declaration: Declaration, node: Node, depth: int, stack: tuple) -> tuple[KeyFinding | None, str]:
    """Whether ``node``, the key inside ``declaration``, reaches a read untouched, and where:
    ``(None, "result")``, ``(None, "discarded")`` or ``(finding, "")``."""
    profile = run.profile
    if profile.in_closure(node, declaration):
        return _finding(declaration, "uses the key inside a lambda or a nested function"), ""
    handled = profile.handle_use(node, declaration) if hasattr(profile, "handle_use") else None
    if handled is not None:
        kind, read = handled
        if kind != "key":
            # A plain field of a typed handle (its default): no use of the key at all.
            # Where its value goes is the body rule's and the sibling check's question.
            return None, "inert"
        node = read  # `flag.Key()`: the key itself, read back from the handle
    node = profile.unwrap(node)
    index = profile.index_read(node)
    if index is not None:
        if profile.overrides_index(run.repo_dir, run.tests):
            return _finding(declaration, "indexes a value with the key, whose indexing may be the repository's"), ""
        why = profile.index_refusal(index, declaration)
        if why is not None:
            return _finding(declaration, why), ""
        if profile.place(index, declaration) != "result":
            return _finding(declaration, "indexes a map with the key, and the value read is not what it returns"), ""
        return None, "result"
    site = profile.call_site(node)
    if site is None:
        return _finding(declaration, profile.describe(node)), ""
    name, position, call = site
    place = profile.place(call, declaration)
    if place is None:
        return _finding(declaration, f"hands the key to `{name}`, whose result is not what it returns"), ""
    if place == "discarded":
        # Its value is never read; :func:`body_refusal` holds the statement to a known
        # logging call or a pure call of the repository's own functions.
        return None, place
    module_read = getattr(profile, "sdk_module_read", None)
    verdict = module_read(call, position, declaration.path, run.repo_dir) if module_read is not None else False
    if verdict is not False:
        # A known SDK's own function, reached through the module's import of it (Python:
        # :mod:`flag_cleanup.python_sdk_modules`): no declaration of the repository's runs,
        # whatever it is named, and what the function does with every argument is known.
        return (None, place) if verdict is True else (_finding(declaration, verdict), "")
    count = len(profile.arguments(call))
    # A call of a function value the declaration was handed (Go `get(ctx, key, …)`), on a
    # path that binds it, is a call of the caller's argument, resolved where it is spelled.
    target, resolver = call, declaration
    bound = profile.bound_call(call, declaration) if hasattr(profile, "bound_call") else None
    if isinstance(bound, str):
        return _finding(declaration, bound), ""
    if bound is not None:
        target, resolver, name = bound
    candidates, unparsed = _candidates(run, name, position, count)
    candidates = [c for c in candidates if profile.reaches(target, c, resolver) and profile.visible(resolver.path, c)]
    if not profile.on_own_receiver(target, resolver):
        # Handing the key, untouched, to a method of its own name on ANOTHER object
        # (`f.client.IsEnabled(key)`, a decorator's `_inner.IsEnabled(key)`) is no
        # recursion that could change the key: the declaration is no candidate of itself.
        candidates = [c for c in candidates if c.where != declaration.where]
    if unparsed is not None:
        return _finding(declaration, f"hands the key to `{name}`, which a file that does not parse may declare ({unparsed})"), ""
    candidates, noops = _split_noops(run, candidates, position)
    if noops and not any(c.body is not None for c in candidates):
        return _finding(noops[0], "never reads the key"), ""
    for callee in candidates:
        with _binding(profile, call, callee, declaration):
            found = judge(run, callee, position, depth + 1, stack)
        if found is not None:
            return found, ""
    if candidates and profile.only_repository(target, resolver, run.repo_dir):
        why = _effects_beside(profile, call, position, declaration, name)
        return (_finding(declaration, why), "") if why is not None else (None, place)
    why = profile.receiver_refusal(target, resolver, run.repo_dir)
    if why is not None:
        return _finding(declaration, f"hands the key to `{name}` {why}, which may test the key rather than read it"), ""
    if is_predicate(name):
        return _finding(declaration, f"hands the key to `{name}`, which tests the key rather than reading it"), ""
    if negation(name):
        return _finding(declaration, f"hands the key to `{name}`, which may answer the flag's opposite"), ""
    if openfeature_read_refused(run.repo_dir, {"go": "go", "python": "python", "csharp": "csharp"}[profile.language], name):
        return _finding(declaration, f"hands the key to `{name}`, an OpenFeature read, and your repository implements or registers an OpenFeature provider or hook, which may answer something else"), ""
    handed_code = any(
        a.type in CLOSURES[profile.language] or has_closure(profile.language, a)
        for i, a in enumerate(profile.arguments(call)) if i != position
    )
    if not handed_code and not profile.typed_sdk_read(target, name, position, resolver, run.repo_dir) and profile.typed_sdk_read(
        target, name, position, resolver, run.repo_dir, extensions=False
    ):
        return _finding(declaration, f"hands the key to `{name}`, whose SDK runs a provider or hook your repository implements, which may answer something else"), ""
    if not handed_code and profile.typed_sdk_read(target, name, position, resolver, run.repo_dir):
        # A known SDK's typed read (:mod:`flag_cleanup.sdk_signatures`): its signature types
        # every other argument, so none of them is a string the key is tested against.
        why = _effects_beside(profile, call, position, declaration, name, sdk=True)
        return (_finding(declaration, why), "") if why is not None else (None, place)
    others = [a for i, a in enumerate(profile.arguments(call)) if i != position]
    if not all(profile.inert_sibling(a, declaration, run.repo_dir) for a in others):
        return _finding(declaration, f"hands the key to `{name}` beside a string, or an argument that may be one, which may test the key rather than read it"), ""
    return None, place


def judge(run: _Run, declaration: Declaration, position: int, depth: int = 0, stack: tuple = ()) -> KeyFinding | None:
    """Whether ``declaration``, handed a key at ``position``, hands it untouched to a read (None) or why not."""
    if declaration.where in stack:
        return _finding(declaration, "hands the key back to itself")
    if depth > DEPTH:
        return _finding(declaration, "hands the key on through more calls than this follows")
    index = declaration.slot(position)
    parameter = declaration.parameters[index] if index is not None else None
    if not parameter:
        return _finding(declaration, "takes the key as a parameter this cannot name")
    why = run.profile.declaration_refusal(declaration, run.repo_dir)
    if why is not None:
        return _finding(declaration, why)
    if declaration.body is None:
        return None  # judged through its implementations, which share its name
    registry = getattr(run.profile, "registry_read", None)
    verdict = registry(declaration, parameter, run.flag_key) if registry is not None else False
    if verdict is not False:
        # Every value it can return is a lookup of the key in an in-house flag store
        # (Go: :mod:`flag_cleanup.go_registry`), read the way an SDK's read is, when the
        # store holds this flag's key and production does not pin it there.
        run.flag_specific = True
        return None if verdict is True else _finding(declaration, verdict)
    store = getattr(run.profile, "store_read", None)
    verdict, per_flag = store(declaration, parameter, run.flag_key, run.tests) if store is not None else (False, False)
    if verdict is not False:
        # The whole body is one fixed shape of a read of the key through a known SDK's
        # payload, or of an in-house store keyed by it (Go: :mod:`flag_cleanup.go_stores`).
        run.flag_specific = run.flag_specific or per_flag
        return None if verdict is True else _finding(declaration, verdict)
    uses = 0
    results = 0
    for node in sorted(run.profile.uses(declaration, parameter), key=lambda n: n.start_byte):  # the first use is the one named
        if run.profile.redeclares(node):
            return _finding(declaration, f"declares another `{parameter}` that hides the key")
        found, place = _use(run, declaration, node, depth, stack + (declaration.where,))
        if found is not None:
            return found
        uses += place != "inert"
        results += place == "result"
    if not uses:
        return _finding(declaration, "never reads the key")
    if not results:
        return _finding(declaration, "never returns a read of the key (it only hands it to a call whose value nothing reads)")
    why = body_refusal(run.profile, run.repo_dir, declaration, parameter)
    return _finding(declaration, why) if why is not None else None


def _carrying(profile: Profile, declaration: Declaration, position: int):
    """What the key parameter of the accessor judged holds, for the whole judgement (a
    Go typed handle); nothing for a profile that has no such notion."""
    carrying = getattr(profile, "carrying", None)
    return carrying(declaration, position) if carrying is not None else contextlib.nullcontext()


def _effects_beside(profile: Profile, call: Node, position: int, declaration: Declaration, name: str, sdk: bool = False) -> str | None:
    """Why an argument beside the key has an effect folding the read would drop, or None
    (a profile without the notion judges none). Handed to an SDK's read (``sdk``), a function
    value refuses too: the SDK may call it, and nothing here can follow it."""
    effect_free = getattr(profile, "effect_free", None)
    if effect_free is None:
        return None
    function_value = getattr(profile, "function_value", None)
    methods_in_composite = getattr(profile, "methods_in_composite", None)
    for index, argument in enumerate(profile.arguments(call)):
        if sdk and index != position and function_value is not None and function_value(argument, declaration):
            return f"hands `{name}`, beside the key, `{_node_text(argument)[:60]}`, a function value the SDK may call"
        found = methods_in_composite(argument, declaration) if sdk and index != position and methods_in_composite is not None else None
        if found is not None:
            return (
                f"hands `{name}`, beside the key, `{found[:40]}` inside `{_node_text(argument)[:40]}`, a value of a type of "
                "yours with methods the SDK may run (`MarshalJSON`, `String`)"
            )
        if index != position and not effect_free(argument, declaration):
            return (
                f"hands `{name}`, beside the key, `{_node_text(argument)[:60]}`, which may run code that folding "
                "the read would stop (list the function in `side-effect-free-calls` if it does nothing you need)"
            )
    return None


def _binding(profile: Profile, call: Node, callee: Declaration, caller: Declaration):
    """While ``callee`` is judged as reached through ``call``: what each of its parameters
    was handed there (Go, for a function value it then calls); nothing elsewhere."""
    binding = getattr(profile, "binding", None)
    return binding(call, callee, caller) if binding is not None else contextlib.nullcontext()


def _judged(run: _Run, declaration: Declaration, position: int) -> KeyFinding | None:
    """:func:`judge` of an accessor declaration, with what its key parameter holds."""
    with _carrying(run.profile, declaration, position):
        return judge(run, declaration, position)


def _node_text(node: Node) -> str:
    return node.text.decode("utf-8", "replace") if node.text is not None else ""


#: A call form (:meth:`Profile.key_call_forms`): a test double's expectation recorder, no read.
EXPECTATION = "expectation"


def _reached_by(forms: frozenset[str], declaration: Declaration) -> bool:
    """Whether a call made in one of ``forms`` may run ``declaration``: a call on a value runs a
    method, never a package's function; a bare call, or one on an imported package, runs a
    function, never a method (``"unknown"`` may run either)."""
    if "unknown" in forms:
        return True
    methods = bool(forms & {"method", "sdk-method", "external-method"})
    return (methods and not declaration.top_level) or ("function" in forms and declaration.top_level)


def key_refusal(
    profile: Profile,
    repo_dir: str,
    accessor: str,
    positions: frozenset[int],
    arities: frozenset[int] = frozenset(),
    *,
    test_caller: bool = False,
    caller: str | None = None,
    version: object = None,
    receivers: "Callable[[], frozenset[str] | None] | None" = None,
    forms: frozenset[str] | None = None,
    flag_key: str | None = None,
) -> KeyFinding | None:
    """Why ``accessor(…key…)`` may not read that key, or None when every declaration does.

    ``positions`` are the argument indexes the key is handed at; ``arities``
    the argument counts of those calls (empty: any). An accessor the
    repository does not declare is the SDK's, and refuses nothing. ``caller``,
    the calling file, leaves out declarations its program cannot load
    (:meth:`Profile.visible`). ``receivers`` answers the declared types the
    caller's key calls are made on (:func:`external_receiver`); it is asked only
    when no-op providers are all the call reaches. Memoised per run under
    ``version``, a digest of the language's source files: a file that changed is
    never answered from a stale entry (the receivers are the caller's, which the
    key holds).
    """
    if forms and forms <= {EXPECTATION}:
        # Every key call records a test double's expectation (Go `m.EXPECT().IsEnabled(…)`):
        # none is a read, so no declaration of the name answers one. What the expectation
        # stubs is the stub pass's to decide; one it cannot is folded into a value the
        # recorder's chain cannot take, which the post-transform checks refuse.
        return None
    forms = forms - {EXPECTATION} if forms else forms
    memo = source_index.run_memo("key_proof.key_refusal")
    key = (profile.language, source_index.checkout_root(repo_dir), accessor, positions, arities, test_caller, caller, version, forms)
    if memo is not None and memo.get(key) is _PER_FLAG:
        key = (*key, flag_key)  # the answer depended on the flag's key
    if memo is not None and key in memo:
        return memo[key]
    run = _Run(profile, repo_dir, test_caller, flag_key=flag_key)
    found: KeyFinding | None = None
    declarations, unparsed = profile.declarations(repo_dir, accessor)
    values = profile.value_bindings(repo_dir, accessor)
    if unparsed is not None:
        found = KeyFinding(unparsed, 1, f"is in a file that may declare `{accessor}` but does not parse")
    elif values:
        found = KeyFinding(values[0][0], values[0][1], f"binds `{accessor}` to a value a call may invoke, whose body cannot be judged")
    else:
        outside_app = getattr(profile, "outside_app", None)
        for position in sorted(positions):
            readers = 0
            reached = 0
            unreached: list[Declaration] = []
            noops: list[Declaration] = []
            outside: list[Declaration] = []
            abstract = False
            for declaration in declarations:
                if not declaration.stringy_at(position):
                    continue
                if not test_caller and profile.test_only(declaration, repo_dir):
                    continue
                if arities and not any(_takes(declaration, a) for a in arities):
                    continue
                if caller is not None and not profile.visible(caller, declaration):
                    continue
                if forms and not _reached_by(forms, declaration):
                    unreached.append(declaration)
                    continue
                reached += 1
                returned = profile.declared_return(declaration)
                if returned is not None and not returned[1]:
                    # Folded to a literal, a read of a string or a number would become a
                    # boolean the caller then compares.
                    found = _finding(declaration, f"returns {returned[0]}, not a boolean")
                    break
                if is_noop(profile, repo_dir, declaration, position):
                    if caller is not None and outside_app is not None and outside_app(caller, declaration, test_caller):
                        # Outside every program the caller is built into: it can run
                        # nothing for this call (user ruling, "ignore outside the app").
                        outside.append(declaration)
                        reached -= 1
                    else:
                        noops.append(declaration)
                    continue
                with _carrying(profile, declaration, position):
                    found = judge(run, declaration, position)
                if found is not None:
                    break
                readers += declaration.body is not None
                abstract = abstract or declaration.body is None
            repository_base = getattr(profile, "repository_base", None)
            if found is None and outside and not readers and (
                abstract or repository_base is None or any(repository_base(n, repo_dir) for n in outside)
            ):
                # A declaration of the repository's own with no body, or a dropped no-op
                # implementing a type of the repository's own (which may redeclare no member
                # of the name), and no implementation but the one outside the caller's
                # programs: whatever implements it there is unseen, and may be the same no-op
                # wired in by the host.
                found = _finding(outside[0], "never reads the key")
            if found is None and noops and not readers and not external_receiver(
                receivers() if receivers is not None else None,
                noops,
                lambda kind: profile.repository_declares(kind, repo_dir),
                lambda n, kind: kind in (profile.base_names(n, repo_dir) or ()),
            ):
                # No-op providers alone, with no external implementation the call may run
                # instead: nothing reads the key.
                found = _finding(noops[0], "never reads the key")
            if found is None and forms and "external-method" in forms and (reached or unreached):
                # A call on a value of a type from outside the repository runs that type's
                # method (or an implementation the repository cannot see), never one of the
                # repository's, so passing ones prove nothing: only a known SDK type's read
                # (``"sdk-method"``) does.
                found = _finding(
                    (unreached or declarations)[0],
                    "is not what the call runs: the call is on a value of a type from outside the repository "
                    "that is no known SDK's",
                )
            if found is None and unreached and not reached and forms - {"sdk-method"}:
                # The repository declares the name, but nothing the call can run: it runs
                # code outside the repository (an interface's implementation, another
                # module's type or function). That reads the key only when it is a known
                # SDK's read (``"sdk-method"``).
                found = _finding(
                    unreached[0],
                    "is not what the call runs (a call on a value runs a method, a bare or package call a function), "
                    "and the call runs code outside the repository on a type that is no known SDK's",
                )
            if found is not None:
                break
    if memo is not None:
        if run.flag_specific and memo.get(key) is not _PER_FLAG and len(key) == 9:
            memo[key] = _PER_FLAG
            key = (*key, flag_key)
        memo[key] = found
    return found


#: A :func:`key_refusal` memo entry whose answers are kept per flag key.
_PER_FLAG = object()


def failing_declarations(
    profile: Profile, repo_dir: str, accessor: str, positions: frozenset[int], version: object = None
) -> dict[str, tuple[Declaration, ...]]:
    """The repository declarations of ``accessor`` that fail the judge, per caller
    context: ``"production"`` (a declaration outside test code, judged with
    production callees) and ``"test"`` (any declaration, judged with test callees).

    A superset of what :func:`key_refusal` can answer for any one call: no
    caller's arity or position narrows it, and its answer for a call is exactly
    the failing declarations of the call's context that its program can load
    (:meth:`Profile.visible`). A context with none refuses no call, so the files
    calling the accessor in it need not be read at all. Memoised per run.
    """
    memo = source_index.run_memo("key_proof.failing_declarations")
    key = (profile.language, source_index.checkout_root(repo_dir), accessor, positions, version)
    if memo is not None and key in memo:
        return memo[key]
    declarations, unparsed = profile.declarations(repo_dir, accessor)
    if profile.value_bindings(repo_dir, accessor):
        unparsed = unparsed or "value"  # a value of the name: every caller is read, and refused
    found: dict[str, list[Declaration]] = {"production": [], "test": []}
    production = _Run(profile, repo_dir, False)
    tests = _Run(profile, repo_dir, True)
    for declaration in declarations:
        usable = [p for p in sorted(positions) if declaration.stringy_at(p)]
        if not usable:
            continue
        returned = profile.declared_return(declaration)
        if returned is not None and not returned[1]:
            # :func:`key_refusal` refuses it before judging: a read of a string or a number.
            if not profile.test_only(declaration, repo_dir):
                found["production"].append(declaration)
            found["test"].append(declaration)
            continue
        if not profile.test_only(declaration, repo_dir) and any(
            _judged(production, declaration, p) is not None for p in usable
        ):
            found["production"].append(declaration)
        if any(_judged(tests, declaration, p) is not None for p in usable):
            found["test"].append(declaration)
    result = {context: tuple(items) for context, items in found.items()}
    if unparsed is not None:
        result["unparsed"] = (unparsed,)  # type: ignore[assignment]
    if memo is not None:
        memo[key] = result
    return result
