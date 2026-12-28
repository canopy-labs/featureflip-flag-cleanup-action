"""A TS/JS accessor that returns an OBJECT is not a boolean read, wherever it is read.

The structural check in :mod:`flag_cleanup.syntax` sees a folded literal only
where it is consumed in the same expression (``const { value } = true``). It
cannot see a read whose member access happens later, as in::

    const { result } = renderHook(() => useBooleanFlag('k'));
    expect(result.current.value).toBe(true);

which folds to ``renderHook(() => false)`` and fails when the test runs. This
module decides the question from the other end, BEFORE the engine runs:

* an accessor whose in-repo declaration PROVABLY returns a non-boolean (an
  explicit object, array or tuple return type, or a body that returns only
  object/array literals or a call of such a hook) is refused at every read of
  the flag's key. Nothing is guessed: no declaration found (a package), a
  type alias, an ``async`` function, or declarations that disagree all mean
  "unknown", which keeps today's behaviour and relies on the structural check;
* a read returned from a ``renderHook`` callback is refused whenever the same
  file reads a member of ``.current``, whatever the declaration says.
"""

from __future__ import annotations

from pathlib import Path

from tree_sitter import Node

from flag_cleanup import source_index, ts_expectations, ts_new, ts_syntax

_SUFFIXES = (".ts", ".mts", ".cts", ".tsx", ".js", ".jsx", ".mjs", ".cjs")
_WRAPPERS = frozenset(
    {"parenthesized_expression", "as_expression", "non_null_expression", "satisfies_expression", "type_assertion"}
)
_FUNCTIONS = frozenset(
    {"function_declaration", "function_expression", "arrow_function", "function_signature", "method_definition", "generator_function_declaration"}
)
_OBJECT_TYPES = frozenset({"object_type", "array_type", "tuple_type"})
_NOTHING_TYPES = frozenset({"undefined", "null"})
#: Comparisons that, against a boolean literal, give a boolean.
_EQUALITY = frozenset({"===", "!==", "==", "!="})
_MAX_DEPTH = 3


def language_of(path: str) -> str:
    suffix = Path(path).suffix
    return "tsx" if suffix == ".tsx" else "ts" if suffix in (".ts", ".mts", ".cts") else "js"


def _text(node: Node) -> str:
    return node.text.decode("utf-8", "replace")


def _unwrap(node: Node) -> Node:
    while node.type in _WRAPPERS and node.named_children:
        node = node.named_children[0]
    return node


def _callee_name(call: Node) -> str | None:
    function = call.child_by_field_name("function")
    if function is None:
        return None
    function = _unwrap(function)
    if function.type == "identifier":
        return _text(function)
    if function.type == "member_expression":
        prop = function.child_by_field_name("property")
        return _text(prop) if prop is not None else None
    return None


def _reads_key(call: Node, flag_key: str) -> bool:
    arguments = call.child_by_field_name("arguments")
    if arguments is None:
        return False
    for argument in arguments.named_children:
        argument = _unwrap(argument)
        if argument.type == "string" and _text(argument)[1:-1] == flag_key:
            return True
        if argument.type == "template_string" and _text(argument)[1:-1] == flag_key:
            return True
    return False


def _could_name_key(call: Node) -> bool:
    """Whether a read with no literal of the key could still read it: its
    first argument is a name, a member or index read, or a template with
    substitutions (a key constant, or a value built from one)."""
    arguments = call.child_by_field_name("arguments")
    first = next((a for a in (arguments.named_children if arguments is not None else []) if a.type != "comment"), None)
    if first is None:
        return False
    first = _unwrap(first)
    if first.type == "template_string":
        return any(c.type == "template_substitution" for c in first.named_children)
    return first.type in ("identifier", "member_expression", "subscript_expression")


def _returned(function: Node) -> list[Node] | None:
    """The expressions ``function`` returns; ``None`` when it cannot be said."""
    body = function.child_by_field_name("body")
    if body is None:
        return None
    if body.type != "statement_block":
        return [body]
    found: list[Node] = []
    stack = list(body.children)
    while stack:
        node = stack.pop()
        if node.type in _FUNCTIONS or node.type in ("class_declaration", "class"):
            continue
        if node.type == "return_statement":
            if not node.named_children:
                return None
            found.append(node.named_children[0])
            continue
        stack.extend(node.children)
    return found or None


def _type_verdict(annotation: Node) -> bool | None:
    """``True`` object-like, ``False`` known otherwise, ``None`` unknown."""
    inner = [c for c in annotation.named_children]
    if len(inner) != 1:
        return None
    node = inner[0]
    if node.type == "union_type":
        members = []
        stack = [node]
        while stack:
            current = stack.pop()
            if current.type == "union_type":
                stack.extend(current.named_children)
            else:
                members.append(current)
        kinds = [m for m in members if _text(m) not in _NOTHING_TYPES]
        return True if kinds and all(m.type in _OBJECT_TYPES for m in kinds) else None
    if node.type in _OBJECT_TYPES:
        return True
    if node.type == "generic_type":
        name = node.child_by_field_name("name")
        if name is not None and _text(name) in ("Array", "ReadonlyArray"):
            return True
    return None


class _Index:
    """The in-repo declarations of accessor names, scanned once per name."""

    def __init__(self, repo_dir: str) -> None:
        self.repo_dir = repo_dir
        self._found: dict[str, list[tuple[str, Node]]] = {}
        self._trees: list[Node] = []  # keeps the parsed trees alive for the nodes held

        self._returns: dict[str, list[Node]] = {}

    def declarations(self, name: str) -> list[tuple[str, Node]]:
        if name in self._found:
            return self._found[name]
        found: list[tuple[str, Node]] = self._found.setdefault(name, [])
        returns: list[Node] = self._returns.setdefault(name, [])
        for listed in source_index.files(self.repo_dir, _SUFFIXES):
            location = listed.path if listed.path.is_absolute() else Path(self.repo_dir) / listed.path
            try:
                source = location.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            if name not in source:
                continue
            root = ts_syntax._parse(source, language_of(str(listed.path)))
            self._trees.append(root)
            for node in ts_syntax._walk(root):
                declared = _declared(node)
                if declared is not None and declared[0] == name:
                    found.append((str(listed.path), declared[1]))
                returns.extend(_declared_returns(node, name))
        return found

    def return_types(self, name: str) -> list[Node]:
        """Every return type an in-repo declaration of ``name`` gives a call
        of it (:func:`_declared_returns`): the declarations the sync proof of
        :mod:`flag_cleanup.ts_async_reads` reads, signatures and annotated
        values included."""
        self.declarations(name)
        return self._returns[name]


def _declared(node: Node) -> tuple[str, Node] | None:
    """``(name, function node)`` when ``node`` declares a named function."""
    if node.type in ("function_declaration", "function_signature", "generator_function_declaration"):
        name = node.child_by_field_name("name")
        return (_text(name), node) if name is not None else None
    if node.type == "method_definition":
        name = node.child_by_field_name("name")
        return (_text(name), node) if name is not None else None
    if node.type == "variable_declarator":
        name, value = node.child_by_field_name("name"), node.child_by_field_name("value")
        if name is not None and value is not None and name.type == "identifier":
            value = _unwrap(value)
            if value.type in ("arrow_function", "function_expression"):
                return _text(name), value
    return None


def _is_async(function: Node) -> bool:
    return any(c.type == "async" for c in function.children)


def _function_is_object(function: Node, index: _Index, depth: int) -> bool:
    if _is_async(function):
        return False
    annotation = function.child_by_field_name("return_type")
    if annotation is not None:
        return _type_verdict(annotation) is True
    returned = _returned(function)
    if not returned:
        return False
    for value in returned:
        value = _unwrap(value)
        if value.type in ("object", "array"):
            continue
        if value.type == "call_expression" and depth < _MAX_DEPTH:
            callee = _callee_name(value)
            if callee is not None and _name_is_object(callee, index, depth + 1):
                continue
        return False
    return True


def _name_is_object(name: str, index: _Index, depth: int = 0) -> bool:
    declarations = index.declarations(name)
    return bool(declarations) and all(
        _function_is_object(function, index, depth) for _, function in declarations
    )


def _current_member_reads(root: Node) -> bool:
    """Whether the file reads a member of, or destructures, ``<x>.current``."""
    for node in ts_syntax._walk(root):
        if node.type != "member_expression":
            continue
        prop = node.child_by_field_name("property")
        if prop is None or _text(prop) != "current":
            continue
        parent = node.parent
        while parent is not None and parent.type in _WRAPPERS:
            node, parent = parent, parent.parent
        if parent is None:
            continue
        if parent.type in ("member_expression", "subscript_expression"):
            held = parent.child_by_field_name("object")
            if held is not None and held.id == node.id:
                return True
        if parent.type == "variable_declarator":
            pattern = parent.child_by_field_name("name")
            if pattern is not None and pattern.type in ("object_pattern", "array_pattern"):
                return True
    return False


def _name_is_nullable(name: str, index: _Index) -> bool:
    """Whether any in-repo declaration of ``name`` returns a type that admits
    ``undefined`` or ``null`` (:func:`_nullable_type`): a hook with no value
    while it loads, whose result a caller may tell from ``false``. A plain
    ``boolean`` is not. Read from every declaration a call of the name can
    be typed by (:func:`_declared_returns`)."""
    return any(_nullable_type(returned) for returned in index.return_types(name))


#: Declarations that give a call of their name a return type on themselves.
_RETURNING = frozenset(
    {"function_declaration", "function_signature", "generator_function_declaration", "method_definition",
     "method_signature", "abstract_method_signature"}
)
#: Declarations whose annotation or value gives a call of their name its type.
_VALUED = frozenset({"variable_declarator", "property_signature", "public_field_definition", "pair"})


def _declared_returns(node: Node, name: str) -> list[Node]:
    """The return types ``node``, a declaration of ``name``, gives a call of
    it: a function's or signature's own; a value's annotation, read through
    the file's own aliases, each function type's return; and an arrow or
    function expression value's own."""
    from flag_cleanup import ts_async_reads

    if node.type in _RETURNING:
        declared = node.child_by_field_name("name")
        returned = node.child_by_field_name("return_type")
        return [returned] if declared is not None and _text(declared).strip("'\"") == name and returned is not None else []
    if node.type not in _VALUED:
        return []
    declared = node.child_by_field_name("key" if node.type == "pair" else "name")
    if declared is None or _text(declared).strip("'\"") != name:
        return []
    found = [
        member.child_by_field_name("return_type")
        for member in ts_async_reads._annotation_members(node.child_by_field_name("type"))
        if member.type == "function_type" and member.child_by_field_name("return_type") is not None
    ]
    value = node.child_by_field_name("value")
    if value is not None:
        value = _unwrap(value)
        if value.type in ("arrow_function", "function_expression", "function") and value.child_by_field_name("return_type") is not None:
            found.append(value.child_by_field_name("return_type"))
    return found


def _nullable_type(type_node: Node | None) -> bool:
    """Whether a declared return type is a boolean that may also be
    ``undefined`` or ``null``: among its leaf types (:func:`_leaf_types`)
    one is ``undefined``, ``null`` or ``void``, and one is ``boolean``,
    ``true``, ``false`` or a type parameter that may be one
    (``T | undefined``). A non-boolean (``"a" | "b" | undefined``) is the
    non-boolean pass's to judge."""
    leaves = _leaf_types(type_node)
    texts = {_text(leaf).strip() for leaf in leaves if leaf.type != "type_parameter"}
    return bool(texts & {"undefined", "null", "void"}) and (
        bool(texts & {"boolean", "true", "false"}) or any(leaf.type == "type_parameter" for leaf in leaves)
    )


def _leaf_types(type_node: Node | None, depth: int = 0) -> list[Node]:
    """The members of a type's union, read through same-file type aliases and
    type parameters' constraints and defaults; an unbounded type parameter is
    its own leaf (its ``type_parameter`` node)."""
    from flag_cleanup import ts_async_reads

    bare = ts_async_reads._bare_type(type_node)
    if bare is None or depth > 4:
        return []
    if bare.type == "union_type":
        return [leaf for member in ts_async_reads._union_members(bare) for leaf in _leaf_types(member, depth + 1)]
    if bare.type != "type_identifier":
        return [bare]
    parameter = ts_async_reads._type_parameter_of(bare)
    if parameter is not None:
        bounds = [b for b in (parameter.child_by_field_name("constraint"), parameter.child_by_field_name("value")) if b is not None]
        if not bounds:
            return [parameter]
        return [leaf for b in bounds for leaf in _leaf_types(ts_async_reads._bare_constraint(b), depth + 1)]
    alias = ts_async_reads._local_alias(bare)
    return _leaf_types(alias.child_by_field_name("value"), depth + 1) if alias is not None else [bare]


def _hook_callback_read(call: Node) -> bool:
    """Whether ``call`` is the value a ``renderHook`` callback returns (judged
    by :func:`_renderhook_refusal`, not as an ordinary use)."""
    node = call
    while node.parent is not None and node.parent.type in _WRAPPERS:
        node = node.parent
    parent = node.parent
    if parent is None:
        return False
    if parent.type == "return_statement":
        parent = parent.parent
        while parent is not None and parent.type != "arrow_function" and parent.type not in ("function_expression", "function_declaration"):
            parent = parent.parent
    if parent is None or parent.type not in ("arrow_function", "function_expression"):
        return False
    outer = parent.parent
    return outer is not None and outer.type == "arguments" and outer.parent is not None and _callee_name(outer.parent) == "renderHook"


_JSX_PARENTS = frozenset({"jsx_element", "jsx_fragment"})


def _truth_only(node: Node) -> bool:
    """Whether the value of ``node`` is used only for its truthiness: a
    condition, ``!``, ``Boolean(x)``, the left operand of ``||`` (whatever its
    result is used for), an operand of ``&&``/``||`` whose result is itself
    used so, or a JSX child. A comparison, ``typeof``, ``??``, a return, an
    argument, an assignment or a property value is not."""
    while True:
        parent = node.parent
        if parent is None:
            return False
        kind = parent.type
        if kind in _WRAPPERS:
            node = parent
        elif kind in ("if_statement", "while_statement", "do_statement"):
            return parent.child_by_field_name("condition") == node
        elif kind == "for_statement":
            return parent.child_by_field_name("condition") == node
        elif kind == "ternary_expression":
            if parent.child_by_field_name("condition") == node:
                return True
            node = parent
        elif kind == "unary_expression":
            op = parent.child_by_field_name("operator")
            return op is not None and _text(op) == "!"
        elif kind == "binary_expression":
            op = parent.child_by_field_name("operator")
            if op is not None and _text(op) in _EQUALITY:
                # `x === true`, `x !== false`, `false == x`: a boolean whatever
                # `x` is, and the same one for the folded value as for the
                # value it stands for. `x === undefined` is not one of these.
                left, right = parent.child_by_field_name("left"), parent.child_by_field_name("right")
                other = right if left == node else left
                return other is not None and _unwrap(other).type in ("true", "false")
            if op is None or _text(op) not in ("&&", "||"):
                return False
            if _text(op) == "||" and parent.child_by_field_name("left") == node:
                # `x || y` is `y` for `undefined` and for `false` alike, and
                # `true` for `true`: the same value for the folded literal as
                # for the value it stands for, wherever the result goes. Not
                # `x && y` (`undefined` or `false`), nor `y || x` (`x` itself).
                return True
            node = parent
        elif kind == "arguments":
            call = parent.parent
            callee = call.child_by_field_name("function") if call is not None else None
            return (
                call is not None and callee is not None and callee.type == "identifier"
                and _text(callee) == "Boolean" and len(parent.named_children) == 1
            )
        elif kind == "jsx_expression":
            return parent.parent is not None and parent.parent.type in _JSX_PARENTS
        else:
            return False


def _is_reference(identifier: Node) -> bool:
    parent = identifier.parent
    if parent is None:
        return False
    if parent.type in ("member_expression",) and parent.child_by_field_name("property") == identifier:
        return False
    if parent.type in ("pair", "property_signature", "public_field_definition") and parent.child_by_field_name("key") == identifier:
        return False
    return True


def _untruthy_use(call: Node, root: Node) -> str | None:
    """A reason when the value of ``call`` (an accessor returning ``boolean |
    undefined``) is used other than for its truthiness, directly or through the
    ``const`` it is bound to, naming the line and the use. Folding it to a
    literal there would make a comparison with the no-value constant.

    Truthiness (:func:`_truth_only`) includes a comparison with ``true`` or
    ``false``, and a mention of the ``const`` as an element of a React hook's
    dependency array (``useMemo(…, [enabled])``), which the fold leaves as a
    literal the dependency pass drops (:mod:`flag_cleanup.ts_hook_deps`)."""
    if _truth_only(call):
        return None
    node = call
    while node.parent is not None and node.parent.type in _WRAPPERS:
        node = node.parent
    parent = node.parent
    if parent is not None and (
        parent.type == "return_statement"
        or (parent.type == "arrow_function" and parent.child_by_field_name("body") == node)
    ):
        # Handed straight to the caller, as a wrapper does: nothing here compares it.
        return None
    declarator = node.parent
    if declarator is None or declarator.type != "variable_declarator" or declarator.child_by_field_name("value") != node:
        return _untruthy_reason(node)
    name = declarator.child_by_field_name("name")
    holder = declarator.parent
    if name is None or name.type != "identifier" or holder is None or holder.type != "lexical_declaration" or _text(holder.children[0]) != "const":
        return _untruthy_reason(holder or node)
    deps: list[Node] | None = None
    for other in ts_syntax._walk(root):
        if other.type in ("identifier", "shorthand_property_identifier") and _text(other) == _text(name) and other != name:
            if other.type == "shorthand_property_identifier":
                return _untruthy_reason(other)
            if not _is_reference(other) or _truth_only(other):
                continue
            if deps is None:
                from flag_cleanup import ts_hook_deps

                deps = [array for _hook, array in ts_hook_deps._dependency_arrays(root)]
            if other.parent is not None and any(other.parent == array for array in deps):
                continue  # `[enabled, items]` of a React hook: the fold's literal is dropped there
            return _untruthy_reason(other)
    return None


def _untruthy_reason(use: Node) -> str:
    line = use.start_point[0] + 1
    top = use
    while top.parent is not None:
        top = top.parent
    lines = _text(top).split("\n")
    shown = ts_new.plain(lines[line - 1].strip() if line <= len(lines) else _text(use))
    if len(shown) > 80:
        shown = shown[:77] + "..."
    return (
        f"the hook is declared `boolean | undefined`, and its value is used other than as a "
        f"condition on line {line} (`{shown}`): a comparison with `undefined` or `null`, `typeof`, "
        "`??` or an argument would be made constant by a folded literal"
    )


def _renderhook_refusal(root: Node, flag_key: str, accessors: frozenset[str], treatment: bool) -> str | None:
    """A reason when a ``renderHook`` callback returns the flag read and the test
    does anything with its result but ``expect(result.current).<matcher>(<literal>)``
    that the folded value satisfies. Whatever else it does (an alias, ``result.all``,
    ``typeof``, a comparison inside ``expect``, a ``waitFor`` callback) the run
    cannot evaluate, and a failing one is about the state being removed."""
    if not _hook_callback_reads(root, flag_key, accessors):
        return None
    why = "the read is the return value of a renderHook callback and "
    if _current_member_reads(root):
        return why + "the test reads a member of `.current`, so the hook returns an object, not a boolean"
    unknown = (
        why + "the test uses its result other than as `expect(result.current).<matcher>(<literal>)` "
        "with a matcher the folded value can be checked against"
    )
    for node in ts_syntax._walk(root):
        if node.type != "call_expression" or _callee_name(node) != "renderHook":
            continue
        callbacks = [
            a for a in (node.child_by_field_name("arguments").named_children if node.child_by_field_name("arguments") else [])
            if _unwrap(a).type in ("arrow_function", "function_expression")
        ]
        if not callbacks:
            continue
        returned = [_unwrap(v) for v in (_returned(_unwrap(callbacks[0])) or [])]
        if not any(v.type == "call_expression" and _callee_name(v) in accessors and _reads_key(v, flag_key) for v in returned):
            continue
        expression = node
        while expression.parent is not None and expression.parent.type in ("await_expression", "parenthesized_expression"):
            expression = expression.parent
        parent = expression.parent
        if parent is not None and parent.type == "expression_statement":
            continue  # the result is dropped
        if parent is None or parent.type != "variable_declarator" or parent.child_by_field_name("value") != expression:
            return unknown
        pattern = parent.child_by_field_name("name")
        names: list[str] = []
        if pattern is not None and pattern.type == "object_pattern":
            for part in pattern.named_children:
                if part.type == "shorthand_property_identifier_pattern":
                    if _text(part) == "result":
                        names.append("result")
                    continue
                if part.type == "pair_pattern":
                    key, value = part.child_by_field_name("key"), part.child_by_field_name("value")
                    if key is not None and _text(key) == "result":
                        if value is None or value.type != "identifier":
                            return unknown
                        names.append(_text(value))
                    continue
                return unknown  # a rest element or a default
        else:
            return unknown
        scope = parent.parent.parent if parent.parent is not None else root
        for binding in names:
            for ref in ts_syntax._walk(scope if scope is not None else root):
                if ref.type != "identifier" or _text(ref) != binding or ref == pattern or not _is_reference(ref):
                    continue
                if ref.parent is not None and ref.parent.type in ("shorthand_property_identifier_pattern", "pair_pattern", "object_pattern"):
                    continue
                if not _evaluates(ref, treatment):
                    return unknown if _evaluates(ref, treatment) is None else (
                        why + "the test asserts something about `.current` that the folded value does not satisfy"
                    )
    return None


def _evaluates(ref: Node, treatment: bool) -> bool | None:
    """True when ``ref`` (a use of the renderHook result) is exactly an
    ``expect(ref.current)[.not].<matcher>(<literal>?)`` statement that holds for
    ``treatment``; False when it parses as one and fails; None for any other use."""
    member = ref.parent
    if member is None or member.type != "member_expression" or member.child_by_field_name("object") != ref:
        return None
    prop = member.child_by_field_name("property")
    if prop is None or _text(prop) != "current":
        return None
    arguments = member.parent
    if arguments is None or arguments.type != "arguments" or len(arguments.named_children) != 1:
        return None
    expect = arguments.parent
    if expect is None or expect.type != "call_expression" or _callee_name(expect) != "expect":
        return None
    return ts_expectations.evaluate_expectation(expect, treatment)


def _hook_callback_reads(root: Node, flag_key: str, accessors: frozenset[str]) -> bool:
    for node in ts_syntax._walk(root):
        if node.type != "call_expression" or _callee_name(node) != "renderHook":
            continue
        arguments = node.child_by_field_name("arguments")
        callbacks = [a for a in (arguments.named_children if arguments else []) if _unwrap(a).type in ("arrow_function", "function_expression")]
        if not callbacks:
            continue
        returned = _returned(_unwrap(callbacks[0])) or []
        for value in returned:
            value = _unwrap(value)
            if value.type == "call_expression" and _callee_name(value) in accessors and _reads_key(value, flag_key):
                return True
    return False


def refusals(
    paths: list[str], flag_key: str, accessors: tuple[str, ...], repo_dir: str, treatment: bool = True
) -> dict[str, str]:
    """``{path: reason}`` for every file holding a read that is an object read."""
    names = frozenset(a.split("[", 1)[0] for a in accessors)
    if not names:
        return {}
    index = _Index(repo_dir)
    verdicts: dict[str, bool] = {}
    nullable: dict[str, bool] = {}
    declared_in: dict[str, str] = {}
    found: dict[str, str] = {}
    for path in paths:
        if not path.endswith(_SUFFIXES):
            continue
        try:
            source = Path(path).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if not any(n in source for n in names):
            continue
        # A candidate that does not spell the key reads it through a key
        # constant (`useFlag(featureX)`): only the nullable-hook guard below
        # looks at such reads, as every read that could name the key.
        spelled = flag_key in source
        root = ts_syntax._parse(source, language_of(path))
        if spelled and _hook_callback_reads(root, flag_key, names) and _current_member_reads(root):
            found[path] = (
                "the read is the return value of a renderHook callback and the test reads a "
                "member of `.current`, so the hook returns an object, not a boolean"
            )
            continue
        hook_why = _renderhook_refusal(root, flag_key, names, treatment) if spelled else None
        if hook_why is not None:
            found[path] = hook_why
            continue
        for node in ts_syntax._walk(root):
            if node.type != "call_expression":
                continue
            name = _callee_name(node)
            if name not in names:
                continue
            if not _reads_key(node, flag_key):
                if _could_name_key(node):
                    if name not in nullable:
                        nullable[name] = _name_is_nullable(name, index)
                    why = _untruthy_use(node, root) if nullable[name] and not _hook_callback_read(node) else None
                    if why is not None:
                        found[path] = why
                        break
                continue
            if name not in verdicts:
                verdicts[name] = _name_is_object(name, index)
                declared_in[name] = ", ".join(sorted({p for p, _ in index.declarations(name)}))
            if name not in nullable:
                nullable[name] = _name_is_nullable(name, index)
            if nullable[name] and not _hook_callback_read(node):
                why = _untruthy_use(node, root)
                if why is not None:
                    found[path] = why
                    break
            if verdicts[name]:
                found[path] = (
                    f"`{name}` is declared in {declared_in[name]} as returning an object or "
                    "array, not a boolean, so its read is not a boolean read"
                )
                break
    return found
