"""Package-level state a Go test that is deleted could change and a kept test could read.

A deleted test and every function it reaches may touch shared state in two ways: it may
*write* something that outlives it, or it may hand a package variable to code that does.
Rather than chase each way a write can hide (a getter, a pointer method, ``errors.As``, a
``String`` method run by ``fmt``), this module accepts only a closed set of shapes and
refuses everything else:

* **Package variables** the reached code mentions may only be *read*, in one of: a
  comparison or boolean operand, ``len``/``cap``, an argument of a call in
  :data:`_READ_ONLY_CALLS` (which cannot run user code or write through an argument), a
  ``range`` expression whose iteration variables are themselves only read. Passing one to
  any other call, binding it, returning it, putting it in a literal, calling a method on it
  or taking its address refuses.
* **Functions and methods** reached must write only to locals they allocated themselves
  (``x := T{}``, ``make``, ``new``, a literal, ``var x T``); a write through a parameter,
  the receiver, a captured or package variable refuses, and so does ``delete``, ``clear``,
  ``copy`` or ``append`` on one. ``init`` and ``TestMain`` (functions, not methods) are
  start-up, which runs before any test, and are exempt.

Initializers of package variables are unconstrained: they run once, before any test.
"""

from __future__ import annotations

from collections.abc import Iterable

from tree_sitter import Node

from flag_cleanup.syntax import _walk

_STARTUP = frozenset({"TestMain", "init"})

#: Calls that cannot run user code or write through an argument, by ``package.Name``.
_READ_ONLY_CALLS = frozenset(
    {
        "strings.Join",
        "slices.Contains", "slices.Index", "slices.Equal", "slices.Compare", "slices.BinarySearch",
        "slices.Max", "slices.Min", "slices.IsSorted", "slices.Clone",
        "maps.Keys", "maps.Values", "maps.All", "maps.Equal", "maps.Clone",
    }
)
#: Of those, the ones whose result shares elements with the argument: the call must itself
#: only be compared or measured.
_ALIASING_CALLS = frozenset({"slices.Clone", "maps.Keys", "maps.Values", "maps.All", "maps.Clone"})
_COMPARISONS = frozenset({"==", "!=", "<", "<=", ">", ">="})
_SCOPES = frozenset(
    {
        "block", "if_statement", "for_statement", "expression_switch_statement", "type_switch_statement",
        "select_statement", "expression_case", "default_case", "type_case", "communication_case",
        "func_literal", "function_declaration", "method_declaration",
    }
)
_FUNCTION_LIKE = ("function_declaration", "method_declaration", "func_literal")
_FRESH_CALLS = frozenset({"make", "new"})
_FRESH_LITERALS = frozenset(
    {
        "int_literal", "float_literal", "interpreted_string_literal", "raw_string_literal", "true", "false",
        "rune_literal", "nil", "imaginary_literal",
    }
)


def _text(node: Node | None) -> str:
    return "" if node is None or node.text is None else node.text.decode("utf-8")


def variables(files: Iterable) -> set[str]:
    """The names of the package-level variables of ``files``, but ``_``."""
    found: set[str] = set()
    for f in files:
        for d in f.root.named_children:
            if d.type != "var_declaration":
                continue
            for spec in _walk(d):
                if spec.type == "var_spec":
                    found.update(_text(n) for n in spec.children_by_field_name("name") if _text(n) != "_")
    return found


def is_startup(declaration: Node) -> bool:
    """``init`` and ``TestMain`` as functions: they run before any test."""
    name = declaration.child_by_field_name("name")
    return declaration.type == "function_declaration" and _text(name) in _STARTUP


def is_struct_field_key(node: Node) -> bool:
    """Whether ``node`` is the field name of ``T{name: ...}``, where ``T`` is a struct declared in
    the same file: a name, not a use of a variable that happens to be spelled alike."""
    element = node.parent
    if element is None or element.type != "literal_element" or element.parent is None:
        return False
    keyed = element.parent
    if keyed.type != "keyed_element" or keyed.named_children[0].id != element.id:
        return False
    literal = keyed.parent.parent if keyed.parent is not None else None
    kind = literal.child_by_field_name("type") if literal is not None else None
    if literal is None or literal.type != "composite_literal" or kind is None or kind.type != "type_identifier":
        return False
    root = literal
    while root.parent is not None:
        root = root.parent
    return any(
        spec.type == "type_spec" and _text(spec.child_by_field_name("name")) == _text(kind)
        and spec.child_by_field_name("type") is not None and spec.child_by_field_name("type").type == "struct_type"
        for spec in _walk(root)
    )


def _scope_of(node: Node) -> Node | None:
    current = node.parent
    while current is not None and current.type not in _SCOPES:
        current = current.parent
    return current


class _Locals:
    """The names a function declares itself, with the span each one shadows."""

    def __init__(self, declaration: Node) -> None:
        self.spans: list[tuple[str, int, int, int]] = []  # name, scope start, scope end, visible from
        self.declared: set[int] = set()  # node ids of the declaring identifiers
        self.count: dict[str, int] = {}
        self.fresh: dict[str, bool] = {}
        self.params: dict[str, Node | None] = {}   # parameter and receiver names -> declared type
        self.types: dict[str, Node | None] = {}    # local names -> the type they were declared or built with
        for node in _walk(declaration):
            if node.type in ("parameter_declaration", "variadic_parameter_declaration"):
                holder = node.parent.parent if node.parent is not None else None
                if holder is not None and holder.type in _FUNCTION_LIKE:
                    for n in node.children_by_field_name("name"):
                        self._add(n, holder, holder.start_byte, False)
                        self.params[_text(n)] = node.child_by_field_name("type")
                        self.types[_text(n)] = node.child_by_field_name("type")
            elif node.type == "short_var_declaration":
                left, right = node.child_by_field_name("left"), node.child_by_field_name("right")
                scope = _scope_of(node)
                names = [n for n in (left.named_children if left is not None else []) if n.type == "identifier"]
                values = right.named_children if right is not None else []
                for i, n in enumerate(names):
                    self._add(n, scope, node.end_byte, len(values) == len(names) and _is_fresh(values[i]))
                    self.types[_text(n)] = value_type(values[i]) if len(values) == len(names) else None
            elif node.type == "var_spec" and node.parent is not None and node.parent.parent is not None \
                    and node.parent.parent.type != "source_file":
                value = node.child_by_field_name("value")
                values = value.named_children if value is not None else []
                names = node.children_by_field_name("name")
                scope = _scope_of(node)
                for i, n in enumerate(names):
                    self._add(n, scope, node.end_byte, not values or (len(values) == len(names) and _is_fresh(values[i])))
                    declared = node.child_by_field_name("type")
                    self.types[_text(n)] = declared if declared is not None else (
                        value_type(values[i]) if len(values) == len(names) else None
                    )
            elif node.type == "const_spec":
                scope = _scope_of(node)
                for n in node.children_by_field_name("name"):
                    self._add(n, scope, node.end_byte, False)
            elif node.type == "range_clause":
                left = node.child_by_field_name("left")
                if left is not None and any(_text(c) == ":=" for c in node.children if not c.is_named):
                    for n in left.named_children:
                        if n.type == "identifier":
                            self._add(n, _scope_of(node), node.end_byte, False)
            elif node.type == "type_switch_statement":
                alias = node.child_by_field_name("alias")
                if alias is not None:
                    for n in alias.named_children:
                        if n.type == "identifier":
                            self._add(n, node, n.end_byte, False)
        self.bare_assigned: set[str] = set()
        for node in _walk(declaration):
            if node.type == "assignment_statement":
                left = node.child_by_field_name("left")
                for n in left.named_children if left is not None else []:
                    if n.type == "identifier":
                        self.bare_assigned.add(_text(n))
            elif node.type in ("inc_statement", "dec_statement"):
                for n in node.named_children:
                    if n.type == "identifier":
                        self.bare_assigned.add(_text(n))

    def _add(self, name_node: Node, scope: Node | None, visible_from: int, fresh: bool) -> None:
        if scope is None:
            return
        name = _text(name_node)
        self.spans.append((name, scope.start_byte, scope.end_byte, visible_from))
        self.declared.add(name_node.id)
        self.count[name] = self.count.get(name, 0) + 1
        self.fresh[name] = fresh

    def shadows(self, name: str, node: Node) -> bool:
        """Whether the identifier ``node`` spelling ``name`` is a local declared by this function."""
        return any(
            n == name and start <= node.start_byte < end and node.start_byte >= visible
            for n, start, end, visible in self.spans
        )

    def has(self, name: str) -> bool:
        return name in self.count

    def owned(self, name: str) -> bool:
        """A local declared once, allocated fresh, and never assigned to as a whole afterwards."""
        return self.count.get(name) == 1 and self.fresh.get(name, False) and name not in self.bare_assigned


def value_type(value: Node) -> Node | None:
    """The type node of ``T{...}``, ``&T{...}`` and ``new(T)``, else ``None``."""
    core = value
    while core.type == "parenthesized_expression" and core.named_children:
        core = core.named_children[0]
    if core.type == "unary_expression" and _text(core).startswith("&") and core.named_children:
        core = core.named_children[-1]
    if core.type == "composite_literal":
        return core.child_by_field_name("type")
    if core.type == "call_expression":
        function = core.child_by_field_name("function")
        arguments = core.child_by_field_name("arguments")
        if function is not None and function.type == "identifier" and _text(function) == "new" \
                and arguments is not None and len(arguments.named_children) == 1:
            return arguments.named_children[0]
    return None


def safe_structs(files: Iterable) -> set[str]:
    """The struct types of ``files`` a parameter's type name can be trusted to mean: declared once
    in the whole directory, at any scope and as a type or an alias, and that one declaration a
    top-level struct with no type parameters that embeds nothing, so a value of one is a plain set
    of fields. A directory can hold two packages (``p`` and ``p_test``) and a function can declare
    a type, so a name declared twice may mean either, and is not trusted."""
    declared: dict[str, int] = {}
    candidates: set[str] = set()
    for f in files:
        for node in _walk(f.root):
            if node.type not in ("type_spec", "type_alias"):
                continue
            name = node.child_by_field_name("name")
            if name is None:
                continue
            declared[_text(name)] = declared.get(_text(name), 0) + 1
            kind = node.child_by_field_name("type")
            top = node.parent is not None and node.parent.parent is not None \
                and node.parent.parent.type == "source_file"
            if node.type != "type_spec" or not top or kind is None or kind.type != "struct_type":
                continue
            if node.child_by_field_name("type_parameters") is not None:
                continue
            fields = [n for n in _walk(kind) if n.type == "field_declaration"]
            if all(n.child_by_field_name("name") is not None for n in fields):
                candidates.add(_text(name))
    return {n for n in candidates if declared.get(n) == 1}


def _is_fresh(value: Node) -> bool:
    core = value
    while core.type in ("parenthesized_expression",):
        core = core.named_children[0]
    if core.type == "unary_expression" and _text(core).startswith("&"):
        core = core.named_children[-1]
    if core.type in ("composite_literal", "func_literal") or core.type in _FRESH_LITERALS:
        return True
    if core.type == "call_expression":
        function = core.child_by_field_name("function")
        return function is not None and function.type == "identifier" and _text(function) in _FRESH_CALLS
    return False


def _root(node: Node) -> Node | None:
    """The identifier at the foot of ``a.b[c].d``, ``*a`` or ``(a)[1:]``, or ``None``."""
    current = node
    while True:
        if current.type == "identifier":
            return current
        if current.type in ("selector_expression", "index_expression", "slice_expression"):
            current = current.child_by_field_name("operand")
        elif current.type in ("parenthesized_expression",) or (
            current.type == "unary_expression" and _text(current).startswith("*")
        ):
            current = current.named_children[-1]
        else:
            return None
        if current is None:
            return None


def writes_only_owned(declaration: Node, structs: frozenset[str] | set[str] = frozenset()) -> bool:
    """Whether every write in the function targets a local it allocated itself.

    ``structs`` names the embed-free struct types of the package: ``p.f = x`` (also ``p.f++``,
    ``p.f op= x``) on a parameter or receiver of one of them, declared as a plain value, writes
    only the callee's copy and is allowed. Anything deeper (``p.f.g``, ``p.f[i]``, ``&p.f``,
    ``append(p.f, ...)``) may reach what the caller shares, and is not."""
    info = _Locals(declaration)

    def local(target: Node) -> bool:
        return info.has(_text(target)) and info.shadows(_text(target), target) or target.id in info.declared

    def owned_root(target: Node) -> bool:
        if target.type == "identifier":
            return _text(target) == "_" or local(target)
        root = _root(target)
        return root is not None and info.owned(_text(root)) and info.shadows(_text(root), root)

    def copy_field(target: Node) -> bool:
        if target.type != "selector_expression":
            return False
        operand = target.child_by_field_name("operand")
        if operand is None or operand.type != "identifier":
            return False
        name = _text(operand)
        kind = info.params.get(name)
        return (
            kind is not None and kind.type == "type_identifier" and _text(kind) in structs
            and info.count.get(name) == 1 and info.shadows(name, operand)
        )

    def assigned_ok(target: Node) -> bool:
        return owned_root(target) or copy_field(target)

    for node in _walk(declaration):
        if node.type == "assignment_statement":
            left = node.child_by_field_name("left")
            if left is not None and not all(assigned_ok(t) for t in left.named_children):
                return False
        elif node.type in ("inc_statement", "dec_statement"):
            if not all(assigned_ok(n) for n in node.named_children):
                return False
        elif node.type == "range_clause":
            left = node.child_by_field_name("left")
            if left is not None and not any(_text(c) == ":=" for c in node.children if not c.is_named):
                if not all(assigned_ok(t) for t in left.named_children):
                    return False
        elif node.type == "send_statement":
            channel = node.child_by_field_name("channel")
            if channel is None or not owned_root(channel):
                return False
        elif node.type == "unary_expression" and _text(node).startswith("&"):
            operand = node.named_children[-1] if node.named_children else None
            if operand is not None and operand.type not in ("composite_literal",) and not owned_root(operand):
                return False
        elif node.type == "call_expression":
            function = node.child_by_field_name("function")
            if function is not None and function.type == "identifier" and _text(function) in (
                "delete", "clear", "copy", "append"
            ):
                arguments = node.child_by_field_name("arguments")
                first = arguments.named_children[0] if arguments is not None and arguments.named_children else None
                if first is not None and _root(first) is not None and not owned_root(first):
                    return False
                if first is not None and _root(first) is None and first.type not in (
                    "composite_literal", "nil", "call_expression", "slice_expression"
                ):
                    return False
    return True


def immutable_errors(files: Iterable) -> set[str]:
    """The package variables that hold ``errors.New("...")`` or a verb-free ``fmt.Errorf("...")``
    and that nothing assigns, takes the address of or writes through outside ``init``/``TestMain``.

    A directory can hold two packages (``p`` and ``p_test``), so a name declared at package level
    more than once in it may mean either, and is not trusted."""
    files = list(files)
    candidates: set[str] = set()
    declared: dict[str, int] = {}
    for f in files:
        for d in f.root.named_children:
            if d.type == "function_declaration":
                specs = [d]
            elif d.type in ("var_declaration", "const_declaration", "type_declaration"):
                specs = [n for n in _walk(d) if n.type in ("var_spec", "const_spec", "type_spec", "type_alias")]
            else:
                continue
            for spec in specs:
                for name in spec.children_by_field_name("name"):
                    declared[_text(name)] = declared.get(_text(name), 0) + 1
    for f in files:
        for d in f.root.named_children:
            if d.type != "var_declaration":
                continue
            for spec in _walk(d):
                if spec.type != "var_spec":
                    continue
                names = spec.children_by_field_name("name")
                value = spec.child_by_field_name("value")
                values = value.named_children if value is not None else []
                if len(values) != len(names):
                    continue
                for n, v in zip(names, values):
                    if _is_constant_error(v, _import_paths(f.root)):
                        candidates.add(_text(n))
    candidates = {n for n in candidates if declared.get(n) == 1}
    if not candidates:
        return candidates
    for f in files:
        for d in f.root.named_children:
            if d.type not in ("function_declaration", "method_declaration") or is_startup(d):
                continue
            for node in _walk(d):
                targets: list[Node] = []
                if node.type == "assignment_statement":
                    left = node.child_by_field_name("left")
                    targets = list(left.named_children) if left is not None else []
                elif node.type in ("inc_statement", "dec_statement"):
                    targets = list(node.named_children)
                elif node.type == "unary_expression" and _text(node).startswith("&") and node.named_children:
                    targets = [node.named_children[-1]]
                for t in targets:
                    root = _root(t)
                    if root is not None:
                        candidates.discard(_text(root))
    return candidates


def _import_paths(root: Node) -> dict[str, str]:
    """``spelled name -> full import path`` for each import of a file."""
    found: dict[str, str] = {}
    for node in _walk(root):
        if node.type != "import_spec":
            continue
        path = node.child_by_field_name("path")
        if path is None:
            continue
        full = _text(path).strip('"`')
        alias = node.child_by_field_name("name")
        found[_text(alias) if alias is not None else full.rsplit("/", 1)[-1]] = full
    return found


def _is_constant_error(value: Node, paths: dict[str, str]) -> bool:
    """``errors.New("...")`` or a verb-free ``fmt.Errorf("...")``, where ``errors`` and ``fmt``
    are the standard library's (an ``errors`` imported from elsewhere may build anything)."""
    if value.type != "call_expression":
        return False
    function = value.child_by_field_name("function")
    arguments = value.child_by_field_name("arguments")
    if function is None or function.type != "selector_expression" or arguments is None:
        return False
    operand, field = function.child_by_field_name("operand"), function.child_by_field_name("field")
    if operand is None or field is None:
        return False
    wanted = {"New": "errors", "Errorf": "fmt"}.get(_text(field))
    if wanted is None or paths.get(_text(operand)) != wanted:
        return False
    args = arguments.named_children
    if len(args) != 1 or args[0].type not in ("interpreted_string_literal", "raw_string_literal"):
        return False
    return _text(field) == "New" or "%" not in _text(args[0])




def _read_call(call: Node, info: _Locals, imports: dict[str, str]) -> str | None:
    """``len``/``cap`` or the ``package.Name`` of a :data:`_READ_ONLY_CALLS` call, else ``None``."""
    function = call.child_by_field_name("function")
    if function is None:
        return None
    if function.type == "identifier" and _text(function) in ("len", "cap") and not info.has(_text(function)):
        return _text(function)
    if function.type == "selector_expression":
        operand, field = function.child_by_field_name("operand"), function.child_by_field_name("field")
        if operand is not None and operand.type == "identifier" and field is not None:
            package = imports.get(_text(operand))
            if package is not None and not info.shadows(_text(operand), operand):
                name = f"{package}.{_text(field)}"
                return name if name in _READ_ONLY_CALLS else None
    return None


def _is_read(top: Node, info: _Locals, imports: dict[str, str], tracked: bool = False) -> bool:
    """Whether the expression ``top`` (a variable and its field, element and ``*`` chain) is in a
    context that only reads it."""
    parent = top.parent
    if parent is None:
        return False
    if parent.type == "binary_expression":
        operator = next((_text(c) for c in parent.children if not c.is_named), "")
        return operator in _COMPARISONS or operator in ("&&", "||")
    if parent.type == "unary_expression":
        return _text(parent).startswith("!")
    if parent.type == "if_statement":
        condition = parent.child_by_field_name("condition")
        return condition is not None and condition.id == top.id
    if tracked and parent.type == "index_expression":
        index = parent.child_by_field_name("index")
        return index is not None and index.id == top.id
    if parent.type == "argument_list" and parent.parent is not None and parent.parent.type == "call_expression":
        call = parent.parent
        name = _read_call(call, info, imports)
        if name is None:
            return False
        if name in _ALIASING_CALLS:
            outer = call.parent
            return outer is not None and (
                (outer.type == "binary_expression" and _is_read(call, info, imports))
                or (outer.type == "argument_list" and _read_call(outer.parent, info, imports) in ("len", "cap"))
            )
        return True
    if parent.type == "range_clause":
        right = parent.child_by_field_name("right")
        left = parent.child_by_field_name("left")
        if right is None or right.id != top.id:
            return False
        if left is None:
            return True
        if not any(_text(c) == ":=" for c in parent.children if not c.is_named):
            return False
        loop = parent.parent
        for n in left.named_children:
            if n.type != "identifier" or _text(n) == "_":
                continue
            for use in _walk(loop):
                if use.type == "identifier" and _text(use) == _text(n) and use.id != n.id:
                    if not _is_read(_chain_top(use) or use, info, imports, True):
                        return False
        return True
    return False


def _chain_top(node: Node) -> Node | None:
    """The outermost field, element or ``*`` expression ``node`` is the foot of, or ``None`` when
    that chain ends in a method call."""
    current = node
    while current.parent is not None:
        parent = current.parent
        if parent.type == "selector_expression":
            operand = parent.child_by_field_name("operand")
            if operand is None or operand.id != current.id:
                return current
            call = parent.parent
            if call is not None and call.type == "call_expression" and call.child_by_field_name("function") is not None \
                    and call.child_by_field_name("function").id == parent.id:
                return None
            current = parent
        elif parent.type == "index_expression":
            operand = parent.child_by_field_name("operand")
            if operand is None or operand.id != current.id:
                return current
            current = parent
        elif parent.type == "parenthesized_expression" or (
            parent.type == "unary_expression" and _text(parent).startswith("*")
        ):
            current = parent
        else:
            break
    return current


def _returned(node: Node) -> bool:
    parent = node.parent
    if parent is not None and parent.type == "expression_list":
        parent = parent.parent
    return parent is not None and parent.type == "return_statement"


def reads_only(
    file_root: Node, declaration: Node, own: set[str], qualified: dict[str, set[str]],
    aliases: dict[str, str], imports: dict[str, str],
    own_errors: set[str] = frozenset(), qualified_errors: dict[str, set[str]] | None = None,
) -> bool:
    """Whether every mention in ``declaration`` of a package variable (``own``: this package's,
    ``qualified``: spelled ``alias.Name``, alias to its variable names) is a read.

    ``aliases`` maps each alias of a checkout package to itself (so a shadowing local is found),
    ``imports`` maps each import's spelled name to its last path element."""
    info = _Locals(declaration)
    for node in _walk(declaration):
        mention: Node | None = None
        constant_error = False
        if node.type == "identifier":
            name = _text(node)
            if name in own and node.id not in info.declared and not info.shadows(name, node) \
                    and not is_struct_field_key(node) and not _is_declaration_name(node):
                mention = node
                constant_error = name in own_errors
        elif node.type == "selector_expression":
            operand, field = node.child_by_field_name("operand"), node.child_by_field_name("field")
            if operand is not None and field is not None and operand.type == "identifier":
                alias = _text(operand)
                if alias in qualified and _text(field) in qualified[alias] and not info.shadows(alias, operand):
                    mention = node
                    constant_error = _text(field) in (qualified_errors or {}).get(alias, ())
        if mention is None:
            continue
        if constant_error and _returned(mention):
            continue
        top = _chain_top(mention)
        if top is None or not _is_read(top, info, imports):
            return False
    return True


def _is_declaration_name(node: Node) -> bool:
    """A package-level declaration's own name, or a struct or interface member name."""
    parent = node.parent
    if parent is None:
        return False
    if parent.type in ("var_spec", "const_spec", "function_declaration", "method_declaration", "type_spec",
                       "field_declaration", "parameter_declaration", "variadic_parameter_declaration"):
        return any(c.id == node.id for c in parent.children_by_field_name("name"))
    return parent.type in ("labeled_statement", "label_name")
