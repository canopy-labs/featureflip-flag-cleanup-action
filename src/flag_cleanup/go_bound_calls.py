"""Go reads made through a function value a helper is handed, and the early default
returns a read's own client allows.

A flag package often funnels every typed read through one generic helper, handing it
the SDK's method as a value::

    func (c *Client) BoolFlag(ctx context.Context, flag BoolFlag) bool {
        return getFlag(ctx, c.ld, c.ld.BoolVariationCtx, flag)
    }

    func getFlag[T any](ctx context.Context, ld *ldclient.LDClient,
        get func(context.Context, string, ldcontext.Context, T) (T, error), flag typedFlag[T]) T {
        if ld == nil {
            return flag.Fallback()
        }
        v, err := get(ctx, flag.Key(), ldcontext.New("anon"), flag.Fallback())
        ...

The key proof (:mod:`flag_cleanup.key_proof`) follows the key into ``getFlag`` through
that one call, so it knows what ``get`` is there: the caller's argument. While the proof
judges a callee reached through a call, :func:`binding` records which argument each of
its parameters was handed, and :func:`bound_call` reads ``get(…)`` as a call of that
argument, resolved in the CALLER's scope (its receiver's type, its package's functions).
The binding holds only for that one path, so it is pushed for the callee's judgement and
popped after it.

Followed only when all of this holds, and refused, named, otherwise:

* the parameter is declared with a function type, and inside the callee it is only ever
  called (never reassigned, handed on, stored, compared, or mentioned in a closure);
* the caller's argument is a method value or a function's name spelled directly
  (``c.ld.BoolVariationCtx``, ``pkg.Read``, ``Read``): a chain of names, never a call, a
  closure, an index or a variable holding a function.

Early default returns (:func:`early_default`): before a typed SDK read the proof accepts
``if ld == nil { return <default> }`` and ``if !ld.Initialized() { return <default> }``
when ``ld`` is the very client the read goes through (the read's receiver, or a
parameter the caller handed the same name chain as the method value's receiver), the
check is one the SDK documents (:attr:`flag_cleanup.sdk_signatures.Read.ready`), and
``<default>`` is spelled exactly as the default the read is handed (at the SDK's
documented default position). Without a client, the read itself answers that default,
so this is the error path's default under another guard. Known logging calls may
precede the return (logging only: a lock there is held to no pair). A client spelled
as a field (``c.ld``) counts only when the field is unexported and nothing in its
package writes a field of that name. Any other early return still refuses.
"""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from contextvars import ContextVar

from tree_sitter import Node

from flag_cleanup import cross_file_keys

#: ``declaration.where -> {parameter: (argument, caller declaration)}`` for the callees
#: being judged on the current path.
_BOUND: ContextVar[dict] = ContextVar("go_bound_calls", default={})

_FUNCTIONS = ("function_declaration", "method_declaration", "func_literal")


def _text(node: Node) -> str:
    return node.text.decode("utf-8", "replace") if node.text is not None else ""


def _spelled(node: Node) -> str:
    return "".join(_text(node).split())


def _within(node: Node, outer: Node) -> bool:
    return outer.start_byte <= node.start_byte and node.end_byte <= outer.end_byte


class _View:
    """A call read as a call of another function: the callee's own call (its arguments,
    its position) whose function is the caller's argument."""

    type = "call_expression"

    def __init__(self, function: Node, call: Node) -> None:
        self._function = function
        self._call = call
        self.parent = call.parent
        self.id = call.id
        self.start_byte = call.start_byte
        self.end_byte = call.end_byte
        self.text = call.text

    def child_by_field_name(self, name: str):
        return self._function if name == "function" else self._call.child_by_field_name(name)

    @property
    def children(self):
        return self._call.children

    @property
    def named_children(self):
        return self._call.named_children


@contextlib.contextmanager
def binding(call: Node, callee, caller) -> Iterator[None]:
    """While ``callee`` is judged as reached through ``call`` (a call in ``caller``):
    which argument each of its parameters was handed."""
    arguments = call.child_by_field_name("arguments")
    items = [] if arguments is None else [c for c in arguments.named_children if c.type != "comment"]
    spread = arguments is not None and any(c.type == "..." for c in arguments.children)
    mapping: dict[str, tuple[Node, object]] = {}
    if not spread:
        for index, name in enumerate(callee.parameters):
            if name is None or index >= len(items) or (callee.variadic and index == len(callee.parameters) - 1):
                continue
            mapping[name] = (items[index], caller)
    current = dict(_BOUND.get())
    current[callee.where] = mapping
    token = _BOUND.set(current)
    try:
        yield
    finally:
        _BOUND.reset(token)


def _parameter_binder(identifier: Node, declaration) -> Node | None:
    """The parameter of ``declaration`` an identifier names, or None."""
    from flag_cleanup import go_scope

    binders = go_scope.local_binders(identifier, _text(identifier))
    if len(binders) != 1 or binders[0].parent is None or binders[0].parent.type != "parameter_declaration":
        return None
    parameters = declaration.node.child_by_field_name("parameters")
    if parameters is None or not _within(binders[0], parameters):
        return None
    return binders[0]


def _mentions(declaration, binder: Node) -> list[Node]:
    """Every identifier in the body that names the parameter ``binder`` declares."""
    from flag_cleanup import go_scope

    name = _text(binder)
    found = []
    for node in cross_file_keys.walk(declaration.body):
        if node.type == "identifier" and _text(node) == name:
            binders = go_scope.local_binders(node, name)
            if len(binders) == 1 and binders[0].id == binder.id:
                found.append(node)
    return found


def _in_closure(node: Node, declaration) -> bool:
    parent = node.parent
    while parent is not None and parent.id != declaration.node.id:
        if parent.type == "func_literal":
            return True
        parent = parent.parent
    return False


def _only_called(declaration, binder: Node) -> bool:
    """Whether every mention of the parameter in the body is a call of it, outside closures."""
    for mention in _mentions(declaration, binder):
        parent = mention.parent
        if parent is None or parent.type != "call_expression" or parent.child_by_field_name("function") != mention:
            return False
        if _in_closure(mention, declaration):
            return False
    return True


def _names_only(node: Node) -> bool:
    """``a``, ``a.b``, ``a.b.c``: names and field selections, nothing that runs code."""
    while node.type == "selector_expression":
        node = node.child_by_field_name("operand")
        if node is None:
            return False
    return node.type == "identifier"


def bound_call(call: Node, declaration):
    """For a call of a function-typed parameter that the current path binds: ``(view,
    caller, name)`` to resolve it as a call of the caller's argument, a refusal reason
    (str), or None when ``call`` is no such call."""
    from flag_cleanup import go_scope

    function = call.child_by_field_name("function")
    if function is None or function.type != "identifier":
        return None
    binder = _parameter_binder(function, declaration)
    if binder is None:
        return None
    kind = binder.parent.child_by_field_name("type")
    if kind is None or kind.type != "function_type":
        return None
    name = _text(function)
    bound = _BOUND.get().get(declaration.where, {}).get(name)
    if bound is None:
        return None
    if not _only_called(declaration, binder):
        return f"calls `{name}`, a function value it is handed, which it also reassigns, stores or hands on"
    argument, caller = bound
    while argument.type == "parenthesized_expression" and argument.named_children:
        argument = argument.named_children[0]
    if argument.type == "identifier":
        if go_scope.local_binding(argument, _text(argument)) is not None:
            return f"calls `{name}`, a function value its caller holds in a variable (`{_text(argument)}`)"
        return _View(argument, call), caller, _text(argument)
    if argument.type == "selector_expression" and _names_only(argument):
        field = argument.child_by_field_name("field")
        if field is None:
            return None
        return _View(argument, call), caller, _text(field)
    return f"calls `{name}`, a function value its caller builds with `{_text(argument)[:40]}`, which this cannot follow"


# --- early default returns ---------------------------------------------------------------


def _written(declaration, binder: Node) -> bool:
    """Whether the body assigns the parameter or takes its address."""
    for mention in _mentions(declaration, binder):
        parent = mention.parent
        if parent is None:
            continue
        if parent.type == "unary_expression" and parent.children and parent.children[0].type == "&":
            return True
        holder = parent.parent if parent.type == "expression_list" else parent
        if holder is not None and holder.type in ("assignment_statement", "short_var_declaration", "range_clause"):
            left = holder.child_by_field_name("left")
            if left is not None and _within(mention, left):
                return True
        if parent.type in ("inc_statement", "dec_statement"):
            return True
    return False


def _root(node: Node) -> Node:
    while node.type == "selector_expression" and node.child_by_field_name("operand") is not None:
        node = node.child_by_field_name("operand")
    return node


def _own_binder(identifier: Node, declaration) -> Node | None:
    """The parameter or receiver of ``declaration`` an identifier names, or None."""
    from flag_cleanup import go_scope

    if identifier.type != "identifier":
        return None
    binders = go_scope.local_binders(identifier, _text(identifier))
    if len(binders) != 1 or binders[0].parent is None or binders[0].parent.type != "parameter_declaration":
        return None
    for field in ("parameters", "receiver"):
        listed = declaration.node.child_by_field_name(field)
        if listed is not None and _within(binders[0], listed):
            return binders[0]
    return None


def _chain_written(declaration, spelled: str) -> bool:
    """Whether the body assigns ``spelled`` (``c.ld``) or takes its address."""
    for node in cross_file_keys.walk(declaration.body):
        if node.type != "selector_expression" or _spelled(node) != spelled:
            continue
        parent = node.parent
        if parent is not None and parent.type == "unary_expression" and parent.children and parent.children[0].type == "&":
            return True
        holder = parent.parent if parent is not None and parent.type == "expression_list" else parent
        if holder is not None and holder.type in ("assignment_statement", "short_var_declaration", "range_clause"):
            left = holder.child_by_field_name("left")
            if left is not None and _within(node, left):
                return True
    return False


def _field_written(profile, declaration, chain: Node) -> bool:
    """For a chain ending in a field (``c.ld``): whether the field is exported (any
    package may write it), or any file of the declaring package assigns, increments or
    addresses a selector of that field name (a
    construction literal sets it, which is not this). Go leaves the order of a field
    read against the calls among a call's other arguments unspecified, so a field
    anything writes may not be the value the guard tested."""
    if chain.type != "selector_expression":
        return False
    field = chain.child_by_field_name("field")
    file = declaration.context[0]
    if field is None or file.clause is None:
        return True
    name = _text(field)
    if not (name[:1].islower() or name[:1] == "_"):
        return True  # an exported field can be written from any package
    for member in profile.packages.package(file.directory, file.clause):
        for node in cross_file_keys.walk(member.root):
            if node.type != "selector_expression":
                continue
            found = node.child_by_field_name("field")
            if found is None or _text(found) != name:
                continue
            parent = node.parent
            if parent is not None and parent.type in ("inc_statement", "dec_statement"):
                return True
            if parent is not None and parent.type == "unary_expression" and parent.children and parent.children[0].type == "&":
                return True
            holder = parent.parent if parent is not None and parent.type == "expression_list" else parent
            if holder is not None and holder.type in ("assignment_statement", "short_var_declaration", "range_clause"):
                left = holder.child_by_field_name("left")
                if left is not None and _within(node, left):
                    return True
    return False


def _read_parts(profile, read: Node, declaration):
    """``(sdk read, method, client check)`` for the read a function returns, or None.
    ``client check(identifier)`` says whether a name is the client the read goes through."""
    while read.type == "parenthesized_expression" and read.named_children:
        read = read.named_children[0]
    if read.type != "call_expression":
        return None
    count = len(profile.arguments(read))
    bound = bound_call(read, declaration)
    if isinstance(bound, str):
        return None
    if bound is not None:
        view, caller, method = bound
        file = caller.context[0]
        target = view
        receiver = view.child_by_field_name("function").child_by_field_name("operand")
    else:
        function = read.child_by_field_name("function")
        if function is None or function.type != "selector_expression":
            return None
        field = function.child_by_field_name("field")
        receiver = function.child_by_field_name("operand")
        method = _text(field) if field is not None else ""
        file = declaration.context[0]
        target = read
    if receiver is None or not _names_only(receiver):
        return None
    sdk = next((r for p in range(count) if (r := profile.sdk_read(target, method, p, file)) is not None), None)
    if sdk is None or not sdk.defaults or method not in sdk.defaults or not sdk.ready:
        return None

    def is_client(name: Node) -> bool:
        if bound is None:
            # The read's own receiver, spelled the same (`ld`, `c.ld`) from the same
            # parameter or receiver, which the body never writes, nor the chain itself.
            if not _names_only(name) or _spelled(name) != _spelled(receiver):
                return False
            ours, theirs = _own_binder(_root(name), declaration), _own_binder(_root(receiver), declaration)
            if ours is None or theirs is None or ours.id != theirs.id or _written(declaration, ours):
                return False
            return not _chain_written(declaration, _spelled(name)) and not _field_written(profile, declaration, receiver)
        if name.type != "identifier":
            return False
        binder = _parameter_binder(name, declaration)
        # Through a bound method value: a parameter the caller handed the receiver's chain.
        if binder is None or _written(declaration, binder):
            return False
        handed = _BOUND.get().get(declaration.where, {}).get(_text(name))
        if handed is None or handed[1].where != bound[1].where:
            return False
        argument = handed[0]
        while argument.type == "parenthesized_expression" and argument.named_children:
            argument = argument.named_children[0]
        if not _names_only(argument) or _spelled(argument) != _spelled(receiver):
            return False
        root = _own_binder(_root(argument), bound[1])
        if root is None and _root(argument).type == "identifier":
            from flag_cleanup import go_scope

            # A local of the caller: never written there.
            binders = go_scope.local_binders(_root(argument), _text(_root(argument)))
            if len(binders) != 1:
                return False
            root = binders[0]
        if root is None or _written(bound[1], root):
            return False
        return not _field_written(profile, bound[1], receiver)

    return sdk, method, is_client, read


def early_default(profile, statement: Node, declaration, read: Node | None) -> list[Node] | None:
    """The logging calls to check when ``statement`` is an early default return the read
    allows (see the module docstring); None when it is not one."""
    from flag_cleanup import go_handle_keys

    if read is None or statement.type != "if_statement" or statement.start_byte >= read.start_byte:
        return None
    if statement.child_by_field_name("initializer") is not None or statement.child_by_field_name("alternative") is not None:
        return None
    condition = statement.child_by_field_name("condition")
    consequence = statement.child_by_field_name("consequence")
    if condition is None or consequence is None:
        return None
    holder = next((c for c in consequence.named_children if c.type == "statement_list"), consequence)
    inner = [c for c in holder.named_children if c.type != "comment"]
    if not inner or inner[-1].type != "return_statement":
        return None
    calls = []
    for item in inner[:-1]:
        if item.type != "expression_statement" or not item.named_children or item.named_children[0].type != "call_expression":
            return None
        calls.append(item.named_children[0])
    values = inner[-1].named_children
    value = values[0] if len(values) == 1 else None
    if value is not None and value.type == "expression_list":
        value = value.named_children[0] if len(value.named_children) == 1 else None
    if value is None:
        return None
    parts = _read_parts(profile, read, declaration)
    if parts is None:
        return None
    sdk, method, is_client, call = parts
    arguments = profile.arguments(call)
    index = sdk.defaults[method]
    if index >= len(arguments) or _spelled(arguments[index]) != _spelled(value):
        return None
    if not (
        value.type in ("true", "false", "nil", "int_literal", "float_literal")
        or (value.type == "identifier" and _parameter_binder(value, declaration) is not None)
        or go_handle_keys.value_kind(value, declaration) is not None and go_handle_keys.value_kind(value, declaration)[0] == "plain"
    ):
        return None
    return calls if _client_check(condition, sdk, is_client) else None


def _client_check(condition: Node, sdk, is_client) -> bool:
    """``<client> == nil``, ``!<client>.<ready>()``, or ``||`` of those."""
    while condition.type == "parenthesized_expression" and condition.named_children:
        condition = condition.named_children[0]
    if condition.type == "binary_expression":
        operator = condition.child_by_field_name("operator")
        left, right = condition.child_by_field_name("left"), condition.child_by_field_name("right")
        if operator is None or left is None or right is None:
            return False
        if _text(operator) == "||":
            return _client_check(left, sdk, is_client) and _client_check(right, sdk, is_client)
        return _text(operator) == "==" and right.type == "nil" and is_client(left)
    if condition.type == "unary_expression":
        operator = condition.child_by_field_name("operator")
        operand = condition.child_by_field_name("operand")
        if operator is None or _text(operator) != "!" or operand is None or operand.type != "call_expression":
            return False
        function = operand.child_by_field_name("function")
        arguments = operand.child_by_field_name("arguments")
        if function is None or function.type != "selector_expression" or arguments is None or arguments.named_children:
            return False
        field = function.child_by_field_name("field")
        subject = function.child_by_field_name("operand")
        return field is not None and subject is not None and _text(field) in sdk.ready and is_client(subject)
    return False


def early_return_allowed(profile, node: Node, declaration, read: Node) -> bool:
    """Whether a ``return`` sits as the last statement of a top-level early default
    ``if`` (:func:`early_default`) of the read's function."""
    statement = node.parent
    while statement is not None and statement.type != "if_statement":
        if statement.type in _FUNCTIONS:
            return False
        statement = statement.parent
    if statement is None:
        return False
    body = declaration.body
    holder = next((c for c in body.named_children if c.type == "statement_list"), body) if body is not None else None
    if holder is None or statement.parent is None or statement.parent.id != holder.id:
        return False
    # The logging calls before it are held to known sinks by the body rule
    # (:func:`flag_cleanup.key_proof.body_refusal`), which names the one that is not.
    return early_default(profile, statement, declaration, read) is not None
