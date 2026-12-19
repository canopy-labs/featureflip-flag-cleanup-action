"""Which Go tests can reach a flag read their shared setup helper pins.

``func newTestService(t) (ctx, *instance) { flags := &feature.InMemory{};
flags.SetFlag(Key, org, true); svc := pkg.NewService(…, flags, …); return ctx,
&instance{service: svc} }`` answers the read with the value the flag no longer has, so
a test that runs the read is about deleted code and goes. A test that never runs it is
not, and stays. This module decides which is which, or declines (``None``: the pin
keeps its refusal). It follows a CLOSED set of shapes and declines on anything else,
because a test KEPT wrongly runs the removed branch and a test DELETED wrongly only
loses coverage:

* the pin is a top-level statement of a plain test-file function ``H`` (not a test, not
  generic), on a local ``v`` that ``H`` declares once with ``:=``; ``v`` is used in ``H``
  only as the receiver of a store setter call and as ONE argument of a call ``NewService(…)``
  of the one function of that name in its package (not in a function literal);
* ``NewService`` hands that parameter to nothing but ``return &T{f: p}`` (one keyed
  field of the struct ``T`` the function returns);
* ``T``'s field ``f`` is spelled in the package only as its declaration, that one key, and
  ``recv.f`` inside a method of ``T`` on its own receiver, called (``recv.f.Read(…)``) or
  compared with ``nil``; the methods of ``T`` that spell it, and the methods of ``T`` that
  call those by name (any receiver), can run the read;
* ``H`` returns the service in a struct ``I`` (``svc := NewService(…)`` used once, as the
  value of one keyed field ``g`` of a literal of ``I`` in ``H``'s ``return``, or the call
  written there); ``I``'s field ``g`` is spelled in the package's tests only as that key and
  as ``x.g.Method(…)`` (a call, never a value), and no other literal of ``I`` is written;
* a function of the package's test files reaches the read when it calls ``x.g.M(…)`` for an
  ``M`` that can run it, or spells (by name) a function that reaches it. A reaching root
  that is not a ``TestXxx(t *testing.T)`` (a ``TestMain``, benchmark, fuzz, example, ``init``)
  declines.

A reaching test that writes the key itself is decided by that write, not here, and stays.
Any second pin of the removed value outside a test declines.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path

from tree_sitter import Node

from flag_cleanup.syntax import _parse, _walk

_FUNCTIONS = ("function_declaration", "method_declaration")
_ROOT_PREFIXES = ("Benchmark", "Fuzz", "Example")


def _text(node: Node) -> str:
    return node.text.decode("utf-8", "replace")


@dataclass(frozen=True)
class Plan:
    """What the proof decided: ``tests`` maps each file to the ``Test`` functions it deletes,
    in file order, and ``stub`` is the pin statement's ``(path, start, end)``."""

    stub: tuple[str, int, int]
    tests: dict[str, tuple[str, ...]]


@dataclass
class _File:
    path: str
    source: str
    root: Node
    clause: str


def _clause(root: Node) -> str | None:
    for child in root.named_children:
        if child.type == "package_clause":
            names = [c for c in child.named_children if c.type == "package_identifier"]
            return _text(names[0]) if names else None
    return None


def package_files(path: str, parse=_parse) -> list[_File] | None:
    """Every ``.go`` file of ``path``'s directory whose package is ``path``'s or its ``_test``
    twin, parsed; ``None`` when one fails to parse (nothing about it is proven)."""
    directory = Path(path).resolve().parent
    found: list[_File] = []
    for entry in sorted(directory.glob("*.go")):
        try:
            source = entry.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return None
        root = parse(source, "go")
        clause = _clause(root)
        if root.has_error or clause is None:
            return None
        found.append(_File(str(entry), source, root, clause))
    return found


def _base(clause: str) -> str:
    return clause[:-5] if clause.endswith("_test") else clause


def _name(node: Node) -> str:
    named = node.child_by_field_name("name")
    return _text(named) if named is not None else ""


def _body(node: Node) -> Node | None:
    return node.child_by_field_name("body")


def _statements(function: Node) -> list[Node]:
    body = _body(function)
    if body is None:
        return []
    listed = next((c for c in body.named_children if c.type == "statement_list"), None)
    return [c for c in (listed.named_children if listed is not None else []) if c.type != "comment"]


def _ancestor(node: Node, kinds: tuple[str, ...]) -> Node | None:
    current = node.parent
    while current is not None:
        if current.type in kinds:
            return current
        current = current.parent
    return None


def _enclosing_function(node: Node) -> Node | None:
    return _ancestor(node, _FUNCTIONS)


def _in_literal(node: Node, function: Node) -> bool:
    current = node.parent
    while current is not None and current.id != function.id:
        if current.type == "func_literal":
            return True
        current = current.parent
    return False


def _dot_imports(root: Node) -> bool:
    """Whether the file imports a package with ``.``, so its functions and variables are spelled
    as bare names."""
    return any(
        node.type == "import_spec" and any(c.type == "dot" for c in node.children) for node in _walk(root)
    )


def _receiver_type(method: Node) -> str:
    receiver = method.child_by_field_name("receiver")
    if receiver is None:
        return ""
    for node in _walk(receiver):
        if node.type == "type_identifier":
            return _text(node)
    return ""


def _receiver_name(method: Node) -> str:
    receiver = method.child_by_field_name("receiver")
    if receiver is None:
        return ""
    for node in _walk(receiver):
        if node.type == "identifier":
            return _text(node)
    return ""




def _inner(node: Node | None) -> Node | None:
    while node is not None and node.type == "literal_element" and node.named_child_count == 1:
        node = node.named_children[0]
    return node


def _literal_type(node: Node) -> str:
    """The simple type name of the composite literal holding ``node`` (a keyed element
    or its literal value), ``""`` when it is not a plain name."""
    current = node
    while current is not None and current.type != "composite_literal":
        current = current.parent
    if current is None:
        return ""
    written = current.child_by_field_name("type")
    return _text(written) if written is not None and written.type == "type_identifier" else ""


def _keyed_names(literal_value: Node) -> list[str]:
    return [
        _text(_inner([c for c in e.named_children if c.type != "comment"][0]))
        for e in literal_value.named_children
        if e.type == "keyed_element" and e.named_child_count >= 1
    ]


def _argument_position(call: Node, use: Node) -> int | None:
    arguments = call.child_by_field_name("arguments")
    if arguments is None:
        return None
    values = [c for c in arguments.named_children if c.type != "comment"]
    if any(c.type == "variadic_argument" for c in values):
        return None
    for position, value in enumerate(values):
        if value.id == use.id:
            return position
    return None


def _is_key(node: Node) -> bool:
    """Whether ``node`` is the key of a keyed element (``flags: v``), a field name and no use."""
    holder = node.parent
    if holder is None or holder.type != "literal_element" or holder.parent is None:
        return False
    keyed = holder.parent
    return keyed.type == "keyed_element" and keyed.named_children[0].id == holder.id


_IMPLICIT_METHODS = frozenset({
    "String", "Error", "Format", "GoString", "MarshalJSON", "UnmarshalJSON", "MarshalText", "UnmarshalText",
    "MarshalBinary", "UnmarshalBinary", "MarshalYAML", "UnmarshalYAML", "Unwrap", "Is", "As", "Close", "Read",
    "Write", "Scan", "Value", "Len", "Less", "Swap", "ServeHTTP", "LogValue", "Seek", "WriteTo", "ReadFrom",
})
_SUITE_HOOKS = ("Test", "Setup", "TearDown", "Before", "After", "Benchmark", "Fuzz", "Example")


def _imports(root: Node) -> set[str]:
    names: set[str] = set()
    for node in _walk(root):
        if node.type == "import_spec":
            alias = node.child_by_field_name("name")
            path = node.child_by_field_name("path")
            if alias is not None:
                names.add(_text(alias))
            elif path is not None:
                names.add(_text(path).strip('"').rsplit("/", 1)[-1])
    return names


def _testing_parameters(declaration: Node) -> set[str]:
    names: set[str] = set()
    parameters = declaration.child_by_field_name("parameters")
    for parameter in parameters.named_children if parameters is not None else ():
        kind = parameter.child_by_field_name("type")
        if kind is not None and re.fullmatch(r"\*?testing\.(?:T|B|F|M|TB)", "".join(_text(kind).split())):
            names.update(_text(n) for n in parameter.children_by_field_name("name"))
    return names


def _edges(file: "_File", declaration: Node) -> tuple[set[str], set[str]]:
    """``(functions, methods)`` the declaration can call or take by name."""
    funcs: set[str] = set()
    methods: set[str] = set()
    packages = _imports(file.root)
    quiet = _testing_parameters(declaration)
    for node in _walk(_body(declaration) or declaration):
        if node.type == "identifier":
            funcs.add(_text(node))
        elif node.type == "field_identifier":
            parent = node.parent
            operand = parent.child_by_field_name("operand") if parent is not None and parent.type == "selector_expression" else None
            if operand is not None and operand.type == "identifier" and _text(operand) in quiet:
                continue
            methods.add(_text(node))
            if operand is not None and operand.type == "identifier" and _text(operand) in packages:
                funcs.add(_text(node))
    return funcs, methods


def _close(
    every: "dict[str, list[tuple[_File, Node]]]", funcs: set[str], methods: set[str]
) -> tuple[set[str], set[str]]:
    """The declarations that reach any of the given names, by the edges of :func:`_edges`."""
    funcs, methods = set(funcs), set(methods)
    changed = True
    while changed:
        changed = False
        for name, declarations in every.items():
            for file, declaration in declarations:
                is_method = declaration.type == "method_declaration"
                if name in (methods if is_method else funcs):
                    continue
                called_funcs, called_methods = _edges(file, declaration)
                if called_funcs & funcs or called_methods & methods:
                    (methods if is_method else funcs).add(name)
                    changed = True
    return funcs, methods


def _declared_names(node: Node) -> set[str]:
    return {_text(n) for n in node.named_children if n.type == "identifier"}


def _writes_only_locals(declaration: Node, file: "_File", package_vars: set[str]) -> bool:
    """Whether a test about to be deleted assigns only to variables it declares itself, never to a
    package variable, a field or element reached from one, or a captured outer variable; a kept
    function could read what it would have written."""
    clean: set[str] = set()   # locals declared from values that reach no package variable
    local: set[str] = set()
    packages = _imports(file.root)

    shallow: set[str] = set()  # locals built from a literal: only their own fields may be written

    def pkg_selector(n: Node) -> bool:
        if n.type != "selector_expression":
            return False
        operand = n.child_by_field_name("operand")
        parent = n.parent
        called = parent is not None and parent.type == "call_expression" \
            and parent.child_by_field_name("function") is not None and parent.child_by_field_name("function").id == n.id
        return operand is not None and operand.type == "identifier" and _text(operand) in packages and not called

    def reaches_outside(value: Node) -> str | None:
        """None when the local this value initialises cannot alias a package variable;
        else ``"deep"`` is never returned: ``"dirty"``, or ``"shallow"`` for a fresh literal."""
        core = value
        while core.type in ("parenthesized_expression", "unary_expression") and core.named_children:
            core = core.named_children[0]
        if core.type == "composite_literal":
            return "dirty" if any(n.type == "identifier" and _text(n) in package_vars for n in _walk(core)) else "shallow"
        if core.type == "call_expression":
            arguments = core.child_by_field_name("arguments")
            for n in _walk(arguments) if arguments is not None else ():
                if (n.type == "identifier" and _text(n) in package_vars) or pkg_selector(n):
                    return "dirty"
            return None
        if core.type in ("int_literal", "interpreted_string_literal", "raw_string_literal", "true", "false", "nil",
                         "float_literal", "rune_literal"):
            return "shallow"
        base = core
        while base.type in ("selector_expression", "index_expression", "slice_expression", "parenthesized_expression"):
            inner = base.child_by_field_name("operand") or (base.named_children[0] if base.named_children else None)
            if inner is None:
                return "dirty"
            if pkg_selector(base):
                return "dirty"
            base = inner
        if base.type == "identifier" and _text(base) not in package_vars:
            return None
        return "dirty"

    for n in _walk(declaration):
        if n.type == "parameter_declaration":
            local.update(_text(x) for x in n.children_by_field_name("name"))
        elif n.type == "short_var_declaration":
            left, right = n.child_by_field_name("left"), n.child_by_field_name("right")
            names = _declared_names(left) if left is not None else set()
            local.update(names)
            values = right.named_children if right is not None else []
            if len(values) == len(names):
                for name, value in zip([_text(c) for c in left.named_children], values):
                    verdict = reaches_outside(value)
                    if verdict != "dirty":
                        clean.add(name)
                        if verdict == "shallow":
                            shallow.add(name)
            elif len(values) == 1 and reaches_outside(values[0]) != "dirty":
                clean.update(names)
        elif n.type == "var_spec":
            names = {_text(x) for x in n.children_by_field_name("name")}
            local.update(names)
            value = n.child_by_field_name("value")
            if value is None:
                clean.update(names)
                shallow.update(names)
            elif reaches_outside(value) != "dirty":
                clean.update(names)
        elif n.type == "range_clause":
            left = n.child_by_field_name("left")
            if left is not None:
                local.update(_declared_names(left))

    def root(node: Node) -> Node | None:
        while node.type in ("selector_expression", "index_expression", "parenthesized_expression", "slice_expression") \
                or (node.type == "unary_expression" and _text(node).startswith("*")):
            inner = node.child_by_field_name("operand") or (node.named_children[0] if node.named_children else None)
            if inner is None:
                return None
            node = inner
        return node

    targets: list[Node] = []
    for n in _walk(declaration):
        if n.type == "assignment_statement":
            left = n.child_by_field_name("left")
            targets.extend(left.named_children if left is not None else [])
        elif n.type in ("inc_statement", "dec_statement"):
            targets.extend(n.named_children[:1])
        elif n.type == "unary_expression" and _text(n).startswith("&"):
            inner = root(n.named_children[0]) if n.named_children else None
            if inner is not None and inner.type == "identifier" and _text(inner) in package_vars:
                return False
    for target in targets:
        if target.type == "identifier":
            if _text(target) != "_" and _text(target) not in local:
                return False
            continue
        base = root(target)
        if base is None or base.type != "identifier" or _text(base) not in clean:
            return False
        if _text(base) in shallow and not (
            target.type in ("selector_expression", "index_expression") and target.child_by_field_name("operand") is not None
            and target.child_by_field_name("operand").type == "identifier"
        ):
            return False
    return True


#: Process-wide state a test that goes could change and a kept test observe: ``package -> names``
#: (a trailing ``*`` is a prefix; a bare ``*`` is every name).
_PROCESS_GLOBALS: dict[str, tuple[str, ...]] = {
    "os": ("Setenv", "Unsetenv", "Clearenv", "Chdir"),
    "flag": ("Set", "CommandLine"),
    "http": ("DefaultServeMux", "DefaultClient", "DefaultTransport", "Handle", "HandleFunc"),
    "log": ("Set*",),
    "slog": ("SetDefault",),
    "signal": ("*",),
    "rand": ("Seed",),
    "time": ("Local",),
    "runtime": ("GOMAXPROCS", "SetFinalizer"),
    "debug": ("Set*",),
    "otel": ("Set*",),
    "prometheus": ("MustRegister", "Register", "DefaultRegisterer"),
    "expvar": ("Publish",),
    "viper": ("Set*",),
    "zerolog": ("SetGlobalLevel",),
    "zap": ("ReplaceGlobals",),
    "sql": ("Register",),
    "gob": ("Register",),
}


#: The names of :data:`_PROCESS_GLOBALS` that are values, not functions: reading one changes nothing.
_GLOBAL_VALUES = frozenset(
    {"CommandLine", "DefaultServeMux", "DefaultClient", "DefaultTransport", "DefaultRegisterer", "Local"}
)
#: The only methods a test may call on one of those values: they ask, they never change, and
#: their result is a plain value or a fresh copy (``Lookup`` and ``Args`` alias the global, so they
#: are not here).
_READ_ONLY_METHODS = frozenset({"Parsed", "NArg", "Arg", "Name", "Clone", "String"})


def _asked_use(top: Node) -> bool:
    """Whether the expression ``top`` is the receiver of an immediately called method of
    :data:`_READ_ONLY_METHODS`, or is compared with ``nil``."""
    parent = top.parent
    if parent is None:
        return False
    if parent.type == "selector_expression":
        operand = parent.child_by_field_name("operand")
        field = parent.child_by_field_name("field")
        call = parent.parent
        return (
            operand is not None and operand.id == top.id and field is not None
            and _text(field) in _READ_ONLY_METHODS
            and call is not None and call.type == "call_expression"
            and call.child_by_field_name("function") is not None
            and call.child_by_field_name("function").id == parent.id
        )
    if parent.type == "binary_expression":
        return any(_text(c) in ("==", "!=") for c in parent.children if not c.is_named) and any(
            c.type == "nil" for c in parent.children
        )
    return False


def _only_asked(node: Node) -> bool:
    """Whether ``node`` (a global value such as ``flag.CommandLine``) is used only to be asked:
    the receiver of an immediately called read-only method, directly or after a type assertion, or
    compared with ``nil``. It may be bound once, by ``v := G.(T)`` or ``v, ok := G.(T)``, when every
    use of ``v`` is such a use as well. Never passed, returned, indexed or assigned."""
    top = node
    while top.parent is not None and top.parent.type in ("parenthesized_expression", "type_assertion_expression"):
        top = top.parent
    if top == node and _asked_use(top):
        return True
    if top != node and _asked_use(top):
        return top.parent is not None and top.parent.type != "binary_expression"
    expressions = top.parent
    declaration = expressions.parent if expressions is not None else None
    if declaration is None or declaration.type != "short_var_declaration" or top == node:
        return False
    right = declaration.child_by_field_name("right")
    left = declaration.child_by_field_name("left")
    if right is None or right.id != expressions.id or left is None or len(right.named_children) != 1:
        return False
    names = left.named_children
    if not names or names[0].type != "identifier" or _text(names[0]) == "_":
        return False
    bound = names[0]
    function = declaration
    while function.parent is not None and function.type not in ("function_declaration", "method_declaration", "func_literal"):
        function = function.parent
    return all(
        n.id == bound.id or go_package_state.is_struct_field_key(n) or _asked_use(n)
        for n in _walk(function)
        if n.type == "identifier" and _text(n) == _text(bound)
    )


def _import_targets(root: Node) -> dict[str, str]:
    """``spelled name -> last element of the import path`` for each import of a file."""
    found: dict[str, str] = {}
    for node in _walk(root):
        if node.type != "import_spec":
            continue
        path = node.child_by_field_name("path")
        if path is None:
            continue
        last = _text(path).strip('"`').rsplit("/", 1)[-1]
        alias = node.child_by_field_name("name")
        found[_text(alias) if alias is not None else last] = last
    return found


def _touches_process_global(file: "_File", node: Node) -> bool:
    """Whether ``node`` spells a name of :data:`_PROCESS_GLOBALS` through its package."""
    targets = _import_targets(file.root)
    for n in _walk(node):
        if n.type != "selector_expression":
            continue
        operand, field = n.child_by_field_name("operand"), n.child_by_field_name("field")
        if operand is None or field is None or operand.type != "identifier":
            continue
        package = targets.get(_text(operand))
        if _text(field) in _GLOBAL_VALUES and package in _PROCESS_GLOBALS and _only_asked(n):
            continue  # ``flag.CommandLine.Parsed()``, ``http.DefaultTransport.(*http.Transport)``: a read
        for pattern in _PROCESS_GLOBALS.get(package or "", ()):
            name = _text(field)
            if pattern == "*" or name == pattern or (pattern.endswith("*") and name.startswith(pattern[:-1])):
                return True
    return False


_VISIT_LIMIT = 20000


def _isolated(
    files: "list[_File]", deleted: "list[tuple[_File, Node]]", every, package_named, linked=None,
) -> bool:
    """Whether the tests that go cannot change anything a test that stays could see.

    Every function the deleted tests reach is followed: a bare name of the same package and a
    ``pkg.F`` of a checkout package. Methods are followed by package, never by name, because a
    method can run without its name being spelled (``sort.Sort`` calls ``Swap``, ``fmt`` calls
    ``String``, ``json.Marshal`` calls ``MarshalJSON``): every method of every package loaded is
    followed, and a package is loaded when reached code names it (a selector, a qualified type) or
    a loaded package's type declarations do (a field or an embedded type). A value can only be of
    a type whose package some code it came through names, so this reaches every method that can
    run. A value can also arrive through a library holding what a package's ``init`` gave it
    (``sql.Register`` then ``sql.Open``), and every package linked into the test binary may have
    done that: so every checkout package the test directory imports, directly or not, blank
    imports included, is loaded too (``linked(file)`` lists a file's; without it, nothing is
    proven). Each one may
    write only locals it allocated itself, may only read the package variables it mentions, and
    may not touch the process globals of :data:`_PROCESS_GLOBALS`
    (:mod:`flag_cleanup.go_package_state` holds the closed lists)."""
    packages: dict[str, dict] = {}   # directory -> files, funcs, vars, errors, structs, types, ...
    resolved: dict[tuple[str, str], str | None] = {}
    work: list[tuple[_File, Node]] = []
    # A file's linked package directories: what one of its qualifiers names when the exact lookup
    # cannot say which (a clause unlike the path, a replaced or vendored module).
    links: dict[str, list[str]] = {}
    # Per file, the names of its imports no build can read from the checkout: their packages are not ours.
    outside: dict[str, set[str]] = {}
    unknown: list[bool] = [False]

    def load(members: "list[_File]", keep_tests: bool) -> str:
        directory = os.path.dirname(members[0].path)
        if directory in packages:
            return directory
        chosen = [m for m in members if keep_tests or not m.path.endswith("_test.go")]
        index: dict = {
            "files": chosen, "funcs": {}, "vars": set(go_package_state.variables(chosen)),
            "errors": go_package_state.immutable_errors(chosen), "structs": go_package_state.safe_structs(chosen),
        }
        funcs: dict[str, list] = {}
        names: set[str] = set()
        for m in chosen:
            for d in m.root.named_children:
                if d.type == "function_declaration":
                    funcs.setdefault(_name(d), []).append((m, d))
                elif d.type == "method_declaration":
                    work.append((m, d))
                if d.type in ("var_declaration", "const_declaration", "type_declaration", "function_declaration"):
                    names.update(
                        _text(n) for n in _walk(d)
                        if n.type in ("identifier", "type_identifier") and n.parent is not None
                        and n.parent.type in ("var_spec", "const_spec", "type_spec", "type_alias", "function_declaration")
                        and n.parent.child_by_field_name("name") is not None
                        and n.parent.child_by_field_name("name").id == n.id
                    )
        index["funcs"] = funcs
        index["names"] = names
        packages[directory] = index
        for m in chosen:
            answer = linked(m) if linked is not None else None
            if answer is None:
                unknown[0] = True  # an import that may name a package of the checkout, unread
                links[m.path] = []
                continue
            found_all, outside[m.path] = answer
            links[m.path] = [load(found, False) for found in found_all if found]
        for m in chosen:
            for d in m.root.named_children:
                if d.type == "type_declaration":
                    for n in _walk(d):
                        if n.type == "package_identifier":
                            resolve_alias(m, _text(n))
        return directory

    def resolve_alias(file: "_File", alias: str) -> str | None:
        if package_named is None:
            return None
        pkey = (file.path, alias)
        if pkey not in resolved:
            found = package_named(file, alias)
            resolved[pkey] = load(found, False) if found else None
        return resolved[pkey]

    if linked is None:
        return False
    load(files, True)
    seen: set[tuple[str, int]] = set()
    work.extend(deleted)
    while work:
        if unknown[0]:
            return False
        file, declaration = work.pop()
        key = (file.path, declaration.start_byte)
        if key in seen:
            continue
        seen.add(key)
        if len(seen) > _VISIT_LIMIT:
            return False
        if go_package_state.is_startup(declaration):
            continue  # ``init`` and ``TestMain`` run before any test, before and after alike
        if declaration.type in ("function_declaration", "method_declaration") \
                and declaration.child_by_field_name("body") is None:
            return False  # its body is elsewhere (``//go:linkname``, assembly): nothing here to judge
        directory = os.path.dirname(file.path)
        here = packages[directory]
        # The struct set comes from the package's other files, so it is part of the key.
        cache_key = (file.path, hash(file.source), declaration.start_byte, frozenset(here["structs"]))
        verdict = _VERDICTS.get(cache_key)
        if verdict is None:
            verdict = not _touches_process_global(file, declaration) and go_package_state.writes_only_owned(
                declaration, here["structs"]
            )
            _VERDICTS[cache_key] = verdict
        if not verdict:
            return False
        if _dot_imports(file.root):
            return False  # a dot import's names are spelled bare, which this walk reads as the package's own
        imported = _imports(file.root)
        qualified: dict[str, set[str]] = {}
        qualified_errors: dict[str, set[str]] = {}
        for node in _walk(declaration):
            if node.type == "identifier":
                work.extend(here["funcs"].get(_text(node), ()))
            elif node.type == "package_identifier" and _text(node) in imported:
                resolve_alias(file, _text(node))  # a qualified type: its package's methods can run
            elif node.type == "selector_expression":
                operand, field = node.child_by_field_name("operand"), node.child_by_field_name("field")
                if operand is None or field is None:
                    continue
                name = _text(field)
                # ``x.Name`` may be a package's function or a method of a value: the methods are
                # already followed with their package, so only the function is looked up here. ``x``
                # is a qualifier unless a local or this package binds it, whatever the import's path
                # suggests; when the exact lookup cannot name its package, every package the file
                # links stands in for it.
                alias = _text(operand) if operand.type == "identifier" else None
                if alias is None or (alias not in imported and (
                        alias in here["names"] or go_scope.local_binding(operand, alias) is not None)):
                    continue
                target = resolve_alias(file, alias) if alias in imported else None
                if target is not None:
                    qualified[alias] = packages[target]["vars"]
                    qualified_errors[alias] = packages[target]["errors"]
                    work.extend(packages[target]["funcs"].get(name, ()))
                    continue
                candidates = links.get(file.path, [])
                if not candidates or alias in outside.get(file.path, ()):
                    continue  # no build reads this package from the checkout: it is not ours
                qualified[alias] = set().union(*(packages[c]["vars"] for c in candidates))
                qualified_errors[alias] = set()
                for c in candidates:
                    work.extend(packages[c]["funcs"].get(name, ()))
        if not go_package_state.reads_only(
            file.root, declaration, here["vars"], qualified, {}, _import_targets(file.root),
            here["errors"], qualified_errors,
        ):
            return False
    return not unknown[0]


#: ``(path, source hash, start, package structs)`` -> whether a reached function passes the write and
#: process-global checks.
_VERDICTS: dict[tuple[str, int, int, frozenset[str]], bool] = {}


def _argument_count(call: Node) -> int:
    arguments = call.child_by_field_name("arguments")
    return -1 if arguments is None else len([c for c in arguments.named_children if c.type != "comment"])


def _parameter_count(function: Node) -> int:
    parameters = function.child_by_field_name("parameters")
    if parameters is None:
        return -2
    total = 0
    for declaration in parameters.named_children:
        if declaration.type == "comment":
            continue
        if declaration.type != "parameter_declaration":
            return -2
        total += max(1, len(declaration.children_by_field_name("name")))
    return total


def _parameter_name(function: Node, position: int) -> str | None:
    parameters = function.child_by_field_name("parameters")
    if parameters is None or function.child_by_field_name("type_parameters") is not None:
        return None
    names: list[str] = []
    for declaration in parameters.named_children:
        if declaration.type != "parameter_declaration":
            return None  # a variadic parameter or anything else
        found = [_text(c) for c in declaration.named_children if c.type == "identifier"]
        # `name Type` has one identifier before its type; a bare type has none that is a name.
        if not found or declaration.child_by_field_name("name") is None and len(found) == 0:
            return None
        names.extend(_text(n) for n in declaration.children_by_field_name("name"))
    return names[position] if position < len(names) else None


def prove(
    path: str,
    statement: Node,
    store_methods: frozenset[str],
    removed: bool,
    package_of,
    sites_elsewhere,
    parse=_parse,
    package_named=None,
    linked=None,
) -> Plan | None:
    """The tests that can reach the read the pin ``statement`` of ``path`` answers, or
    ``None``. ``package_of(call_function, file_root)`` returns the ``_File`` list of the
    package a call's callee is declared in (``None`` unknown); ``sites_elsewhere(file)``
    returns each decided setter ``(start, end, value)`` of the key in a parsed file; ``removed`` is the value the run removes."""
    files = package_files(path, parse)
    if files is None:
        return None
    here = next((f for f in files if f.path == str(Path(path).resolve())), None)
    if here is None or not here.path.endswith("_test.go"):
        return None
    # The caller's node belongs to its own parse; the proof works on this one.
    statement = next(
        (n for n in _walk(here.root)
         if n.type == statement.type and (n.start_byte, n.end_byte) == (statement.start_byte, statement.end_byte)),
        None,
    )
    if statement is None:
        return None
    helper = _enclosing_function(statement)
    if helper is None or helper.type != "function_declaration" or helper.child_by_field_name("type_parameters"):
        return None
    helper_name = _name(helper)
    if helper_name.startswith(("Test", *_ROOT_PREFIXES)) or helper_name in ("init", "main"):
        return None
    body_statements = _statements(helper)
    if not any(s.id == statement.id for s in body_statements):
        return None
    call = statement.named_children[0] if statement.named_child_count == 1 else None
    function = call.child_by_field_name("function") if call is not None else None
    if function is None or function.type != "selector_expression":
        return None
    receiver = function.child_by_field_name("operand")
    if receiver is None or receiver.type != "identifier":
        return None
    store = _text(receiver)
    # (1) the store is a local of the helper, declared once, before the pin.
    declaration = None
    for candidate in body_statements:
        if candidate.type == "short_var_declaration":
            left = candidate.child_by_field_name("left")
            if left is not None and [_text(n) for n in left.named_children] == [store]:
                if declaration is not None:
                    return None
                declaration = candidate
    if declaration is None or declaration.start_byte > statement.start_byte:
        return None
    other_binders = [
        n for n in _walk(helper)
        if n.type == "identifier" and _text(n) == store
        and n.parent is not None
        and (n.parent.type in ("parameter_declaration", "var_spec", "range_clause", "receive_statement")
             or (n.parent.type == "expression_list" and n.parent.parent is not None
                 and n.parent.parent.type in ("short_var_declaration", "assignment_statement")
                 and n.parent.parent.child_by_field_name("left") is not None
                 and n.parent.parent.child_by_field_name("left").id == n.parent.id
                 and n.parent.parent.id != declaration.id))
    ]
    if other_binders:
        return None
    handed: list[tuple[Node, Node]] = []  # (call, argument) the store is passed in
    for use in _walk(helper):
        if use.type != "identifier" or _text(use) != store or _is_key(use):
            continue
        if use.parent is not None and use.parent.type == "expression_list" and use.parent.parent is not None \
                and use.parent.parent.id == declaration.id:
            continue
        if _in_literal(use, helper):
            return None
        parent = use.parent
        if parent is not None and parent.type == "selector_expression" and parent.child_by_field_name("operand") is not None \
                and parent.child_by_field_name("operand").id == use.id:
            field = parent.child_by_field_name("field")
            outer = parent.parent
            if (
                field is not None and _text(field) in store_methods and outer is not None
                and outer.type == "call_expression" and outer.child_by_field_name("function").id == parent.id
            ):
                continue
            return None
        if parent is not None and parent.type == "argument_list" and parent.parent is not None \
                and parent.parent.type == "call_expression":
            handed.append((parent.parent, use))
            continue
        return None
    if len(handed) != 1:
        return None
    constructor_call, argument = handed[0]
    position = _argument_position(constructor_call, argument)
    if position is None:
        return None
    callee = constructor_call.child_by_field_name("function")
    if callee is None:
        return None
    if callee.type == "identifier":
        library = files
        constructor_name = _text(callee)
    elif callee.type == "selector_expression" and callee.child_by_field_name("operand") is not None \
            and callee.child_by_field_name("operand").type == "identifier":
        library = package_of(callee, here.root)
        constructor_name = _text(callee.child_by_field_name("field"))
    else:
        return None
    if library is None:
        return None
    declared = [
        d for f in library for d in f.root.named_children
        if d.type == "function_declaration" and _name(d) == constructor_name
    ]
    if len(declared) != 1:
        return None
    constructor = declared[0]
    if _parameter_count(constructor) != _argument_count(constructor_call):
        return None
    parameter = _parameter_name(constructor, position)
    if parameter is None or parameter == "_":
        return None
    # (2) the constructor hands the parameter to one keyed field of the struct it returns.
    uses = [
        n for n in _walk(_body(constructor) or constructor)
        if n.type == "identifier" and _text(n) == parameter and not _is_key(n)
    ]
    if len(uses) != 1:
        return None
    holder = uses[0].parent
    while holder is not None and holder.type == "literal_element":
        holder = holder.parent
    element = holder
    if element is None or element.type != "keyed_element":
        return None
    parts = [c for c in element.named_children if c.type != "comment"]
    if len(parts) != 2 or _inner(parts[1]) is None or _inner(parts[1]).id != uses[0].id:
        return None
    field_name = _text(_inner(parts[0]))
    struct_name = _literal_type(element)
    returned = element.parent
    if not struct_name or returned is None:
        return None
    literal = returned.parent
    returning = literal.parent if literal is not None else None
    if returning is not None and returning.type == "unary_expression":
        returning = returning.parent
    if returning is None or returning.type != "expression_list" or returning.parent is None \
            or returning.parent.type != "return_statement" or returning.named_child_count != 1:
        return None
    if _enclosing_function(returning) is None or _enclosing_function(returning).id != constructor.id:
        return None
    if field_name[:1].isupper():
        return None
    result = constructor.child_by_field_name("result")
    if result is None or _text(result).lstrip("*") != struct_name:
        return None
    # (3) the field is read only inside methods of the struct, on their receiver.
    readers: set[str] = set()
    methods: dict[str, list[Node]] = {}
    for f in library:
        if _base(f.clause) != _base(library[0].clause) and f.clause != library[0].clause:
            continue
        for d in f.root.named_children:
            if d.type == "method_declaration" and _receiver_type(d) == struct_name:
                methods.setdefault(_name(d), []).append(d)
    # A method a standard library interface asks for runs when fmt, log, errors or an encoder is handed
    # the value, which the name graph cannot see: a type declaring one is not followed.
    if set(methods) & _IMPLICIT_METHODS:
        return None
    declared_fields = 0
    for f in library:
        for node in _walk(f.root):
            if node.type == "field_identifier" and _text(node) == field_name:
                parent = node.parent
                if parent is not None and parent.type == "field_declaration":
                    owner = _ancestor(parent, ("type_spec",))
                    if owner is not None and _name(owner) == struct_name:
                        declared_fields += 1
                        continue
                    continue  # another struct's own field of that name: spelled only through its values, below
                if parent is None or parent.type != "selector_expression":
                    return None
                operand = parent.child_by_field_name("operand")
                method = _enclosing_function(node)
                if method is None or method.type != "method_declaration" or _receiver_type(method) != struct_name:
                    return None
                if operand is None or operand.type != "identifier" or _text(operand) != _receiver_name(method):
                    return None
                outer = parent.parent
                ok = False
                if outer is not None and outer.type == "selector_expression" and outer.child_by_field_name("operand").id == parent.id:
                    chain = outer.parent
                    ok = chain is not None and chain.type == "call_expression" and chain.child_by_field_name("function").id == outer.id
                elif outer is not None and outer.type == "binary_expression":
                    other = [c for c in outer.named_children if c.id != parent.id]
                    ok = len(other) == 1 and other[0].type == "nil" and _text(outer.child_by_field_name("operator")) in ("==", "!=")
                if not ok:
                    return None
                readers.add(_name(method))
            elif node.type == "identifier" and _text(node) == field_name:
                parent = node.parent
                if parent is not None and parent.type == "literal_element":
                    keyed = parent.parent
                    if keyed is not None and keyed.type == "keyed_element" and keyed.named_children[0].id == parent.id \
                            and _literal_type(keyed) == struct_name and keyed.id != element.id:
                        return None
    if declared_fields != 1 or not readers:
        return None
    # No literal of the struct but the constructor's names the field, and none is positional.
    for f in library:
        for node in _walk(f.root):
            if node.type != "composite_literal" or node.id == literal.id:
                continue
            written = node.child_by_field_name("type")
            if written is not None and _text(written).lstrip("*&") == struct_name:
                value = node.child_by_field_name("body")
                if value is None or any(c.type != "keyed_element" for c in value.named_children):
                    return None
    # (4) the methods that can run the read: those that spell the field, and those that call them by name.
    reaching = set(readers)
    changed = True
    while changed:
        changed = False
        for name, declarations in methods.items():
            if name in reaching:
                continue
            for declaration in declarations:
                spelled = {
                    _text(n) for n in _walk(_body(declaration) or declaration)
                    if n.type in ("field_identifier", "identifier")
                }
                if spelled & reaching:
                    reaching.add(name)
                    changed = True
                    break
    # (5) the helper returns the service in a struct of the tests.
    service_use: Node | None = None
    holder_call = constructor_call.parent
    service_name: str | None = None
    inline = _ancestor(constructor_call, ("keyed_element",))
    if holder_call is not None and holder_call.type == "expression_list" and holder_call.parent is not None \
            and holder_call.parent.type == "short_var_declaration" and holder_call.parent.parent is not None \
            and holder_call.parent.parent.parent is not None \
            and holder_call.parent.parent.parent.parent is not None \
            and holder_call.parent.parent.parent.parent.id == helper.id:
        left = holder_call.parent.child_by_field_name("left")
        names = [_text(n) for n in left.named_children] if left is not None else []
        if len(names) != 1:
            return None
        service_name = names[0]
        found = [
            n for n in _walk(helper)
            if n.type == "identifier" and _text(n) == service_name and not _is_key(n)
            and not (n.parent is not None and n.parent.type == "expression_list" and n.parent.parent is not None
                     and n.parent.parent.id == holder_call.parent.id)
        ]
        if len(found) != 1:
            return None
        service_use = found[0]
    elif inline is not None and inline.parent is not None:
        service_use = constructor_call
    else:
        return None
    element2 = service_use.parent
    while element2 is not None and element2.type not in ("keyed_element",):
        if element2.type != "literal_element":
            return None
        element2 = element2.parent
    if element2 is None:
        return None
    parts2 = [c for c in element2.named_children if c.type != "comment"]
    if len(parts2) != 2 or _inner(parts2[1]) is None or _inner(parts2[1]).id != service_use.id:
        return None
    service_field = _text(_inner(parts2[0]))
    instance_type = _literal_type(element2)
    literal2 = element2.parent.parent
    returning2 = literal2.parent if literal2 is not None else None
    if returning2 is not None and returning2.type == "unary_expression":
        returning2 = returning2.parent
    if not instance_type or returning2 is None or returning2.type != "expression_list" \
            or returning2.parent is None or returning2.parent.type != "return_statement":
        return None
    if _enclosing_function(returning2) is None or _enclosing_function(returning2).id != helper.id:
        return None
    if _in_literal(returning2, helper):
        return None
    # (6) the service field of the instance struct is called, never passed.
    tests = [f for f in files if f.path.endswith("_test.go")]
    reaching_roots: dict[str, tuple[_File, Node]] = {}
    direct: set[str] = set()
    every: dict[str, list[tuple[_File, Node]]] = {}
    for f in tests:
        for d in f.root.named_children:
            if d.type not in _FUNCTIONS:
                continue
            every.setdefault(_name(d), []).append((f, d))
        for node in _walk(f.root):
            if node.type == "field_identifier" and _text(node) == service_field:
                parent = node.parent
                if parent is not None and parent.type == "field_declaration":
                    continue
                if parent is None or parent.type != "selector_expression":
                    return None
                chain = parent.parent
                if not (
                    chain is not None and chain.type == "selector_expression"
                    and chain.child_by_field_name("operand").id == parent.id
                    and chain.parent is not None and chain.parent.type == "call_expression"
                    and chain.parent.child_by_field_name("function").id == chain.id
                ):
                    return None
                called = _text(chain.child_by_field_name("field"))
                if called in reaching:
                    owner = _enclosing_function(node)
                    if owner is None:
                        return None
                    direct.add(_name(owner) if owner.type == "function_declaration" else "." + _name(owner))
            elif node.type == "identifier" and _text(node) == service_field:
                parent = node.parent
                if parent is not None and parent.type == "literal_element":
                    keyed = parent.parent
                    if keyed is not None and keyed.type == "keyed_element" and keyed.named_children[0].id == parent.id \
                            and _literal_type(keyed) == instance_type and keyed.id != element2.id:
                        return None
            elif node.type == "composite_literal" and node.id != literal2.id:
                written = node.child_by_field_name("type")
                if written is not None and _text(written).lstrip("*&") == instance_type:
                    value = node.child_by_field_name("body")
                    if value is None or any(c.type != "keyed_element" for c in value.named_children):
                        return None
                    if service_field in _keyed_names(value):
                        return None
    # (7) the functions that reach the read. An edge is a bare name of a package function, a selector
    # `x.Name` onto a METHOD called Name, or `pkg.Name` onto a function when `pkg` is an imported
    # package; a selector on a `*testing.T`-like parameter makes none.
    reached_funcs = {n for n in direct if not n.startswith(".")}
    reached_methods = {n[1:] for n in direct if n.startswith(".")}
    reached_funcs, reached_methods = _close(every, reached_funcs, reached_methods)
    reached = reached_funcs | reached_methods
    # (7b) the graph is by name, so it is complete only when nothing runs code by another road:
    # reflection, a package-level initialiser, the helper itself, a setup or cleanup hook.
    if helper_name in reached_funcs:
        return None
    for f in tests:
        for node in _walk(f.root):
            if node.type == "import_spec" and _text(node).strip().strip('"') .endswith("reflect"):
                return None
        for declaration in f.root.named_children:
            if declaration.type in ("var_declaration", "const_declaration"):
                spelled = {_text(n) for n in _walk(declaration) if n.type in ("identifier", "field_identifier")}
                if spelled & reached:
                    return None
    # Implicit dispatch: a method of ANY type of the tests that reaches the read may be run by fmt,
    # net/http, sort, a suite runner (Stringer, Handler, ...): which interfaces a test type satisfies
    # is not modelled, so none may reach.
    for name in reached_methods:
        for f, declaration in every.get(name, ()):
            if declaration.type == "method_declaration":
                return None
    # (7c) a reaching name is only ever the callee of a direct call: not assigned, passed, returned,
    # taken as a method value or stored, since a kept function could then run it behind a value.
    used = reached | set(direct)
    for f in tests:
        for node in _walk(f.root):
            if node.type not in ("identifier", "field_identifier") or _text(node) not in used:
                continue
            parent = node.parent
            if parent is None:
                continue
            if parent.type in ("function_declaration", "method_declaration") and parent.child_by_field_name("name") is not None \
                    and parent.child_by_field_name("name").id == node.id:
                continue
            call = parent
            if parent.type == "selector_expression" and parent.child_by_field_name("field") is not None \
                    and parent.child_by_field_name("field").id == node.id:
                call = parent.parent
                function = parent
            else:
                function = node
            if call is not None and call.type == "call_expression" and call.child_by_field_name("function") is not None \
                    and call.child_by_field_name("function").id == function.id:
                continue
            return None
    package_vars = {
        _text(n)
        for g in files
        for d in g.root.named_children if d.type == "var_declaration"
        for n in _walk(d) if n.type == "identifier" and n.parent is not None and n.parent.type == "var_spec"
        and n.parent.named_children and n.parent.named_children[0].id == n.id
    }
    # (8) the roots that reach must be tests, and only tests that do not write the key go. A test that
    # goes could change state a kept test reads, through a call (a getter handing out a package map, a
    # pointer method on a package variable, ``os.Setenv``), which a read of its assignments cannot show:
    # so every package-level variable must be set once, and see :func:`_isolated`.
    deleted: dict[str, list[str]] = {}
    gone_declarations: list[tuple[_File, Node]] = []
    via_funcs, via_methods = _close(every, {helper_name}, set())
    for name in sorted(reached_funcs):
        for f, declaration in every.get(name, ()):
            if declaration.type == "method_declaration" and f.path.endswith("_test.go") \
                    and name.startswith(_SUITE_HOOKS):
                return None  # a suite runner dispatches these by reflection
            if declaration.type != "function_declaration":
                continue
            if name == helper_name:
                continue
            if name.startswith(_ROOT_PREFIXES) or name in ("TestMain", "init", "main"):
                return None
            if not name.startswith("Test"):
                continue
            if not re.fullmatch(r"func\s+Test\w*\s*\(\s*\w+\s+\*testing\.T\s*\)", _text(declaration).split("{", 1)[0].strip()):
                return None
            if name not in via_funcs:
                # It reaches the read, not through the helper's pinned service. Only a test that pins the
                # flag in a store of its own is left to the setter pass; any other is unproven.
                own = [s for s in sites_elsewhere(f) if declaration.start_byte <= s[0] and s[1] <= declaration.end_byte]
                if own:
                    continue
                return None
            if not _writes_only_locals(declaration, f, package_vars):
                return None
            deleted.setdefault(f.path, []).append(name)
            gone_declarations.append((f, declaration))
    if gone_declarations and not _isolated(files, gone_declarations, every, package_named, linked):
        return None
    # (8b) nothing that stays may name a test that goes.
    gone = {n for names in deleted.values() for n in names}
    for f in tests:
        for declaration in f.root.named_children:
            if declaration.type in _FUNCTIONS and _name(declaration) in gone and declaration.type == "function_declaration":
                continue
            if any(n.type in ("identifier", "field_identifier") and _text(n) in gone for n in _walk(declaration)):
                return None
    # (9) no other pin of the removed value outside a test.
    for f in tests:
        for start, end, value in sites_elsewhere(f):
            if f.path == here.path and (start, end) == (statement.start_byte, statement.end_byte):
                continue
            if value != removed:
                continue
            owner = None
            for d in f.root.named_children:
                if d.type in _FUNCTIONS and d.start_byte <= start and end <= d.end_byte:
                    owner = d
            if owner is None:
                return None
            if not (owner.type == "function_declaration" and _name(owner).startswith("Test")):
                return None
    if not deleted:
        return None
    return Plan((here.path, statement.start_byte, statement.end_byte), {p: tuple(v) for p, v in deleted.items()})


# --- the pass -------------------------------------------------------------------------

from flag_cleanup import go_module, go_package_state, go_scope, go_setters, key_const, mock_stubs, source_bytes, source_index, unused  # noqa: E402


@dataclass
class Prepass(mock_stubs.Prepass):
    """Deletes a shared helper's pin of the removed value with the tests that can reach the read."""

    def _spellings(self, path: str, root: Node) -> frozenset[str]:
        data = source_bytes.of(root)
        consts = [k.name for k in key_const.key_consts(root, data, "go", self.flag_key)]
        return frozenset(
            {f'"{self.flag_key}"', f"`{self.flag_key}`", *("".join(c.split()) for c in consts),
             *("".join(t.split()) for t in self.key_texts.get(path, frozenset()))}
        )

    def apply(self, paths: list[str]) -> None:
        if self.repo_dir is None or not go_setters.declared():
            return
        stop = Path(source_index.checkout_root(self.repo_dir)).resolve()
        packages = go_scope.Packages(stop)
        done: set[str] = set()
        for path in sorted(paths):
            if not path.endswith("_test.go") or os.path.abspath(path) in done:
                continue
            try:
                source = mock_stubs._read_exact(path)
            except (OSError, UnicodeDecodeError):
                continue
            root = _parse(source, "go")
            if root.has_error:
                continue
            spellings = self._spellings(path, root)
            found = go_setters.sites(path, root, spellings, self.repo_dir, go_setters.declared())
            here = packages.file(Path(path).resolve())
            for site in found:
                if site.value == (not self.treatment) and _enclosing_function(site.statement) is not None \
                        and not _name(_enclosing_function(site.statement)).startswith("Test") and here is not None:
                    plan = self._prove(path, site.statement, packages, here)
                    if plan is not None:
                        self._apply_plan(plan)
                        done.add(os.path.abspath(path))
                        break

    def _prove(self, path: str, statement: Node, packages: go_scope.Packages, here: go_scope.File) -> Plan | None:
        def package_of(callee: Node, _root: Node) -> list[_File] | None:
            operand = callee.child_by_field_name("operand")
            imported = packages.imported(here, _text(operand)) if operand is not None else None
            if imported is None:
                return None
            return [
                _File(str(f.path), f.source, f.root, f.clause or "")
                for f in packages.package(imported.directory, imported.clause)
            ]

        def sites_elsewhere(file: _File) -> list[tuple[int, int, bool]]:
            spellings = self._spellings(file.path, file.root)
            return [
                (s.statement.start_byte, s.statement.end_byte, s.value)
                for s in go_setters.sites(file.path, file.root, spellings, self.repo_dir or "", go_setters.declared())
            ]

        def package_named(file: _File, name: str) -> list[_File] | None:
            scoped = packages.file(Path(file.path).resolve())
            imported = packages.imported(scoped, name) if scoped is not None else None
            if imported is None:
                return None
            return [
                _File(str(f.path), f.source, f.root, f.clause or "")
                for f in packages.package(imported.directory, imported.clause)
            ]

        def linked(file: _File) -> tuple[list[list[_File]], set[str]] | None:
            """Every package of the checkout some build may read for an import of ``file``, blank
            and dot imports included, every clause of its directory parsed; ``None`` when one cannot
            be known or read (an unresolvable module file, a file that does not parse)."""
            scoped = packages.file(Path(file.path).resolve())
            if scoped is None:
                return None
            found: list[list[_File]] = []
            outside: set[str] = set()
            for spec in go_scope.import_specs(scoped.root):
                path_node = spec.child_by_field_name("path")
                if path_node is None:
                    return None
                import_path = _text(path_node).strip('"`')
                if import_path == "C":
                    continue  # cgo: no Go package
                if scoped.module is None:
                    if "." in import_path.split("/", 1)[0]:
                        return None  # no module file to say where it comes from
                    continue
                directories = go_module.may_read(import_path, scoped.module, packages.stop)
                if directories is None:
                    return None
                if not directories:
                    name = spec.child_by_field_name("name")
                    outside.add(_text(name) if name is not None else import_path.rsplit("/", 1)[-1])
                for directory in sorted(directories):
                    # Every clause of the directory, as one package: a generator's ``package main``
                    # beside the library must not stand in for it.
                    members: dict[str, _File] = {}
                    for source in sorted(directory.glob("*.go")) if directory.is_dir() else ():
                        if str(source) in members:
                            continue
                        clause = package_files(str(source))
                        if clause is None:
                            return None
                        members.update((m.path, m) for m in clause)
                    if members:
                        found.append(sorted(members.values(), key=lambda m: m.path))
            return found, outside

        return prove(path, statement, go_setters.store_methods(), not self.treatment, package_of, sites_elsewhere,
                     package_named=package_named, linked=linked)

    def _apply_plan(self, plan: Plan) -> None:
        by_file: dict[str, list[tuple[str, str | None]]] = {}
        by_file.setdefault(plan.stub[0], []).append((STUB_KEY, None))
        for file_path, names in plan.tests.items():
            by_file.setdefault(file_path, []).extend((n, n) for n in names)
        for file_path, items in by_file.items():
            key = os.path.abspath(file_path)
            text = mock_stubs._read_exact(file_path)
            root = _parse(text, "go")
            data = text.encode("utf-8")
            spans: list[tuple[int, int, mock_stubs.Removal]] = []
            for item, name in items:
                if item == STUB_KEY:
                    node = next(
                        (n for n in _walk(root) if n.type == "expression_statement"
                         and (n.start_byte, n.end_byte) == (plan.stub[1], plan.stub[2])), None
                    )
                    if node is None:
                        return
                    spans.append((node.start_byte, node.end_byte, mock_stubs.Removal(mock_stubs.STUB, " ".join(_text(node).split()))))
                else:
                    found = [
                        d for d in root.named_children if d.type == "function_declaration" and _name(d) == name
                    ]
                    if len(found) != 1:
                        return
                    start = mock_stubs._with_leading_comments(found[0], data)
                    spans.append((start, found[0].end_byte, mock_stubs.Removal(mock_stubs.REACHED_TEST, name or "")))
            result = text
            for start, end, removal in sorted(spans, key=lambda s: -s[0]):
                result = unused._delete_method(result, unused.Candidate(removal.text, start, end, removal.kind, removal.text))
            self.originals.setdefault(key, text)
            self.removals.setdefault(key, []).extend(r for _, _, r in sorted(spans, key=lambda s: s[0]))
            self.edited[key] = result
            self.spelled[key] = file_path
            mock_stubs._write_exact(file_path, result)


STUB_KEY = "\0stub"
