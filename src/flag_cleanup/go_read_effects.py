"""What a folded Go read evaluated besides the flag, kept as ``_ = <expr>``.

The fold replaces a whole read with one literal: ``gc().IsFlagEnabled(ctx, "KEY",
org())`` becomes ``true``, and ``gc()`` and ``org()`` no longer run. Go evaluates a
method call's receiver, then its arguments, before the call, so each of them is
an effect the customer's program had whatever the flag said. This pass runs
BEFORE the engine, on the bytes it will see, and writes every receiver and
argument that can do work (holds a call or a channel receive outside a function
literal) as a statement of its own, on the lines before the statement holding
the read, in that order::

    if gc().IsFlagEnabled(ctx, "KEY", org()) {      _ = gc()
        …                                       ->  _ = org()
    }                                               if gc().IsFlagEnabled(ctx, "KEY", org()) {

The read is left whole; the engine folds it as before, and the kept statements
run where the read's evaluation started. A receiver or argument that does no
work (a name, a field chain, a literal, an operator on those, an index, a builtin
that can be constant such as ``len`` unless the file or its package spells that name
otherwise, ``context.Background()``, a conversion to a predeclared type) is left to
the fold unchanged, and a type assertion (``x.(T)``) is work and is kept, so ``s.c.IsFlagEnabled(…)`` folds exactly as it did, and
``1<<len(arr)`` is not kept as ``_ = 1 << len(arr)``, which would give the
constant the default type. Each kept expression is written as gofmt writes it
alone on the right of ``_ =`` (:func:`kept_text`: go/printer spaces binary
operators by depth, so ``"org-"+org()`` as an argument is ``"org-" + org()``
there), with the file's own line endings.

Moving work to before the statement is only the same program when nothing in
that statement runs before the read, the read always runs, and every name the
kept text reads means the same variable there. So the read must be reached from
the statement through positions evaluated first and unconditionally: the
initializer of an ``if``/``switch``, or its condition when it has no
initializer (an initializer can bind or set a name the condition reads), and
that ``if``/``switch`` a statement of a block (not an ``else if``), the value of a ``:=``,
``=``, ``var`` (one spec, inside a function), ``return`` or ``ch <-``, an
argument or an element, the left operand of ``&&``/``||``, an operand of ``!``
or of another operator, parentheses. Everything evaluated to the read's left on
the way must do no work. The statement must start its line, and each kept
expression must fit on one line. Any other read that does work is a refusal
with the reason (:func:`refusal_reason`, asked of the engine's output, so a read
this pass did not rewrite cannot be folded with its work dropped).
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field

from tree_sitter import Node

from flag_cleanup import discarded_calls, go_handle_reads, go_predeclared, go_pure_calls, mock_stubs
from flag_cleanup.syntax import _parse, _walk

KIND = "kept receiver or argument"
#: A read whose work-free left operand :func:`decide_operands` dropped; the engine must fold the read.
DECIDED_KIND = "dropped operand"

#: Where a statement of a function body sits.
_BODIES = frozenset({"statement_list", "block"})
#: Statements whose evaluation can be preceded by a statement of its own.
_STATEMENTS = frozenset(
    {
        "expression_statement", "short_var_declaration", "assignment_statement", "var_declaration",
        "return_statement", "if_statement", "expression_switch_statement", "send_statement",
    }
)
#: Containers where every child left of the read is evaluated before it.
_ORDERED = frozenset(
    {
        "argument_list", "expression_list", "literal_value", "keyed_element", "literal_element",
        "parenthesized_expression", "composite_literal",
    }
)


def _text(node: Node) -> str:
    return node.text.decode("utf-8")


def _flat(text: str) -> str:
    return " ".join(text.split())


@dataclass(frozen=True)
class _Hoist:
    statement: Node
    #: The receiver and arguments that do work, in evaluation order, as gofmt
    #: writes each on the right of ``_ =``.
    expressions: tuple[str, ...]
    call: Node
    #: The read is the whole statement (a discarded read): the kept lines take
    #: its place, since nothing is left to fold.
    bare: bool = False
    #: Comments inside a discarded read's own text, outside the kept expressions:
    #: the read goes, and they stay, above the first kept line.
    comments: tuple[str, ...] = ()


@dataclass(frozen=True)
class _Declined:
    call: Node
    reason: str


#: Builtins that do no work and can be constant: ``1 << len(arr)`` is a constant,
#: and as ``_ = 1 << len(arr)`` it takes the default type and can overflow.
_CONSTANT_BUILTINS = frozenset({"len", "cap", "min", "max", "real", "imag", "complex"})

#: Predeclared types a one-argument conversion may name without running code:
#: ``string(id)``, ``int64(limit)``. Unless the file or package declares the name.
_BASIC_TYPES = frozenset(
    "bool string byte rune int int8 int16 int32 int64 uint uint8 uint16 uint32 uint64 uintptr "
    "float32 float64 complex64 complex128".split()
)

#: The names whose meaning :func:`does_work` assumes, so a declaration of one is a shadow.
_SHADOWABLE = _CONSTANT_BUILTINS | _BASIC_TYPES | {"unsafe"}

#: The standard library calls that take no argument and do nothing but return a
#: value (``context.Background()``, ``context.TODO()``), by import path.
_INERT_STDLIB_CALLS = {"context": frozenset({"Background", "TODO"})}


def _declarations(root: Node, imports: bool = True) -> Iterable[str]:
    """Every name ``root`` declares anywhere, once per declaration."""
    for node in _walk(root):
        if node.type in ("function_declaration", "var_spec", "const_spec", "type_spec", "type_alias",
                         "parameter_declaration", "variadic_parameter_declaration", "type_parameter_declaration"):
            yield from (_text(n) for n in node.children_by_field_name("name"))
        elif node.type == "type_switch_statement":
            alias = node.child_by_field_name("alias")
            if alias is not None:
                yield from (_text(n) for n in alias.named_children if n.type == "identifier")
        elif node.type in ("short_var_declaration", "range_clause", "receive_statement"):
            left = node.child_by_field_name("left")
            if left is not None:
                yield from (_text(n) for n in left.named_children if n.type == "identifier")
        elif imports and node.type == "import_spec":
            name = node.child_by_field_name("name")
            if name is not None:
                yield _text(name)


def _declared_names(root: Node, imports: bool = True) -> frozenset[str]:
    """Every name ``root`` declares anywhere: a builtin it shadows is a call like any other."""
    return frozenset(_declarations(root, imports))


def inert_types(root: Node) -> frozenset[str]:
    """``type:Name=basic`` for each package-level ``type Name basic`` (or ``type Name
    Other`` of one already listed) that this file declares exactly once and spells
    nowhere else as a declaration: ``Name(x)`` is then a conversion, which runs no
    code, to a type whose underlying type is the predeclared ``basic``. Only this
    file is read, so a type declared in a sibling file is not known and its
    conversion stays a call."""
    counts: dict[str, int] = {}
    for name in _declarations(root):
        counts[name] = counts.get(name, 0) + 1
    declared: dict[str, str] = {}
    for node in root.children:
        if node.type != "type_declaration":
            continue
        for spec in node.named_children:
            if spec.type != "type_spec" or spec.child_by_field_name("type_parameters") is not None:
                continue
            name, under = spec.child_by_field_name("name"), spec.child_by_field_name("type")
            if name is not None and under is not None and under.type == "type_identifier":
                declared[_text(name)] = _text(under)
    found: dict[str, str] = {}
    changed = True
    while changed:
        changed = False
        for name, under in declared.items():
            if name in found or counts.get(name) != 1:
                continue
            if under in _BASIC_TYPES and counts.get(under, 0) == 0:
                found[name] = under
                changed = True
            elif under in found and under != name:
                found[name] = found[under]
                changed = True
    return frozenset(f"type:{name}={under}" for name, under in found.items())


def shadowed_names(root: Node) -> frozenset[str]:
    """The names :func:`does_work` assumes that ``root`` itself declares."""
    return _declared_names(root) & _SHADOWABLE


def inert_packages(root: Node) -> frozenset[str]:
    """``name=path`` for each name this file gives a standard-library package whose
    argument-less constructors do nothing (``context`` for ``context.Background()``).

    Like :mod:`flag_cleanup.go_predeclared`, not a list of binding sites: the
    import must be exactly that path, unaliased or aliased by a plain name, and the
    name must be spelled nowhere else as an ``identifier`` (a package-qualified
    type spells it as a ``package_identifier``) except as the operand of a
    selector (``context.Background``). Whatever else binds the name (a parameter,
    a local, a type-switch alias, a range variable) is an identifier that is not
    that operand, so it withholds; a use of something that does withholds too."""
    imports: list[tuple[str, str, Node]] = []
    for node in _walk(root):
        if node.type != "import_spec":
            continue
        path = node.child_by_field_name("path")
        if path is None or _text(path)[1:-1] not in _INERT_STDLIB_CALLS:
            continue
        alias = node.child_by_field_name("name")
        name = _text(alias) if alias is not None else _text(path)[1:-1]
        if name in ("_", "."):
            continue
        imports.append((name, _text(path)[1:-1], alias if alias is not None else path))
    found: set[str] = set()
    for name, path, spelled in imports:
        clean = True
        for node in _walk(root):
            if node.type not in ("identifier", "package_identifier") or _text(node) != name:
                continue
            if node.id == spelled.id or node.type == "package_identifier":
                continue
            parent = node.parent
            if parent is not None and parent.type == "selector_expression":
                operand = parent.child_by_field_name("operand")
                if operand is not None and operand.id == node.id:
                    continue
            clean = False
            break
        # Another import of the same name is a build error, not a case to handle.
        if clean and sum(1 for n, _, _ in imports if n == name) == 1:
            found.add(f"{name}={path}")
    return frozenset(found)


def package_shadows(path: str | None, source: str) -> frozenset[str]:
    """The names :func:`does_work` assumes (``len``, ``string``, …) that this file
    cannot be trusted to mean what Go predeclares them as. Decided by
    :mod:`flag_cleanup.go_predeclared`, which withholds a kind (the builtins, the
    predeclared types) when the file spells one of its names anywhere but as a call's
    callee, when another file of the package declares one, or when the file or such a
    sibling does not parse; then every name of that kind counts as shadowed.
    Without a path nothing can be said about siblings, and the answer is the
    file's own declarations (:func:`shadowed_names`) alone."""
    if path is None:
        return frozenset()
    granted = {fact["go_unshadowed"] for fact in go_predeclared.unshadowed_facts(path, source)}
    shadowed: set[str] = set()
    if "builtins" not in granted:
        shadowed |= _CONSTANT_BUILTINS
    if "types" not in granted:
        shadowed |= _BASIC_TYPES
    return frozenset(shadowed)


def _is_constant_builtin(call: Node, shadowed: frozenset[str]) -> bool:
    function = call.child_by_field_name("function")
    if function is None:
        return False
    if function.type == "identifier":
        return _text(function) in _CONSTANT_BUILTINS and _text(function) not in shadowed
    if function.type == "selector_expression":
        operand = function.child_by_field_name("operand")
        return (
            operand is not None and operand.type == "identifier" and _text(operand) == "unsafe"
            and "unsafe" not in shadowed
        )
    return False


def _is_inert_stdlib_call(call: Node, inert: frozenset[str]) -> bool:
    """``context.Background()`` / ``context.TODO()`` with ``context`` the standard library's."""
    function = call.child_by_field_name("function")
    arguments = call.child_by_field_name("arguments")
    if function is None or function.type != "selector_expression" or arguments is None:
        return False
    if arguments.named_children:
        return False
    operand, field_ = function.child_by_field_name("operand"), function.child_by_field_name("field")
    if operand is None or field_ is None or operand.type != "identifier":
        return False
    for entry in inert:
        name, _, path = entry.partition("=")
        if path in _INERT_STDLIB_CALLS and name == _text(operand) and _text(field_) in _INERT_STDLIB_CALLS[path]:
            return True
    return False


def _is_basic_conversion(call: Node, shadowed: frozenset[str], inert: frozenset[str] = frozenset()) -> bool:
    """``string(x)``, ``int64(x)``: a conversion to a predeclared type, one argument.
    The argument still counts. A file or package that declares the name has a call.
    So is ``ID(x)`` for a type this file declares over a predeclared one
    (:func:`inert_types`), unless that predeclared name is shadowed."""
    function = call.child_by_field_name("function")
    arguments = call.child_by_field_name("arguments")
    if function is None or function.type != "identifier" or arguments is None:
        return False
    name = _text(function)
    spelled = name in _BASIC_TYPES and name not in shadowed
    declared = any(
        e.startswith(f"type:{name}=") and e.partition("=")[2] not in shadowed for e in inert
    )
    return (
        (spelled or declared)
        and len([a for a in arguments.named_children if a.type != "comment"]) == 1
        and not any(a.type == "variadic_argument" for a in arguments.named_children)
    )


def does_work(
    node: Node, shadowed: frozenset[str] = frozenset(), inert: frozenset[str] = frozenset(),
    pure: Callable[[Node], bool] | None = None,
) -> bool:
    """Whether evaluating ``node`` calls something or receives from a channel.
    A function literal's body is not evaluated there; calling one is. A builtin
    that can be constant (``len``, ``unsafe.Sizeof``, …), a one-argument
    conversion to a predeclared type (``string(id)``) and ``context.Background()``
    (``inert``, see :func:`inert_packages`) do no work of their own, unless the file
    or package declares the name; their arguments still count. A generic
    type's "conversion" (``f[int](x)``) may be a call of a generic function. A
    type assertion (``x.(T)``) counts as work: it panics when it fails, which is
    usually the point of writing it, and ``_ = x.(T)`` keeps that. An index
    expression does not (``xs[i]``, ``m[k]``): it can only panic by accident, a map
    cannot be told from a slice without types, and the single-value fold has always
    dropped it. A call ``pure`` proves to only read (:mod:`flag_cleanup.go_pure_calls`)
    does no work of its own either; its receiver and arguments still count."""
    stack = [node]
    while stack:
        current = stack.pop()
        if (
            current.type == "call_expression"
            and not _is_constant_builtin(current, shadowed)
            and not _is_basic_conversion(current, shadowed, inert)
            and not _is_inert_stdlib_call(current, inert)
            and not (pure is not None and pure(current))
        ):
            return True
        if current.type == "type_conversion_expression":
            kind = current.child_by_field_name("type")
            if kind is not None and kind.type == "generic_type":
                return True
        if current.type == "unary_expression" and _text(current).lstrip().startswith("<-"):
            return True
        if current.type == "type_assertion_expression":
            return True
        if current.type == "func_literal":
            continue
        stack.extend(current.children)
    return False


_does_work = does_work

#: Go's binary operator precedences, as go/token gives them.
_PRECEDENCE = {
    "*": 5, "/": 5, "%": 5, "<<": 5, ">>": 5, "&": 5, "&^": 5,
    "+": 4, "-": 4, "|": 4, "^": 4,
    "==": 3, "!=": 3, "<": 3, "<=": 3, ">": 3, ">=": 3,
    "&&": 2, "||": 1,
}


class _Unformattable(Exception):
    """The kept text would not be written the way gofmt writes it."""


def _operator(node: Node) -> str:
    operator = node.child_by_field_name("operator")
    return _text(operator) if operator is not None else ""


def _walk_binary(e: Node) -> tuple[bool, bool, int]:
    """go/printer's ``walkBinary``. In a tree-sitter tree a binary operand of lower
    precedence is always parenthesized, so the precedence checks there never skip."""
    precedence = _PRECEDENCE[_operator(e)]
    has4, has5, problem = precedence == 4, precedence == 5, 0
    left, right = e.child_by_field_name("left"), e.child_by_field_name("right")
    if left is not None and left.type == "binary_expression":
        h4, h5, p = _walk_binary(left)
        has4, has5, problem = has4 or h4, has5 or h5, max(problem, p)
    if right is not None and right.type == "binary_expression":
        h4, h5, p = _walk_binary(right)
        has4, has5, problem = has4 or h4, has5 or h5, max(problem, p)
    elif right is not None and right.type == "unary_expression":
        unary = _operator(right)
        if unary == "*":
            if _operator(e) == "/":
                problem = 5
        elif _operator(e) + unary in ("/*", "&&", "&^"):
            problem = 5
        elif _operator(e) + unary in ("++", "--"):
            problem = max(problem, 4)
    return has4, has5, problem


def _cutoff(e: Node, depth: int) -> int:
    has4, has5, problem = _walk_binary(e)
    if problem > 0:
        return problem + 1
    if has4 and has5:
        return 5 if depth == 1 else 4
    return 6 if depth == 1 else 4


def _named(node: Node) -> list[Node]:
    return [c for c in node.named_children if c.type != "comment"]


def _holds_binary(node: Node) -> bool:
    stack = [node]
    while stack:
        current = stack.pop()
        if current.type == "binary_expression":
            return True
        if current.type != "func_literal":
            stack.extend(current.children)
    return False


def _layout(node: Node, depth: int, edits: list[tuple[int, int, str]], source: bytes) -> None:
    """Collect the blanks gofmt writes around ``node``'s binary operators and slice
    colons when ``node`` is printed at ``depth`` (go/printer's ``expr1``)."""

    def gap(before: Node, after: Node, text: str) -> None:
        if source[before.end_byte:after.start_byte].strip(b" \t"):
            raise _Unformattable
        edits.append((before.end_byte, after.start_byte, text))

    kind = node.type
    if kind == "binary_expression":
        precedence = _PRECEDENCE.get(_operator(node))
        left, right = node.child_by_field_name("left"), node.child_by_field_name("right")
        operator = node.child_by_field_name("operator")
        if precedence is None or left is None or right is None or operator is None:
            raise _Unformattable
        blank = " " if precedence < _cutoff(node, depth) else ""
        gap(left, operator, blank)
        gap(operator, right, blank)
        same = left.type == "binary_expression" and _PRECEDENCE.get(_operator(left)) == precedence
        _layout(left, depth if same else depth + 1, edits, source)
        _layout(right, depth + 1, edits, source)
    elif kind == "parenthesized_expression":
        inner = _named(node)
        if len(inner) != 1 or inner[0].type == "parenthesized_expression":
            raise _Unformattable
        _layout(inner[0], max(depth - 1, 1), edits, source)
    elif kind == "unary_expression":
        operand = node.child_by_field_name("operand")
        if operand is not None:
            _layout(operand, 1 if _operator(node) == "*" else depth, edits, source)
    elif kind in ("selector_expression", "type_assertion_expression"):
        operand = node.child_by_field_name("operand")
        if operand is not None:
            _layout(operand, depth, edits, source)
        kind_node = node.child_by_field_name("type")
        if kind_node is not None and _holds_binary(kind_node):
            raise _Unformattable
    elif kind == "index_expression":
        operand, index = node.child_by_field_name("operand"), node.child_by_field_name("index")
        if operand is not None:
            _layout(operand, 1, edits, source)
        if index is not None:
            _layout(index, depth + 1, edits, source)
    elif kind == "slice_expression":
        operand = node.child_by_field_name("operand")
        if operand is not None:
            _layout(operand, 1, edits, source)
        indices = [node.child_by_field_name(f) for f in ("start", "end", "capacity")]
        present = [i for i in indices if i is not None]
        blanks = depth <= 1 and len(present) > 1 and any(i.type == "binary_expression" for i in present)
        children = [c for c in node.children if c.type != "comment"]
        for at, child in enumerate(children):
            if child.type != ":":
                continue
            before, after = children[at - 1], children[at + 1]
            gap(before, child, " " if blanks and before.type not in ("[", ":") else "")
            gap(child, after, " " if blanks and after.type not in ("]", ":") else "")
        for index in present:
            _layout(index, depth + 1, edits, source)
    elif kind == "call_expression":
        arguments = node.child_by_field_name("arguments")
        values = _named(arguments) if arguments is not None else []
        inner = depth + 1 if len(values) > 1 else depth
        function = node.child_by_field_name("function")
        if function is not None:
            _layout(function, inner, edits, source)
        for value in values:
            _layout(value, inner, edits, source)
    elif kind == "variadic_argument":
        for value in _named(node):
            _layout(value, depth, edits, source)
    elif kind == "type_conversion_expression":
        kind_node = node.child_by_field_name("type")
        if kind_node is not None and _holds_binary(kind_node):
            raise _Unformattable
        operand = node.child_by_field_name("operand")
        if operand is not None:
            _layout(operand, depth, edits, source)
    elif kind == "composite_literal":
        kind_node = node.child_by_field_name("type")
        if kind_node is not None and _holds_binary(kind_node):
            raise _Unformattable
        body = node.child_by_field_name("body")
        if body is not None:
            _layout(body, 1, edits, source)
    elif kind in ("literal_value", "keyed_element", "literal_element"):
        for child in _named(node):
            _layout(child, 1, edits, source)
    elif kind == "func_literal":
        return
    elif _holds_binary(node):
        raise _Unformattable


def kept_text(node: Node, source: bytes) -> str | None:
    """``node``'s text as gofmt writes it alone on the right of ``_ =``, or ``None``
    when that cannot be worked out. Only the blanks around binary operators and
    slice colons depend on where an expression sits (go/printer's depth), so only
    those are rewritten."""
    edits: list[tuple[int, int, str]] = []
    try:
        _layout(node, 1, edits, source)
    except _Unformattable:
        return None
    data = source[node.start_byte:node.end_byte]
    for start, end, text in sorted(edits, reverse=True):
        data = data[:start - node.start_byte] + text.encode("utf-8") + data[end - node.start_byte:]
    return data.decode("utf-8")


def _is_read(call: Node, flag_key: str, readers: dict[int, frozenset[str]], spellings: frozenset[str]) -> bool:
    function = call.child_by_field_name("function")
    if function is not None and function.type == "selector_expression":
        function = function.child_by_field_name("field")
    arguments = call.child_by_field_name("arguments")
    if function is None or arguments is None:
        return False
    name = _text(function)
    values = [c for c in arguments.named_children if c.type != "comment"]
    for position, names in readers.items():
        if name not in names or position >= len(values):
            continue
        value = values[position]
        if value.type == "interpreted_string_literal" and _text(value)[1:-1] == flag_key:
            return True
        if value.type in ("identifier", "selector_expression") and _text(value) in spellings:
            return True
    return False


def _operand(argument: Node) -> Node:
    """What an argument evaluates: the operand of ``f()...`` without the dots,
    which are not an expression of their own."""
    if argument.type == "variadic_argument":
        inner = _named(argument)
        if len(inner) == 1:
            return inner[0]
    return argument


_FLOAT_LITERALS = frozenset({"float_literal", "imaginary_literal"})
_LITERALS = _FLOAT_LITERALS | {"int_literal", "rune_literal"}


def _literal_constant(node: Node) -> bool | None:
    """Whether ``node`` is an expression of literals and operators only; ``True``
    when one of them is a float or imaginary literal, ``False`` when none is, and
    ``None`` when it is anything else (a name could be a typed constant)."""
    found = False
    stack = [node]
    while stack:
        current = stack.pop()
        if current.type in _LITERALS:
            found = found or current.type in _FLOAT_LITERALS
        elif current.type in ("parenthesized_expression", "unary_expression", "binary_expression"):
            stack.extend(c for c in current.named_children if c.type != "comment")
        else:
            return None
    return found


def _float_shift(node: Node) -> bool:
    """``1.0<<n()``: a shift of an untyped FLOAT constant. In an argument it takes
    the parameter's type (``uint64``); as ``_ = 1.0 << n()`` it defaults to
    ``float64``, which cannot be shifted."""
    if node.type != "binary_expression" or _operator(node) not in ("<<", ">>"):
        return False
    left = node.child_by_field_name("left")
    return left is not None and _literal_constant(left) is True


def _holds_float_shift(node: Node) -> bool:
    """A float shift reachable through parentheses, unary and binary operators
    only: through a call it is typed by the callee's parameter, as it was."""
    if _float_shift(node):
        return True
    if node.type in ("parenthesized_expression", "unary_expression", "binary_expression"):
        return any(_holds_float_shift(c) for c in _named(node))
    return False


def _kept_nodes(
    node: Node, shadowed: frozenset[str], inert: frozenset[str], pure: Callable[[Node], bool] | None = None
) -> list[Node]:
    """What of an argument that does work is written as ``_ = <it>``: the argument
    itself, or, when it holds a float shift, only the operands that do work, in
    evaluation order (the shift's constant operand runs nothing)."""
    if not _holds_float_shift(node):
        return [node]
    if _float_shift(node):
        right = node.child_by_field_name("right")
        return (
            _kept_nodes(right, shadowed, inert, pure)
            if right is not None and does_work(right, shadowed, inert, pure)
            else []
        )
    parts: list[Node] = []
    for child in _named(node):
        if does_work(child, shadowed, inert, pure):
            parts.extend(_kept_nodes(child, shadowed, inert, pure))
    return parts


def _working_parts(
    call: Node, shadowed: frozenset[str], inert: frozenset[str] = frozenset(),
    pure: Callable[[Node], bool] | None = None,
) -> list[Node]:
    """The receiver and arguments of ``call`` that do work, in evaluation order.
    A spread argument (``opts()...``) is its operand.

    ``context.Background()`` and ``context.TODO()`` do no work, so a read holding nothing else is
    deleted whole and takes the ``context`` import with it. When something else IS kept, they are
    kept too (``_ = context.Background()``): the statement stays in the file, and so must the
    name that the import it needs."""
    parts: list[Node] = []
    inert_calls: list[Node] = []
    function = call.child_by_field_name("function")
    if function is not None and function.type == "selector_expression":
        operand = function.child_by_field_name("operand")
        if operand is not None:
            if does_work(operand, shadowed, inert, pure):
                parts.append(operand)
            elif operand.type == "call_expression" and _is_inert_stdlib_call(operand, inert):
                inert_calls.append(operand)
    arguments = call.child_by_field_name("arguments")
    for argument in (c for c in (arguments.named_children if arguments is not None else []) if c.type != "comment"):
        if does_work(argument, shadowed, inert, pure):
            parts.extend(_kept_nodes(_operand(argument), shadowed, inert, pure))
        elif _operand(argument).type == "call_expression" and _is_inert_stdlib_call(_operand(argument), inert):
            inert_calls.append(_operand(argument))
    if not parts:
        return parts
    return sorted(parts + inert_calls, key=lambda n: n.start_byte)


def _left_of(parent: Node, child: Node) -> list[Node]:
    return [c for c in parent.children if c.end_byte <= child.start_byte]


def _statement(
    call: Node, shadowed: frozenset[str], inert: frozenset[str] = frozenset(),
    pure: Callable[[Node], bool] | None = None, until: Node | None = None,
) -> Node | str:
    """The statement the kept expressions go in front of, or why there is none.
    With ``until``, the walk stops at that ancestor and answers it: whether the
    read runs first and unconditionally within it."""

    def does_work(node: Node | None) -> bool:
        return node is not None and _does_work(node, shadowed, inert, pure)

    child, parent = call, call.parent
    while parent is not None:
        if until is not None and child.id == until.id:
            return until
        kind = parent.type
        if kind in _BODIES:
            if child.type not in _STATEMENTS:
                return "it is not in a statement the kept calls can be placed in front of"
            return child
        if kind == "source_file":
            return "it is at package level, where a call cannot be kept as a statement"
        if kind in ("expression_case", "communication_case"):
            return "it is a `case` value, which only runs when the earlier cases do not match"
        if kind in ("func_literal", "for_statement", "for_clause", "range_clause", "go_statement",
                    "defer_statement", "labeled_statement", "select_statement", "type_switch_statement"):
            return f"it is evaluated inside a `{kind.replace('_', ' ')}`, where the kept calls cannot run first"
        if kind == "if_statement":
            condition = parent.child_by_field_name("condition")
            initializer = parent.child_by_field_name("initializer")
            if child.id not in {n.id for n in (condition, initializer) if n is not None}:
                return "it is not in a statement the kept calls can be placed in front of"
            if parent.parent is not None and parent.parent.type == "if_statement":
                return "it is in an `else if`, which only runs when the earlier conditions are false"
            # The initializer can bind a name the condition reads (`if v := …; f(v)`
            # or `if v = …; f(v)`): in front of the `if`, that name means another
            # variable, or nothing.
            if initializer is not None and initializer.id != child.id:
                return "the `if` has an initializer, which runs first and can set a name the kept calls read"
        elif kind == "expression_switch_statement":
            value = parent.child_by_field_name("value")
            initializer = parent.child_by_field_name("initializer")
            if child.id not in {n.id for n in (value, initializer) if n is not None}:
                return "it is a `case` value, which only runs when the earlier cases do not match"
            if initializer is not None and initializer.id != child.id:
                return "the `switch` has an initializer, which runs first and can set a name the kept calls read"
        elif kind == "binary_expression":
            operator = parent.child_by_field_name("operator")
            left = parent.child_by_field_name("left")
            if left is None or left.id != child.id:
                if operator is not None and _text(operator) in ("&&", "||"):
                    return f"it is on the right of `{_text(operator)}`, so it does not always run"
                if does_work(left):
                    return "something to its left in the expression does work first"
        elif kind == "unary_expression":
            pass
        elif kind in _ORDERED or kind == "call_expression":
            if any(does_work(n) for n in _left_of(parent, child)):
                return "something to its left in the statement does work first"
        elif kind in ("short_var_declaration", "assignment_statement", "send_statement", "var_spec",
                      "return_statement", "expression_statement"):
            if any(does_work(n) for n in _left_of(parent, child)):
                return "something to its left in the statement does work first"
        elif kind == "var_declaration":
            if len([c for c in parent.named_children if c.type != "comment"]) != 1:
                return "it is one of several specs of a `var` declaration"
        else:
            return f"it sits inside a `{kind.replace('_', ' ')}`, where the kept calls cannot run first"
        child, parent = parent, parent.parent
    return "it is not in a statement the kept calls can be placed in front of"


def _starts_its_line(data: bytes, node: Node) -> bool:
    line = data.rfind(b"\n", 0, node.start_byte) + 1
    return data[line:node.start_byte].strip(b" \t") == b""


def _is_bare(statement: Node, call: Node) -> bool:
    """Whether ``call`` is all of the expression statement ``statement``."""
    if statement.type != "expression_statement":
        return False
    inner = [c for c in statement.named_children if c.type != "comment"]
    return len(inner) == 1 and inner[0].id == call.id


def _discarded(call: Node) -> bool:
    """Whether ``call`` is all of an expression statement."""
    return call.parent is not None and _is_bare(call.parent, call)


def _line_ends_after(data: bytes, node: Node) -> bool:
    """Nothing but blanks or a ``//`` comment follows ``node`` on its line."""
    end = data.find(b"\n", node.end_byte)
    rest = data[node.end_byte:] if end == -1 else data[node.end_byte:end]
    rest = rest.strip(b" \t\r")
    return rest == b"" or rest.startswith(b"//")


def _newline_of(data: bytes, node: Node) -> str:
    """The line ending of ``node``'s first line: the file's own, CRLF or LF."""
    end = data.find(b"\n", node.start_byte)
    return "\r\n" if end > 0 and data[end - 1:end] == b"\r" else "\n"


def _indent_of(data: bytes, node: Node) -> str:
    line = data.rfind(b"\n", 0, node.start_byte) + 1
    return data[line:node.start_byte].decode("utf-8")


def _errors(source: str) -> int:
    """How many syntax errors ``source`` has (a missing or unexpected token counts)."""
    return sum(1 for n in _walk(_parse(source, "go")) if n.is_error or n.is_missing)


def _mentions(source: str, flag_key: str, spellings: frozenset[str]) -> bool:
    return flag_key in source or any(s in source for s in spellings)


def _inner_comments(statement: Node, parts: list[Node]) -> tuple[str, ...]:
    """The comments inside ``statement`` that no kept expression holds, in order."""
    return tuple(
        _text(n) for n in _walk(statement)
        if n.type == "comment" and not any(p.start_byte <= n.start_byte and n.end_byte <= p.end_byte for p in parts)
    )


def scan(
    source: str, flag_key: str, accessors: Iterable[str], spellings: Iterable[str] = (),
    package: frozenset[str] = frozenset(), checker: go_pure_calls.Checker | None = None,
    path: str | None = None,
) -> tuple[list[_Hoist], list[_Declined]]:
    """The reads of ``source`` whose work this pass keeps, and the ones it cannot.
    ``package`` names the builtins another file of the package redeclares
    (:func:`package_shadows`); ``checker`` proves calls of the file ``path``
    into the checkout pure (:mod:`flag_cleanup.go_pure_calls`)."""
    spellings = frozenset(spellings)
    if flag_key not in source and not any(s in source for s in spellings):
        return [], []
    readers = go_handle_reads.readers_of(accessors)
    data = source.encode("utf-8")
    root = _parse(source, "go")
    shadowed = shadowed_names(root) | package
    inert = inert_packages(root) | inert_types(root)
    pure = None if checker is None else checker.predicate(path, root, source)
    hoists: list[_Hoist] = []
    declines: list[_Declined] = []
    for node in _walk(root):
        if node.type != "call_expression" or not _is_read(node, flag_key, readers, spellings):
            continue
        # A discarded read is only ever deleted by this pass (its statement
        # replaced by the kept lines); the engine declines one that holds any
        # call. So there every call is kept as before, proven or not.
        parts = _working_parts(node, shadowed, inert, None if _discarded(node) else pure)
        if not parts:
            continue
        statement = _statement(node, shadowed, inert, pure)
        texts = [kept_text(p, data) for p in parts]
        if isinstance(statement, str):
            declines.append(_Declined(node, statement))
        elif not _starts_its_line(data, statement):
            declines.append(_Declined(node, "the statement holding it shares its line with another"))
        elif any(b"\n" in p.text for p in parts):
            declines.append(_Declined(node, "a receiver or argument that does work spans several lines"))
        elif any(t is None for t in texts):
            declines.append(_Declined(node, "a receiver or argument that does work could not be laid out as gofmt would"))
        else:
            bare = _is_bare(statement, node)
            if bare and not _line_ends_after(data, statement):
                declines.append(_Declined(node, "the statement holding it shares its line with another"))
                continue
            comments = _inner_comments(statement, parts) if bare else ()
            if any("\n" in c for c in comments):
                declines.append(_Declined(node, "a comment inside it spans several lines"))
                continue
            hoists.append(_Hoist(statement, tuple(t for t in texts if t is not None), node, bare, comments))
    # Two reads that do work in one statement: the second one's work would
    # move ahead of the first read's.
    by_statement: dict[int, list[_Hoist]] = {}
    for hoist in hoists:
        by_statement.setdefault(hoist.statement.id, []).append(hoist)
    kept = []
    for hoist in hoists:
        if len(by_statement[hoist.statement.id]) > 1:
            declines.append(_Declined(hoist.call, "another read in the same statement does work too"))
        else:
            kept.append(hoist)
    return kept, declines


#: How many times :func:`_nest` splits one file: each split moves one read out of
#: the right of an ``&&``, and an ``if`` with several such reads takes one per pass.
_NEST_PASSES = 8
#: Tokens whose text a re-indent would change: a raw string or a comment over
#: several lines.
_VERBATIM = frozenset({"raw_string_literal", "comment", "interpreted_string_literal"})


def _conjuncts(node: Node) -> list[Node]:
    """The operands of an ``&&`` chain, left to right, through the parentheses
    around one. ``a && b && c`` runs each in turn and stops at the first false one,
    whatever its grouping."""
    if node.type == "binary_expression" and _operator(node) == "&&":
        left, right = node.child_by_field_name("left"), node.child_by_field_name("right")
        if left is not None and right is not None:
            return _conjuncts(left) + _conjuncts(right)
    if node.type == "parenthesized_expression":
        inner = _named(node)
        if len(inner) == 1 and inner[0].type == "binary_expression" and _operator(inner[0]) == "&&":
            return _conjuncts(inner[0])
    return [node]


def _needs_parentheses(node: Node) -> bool:
    """go/printer's ``stripParens``: a condition keeps its parentheses when they
    hold a composite literal of a named type outside any inner parentheses
    (``if (x == T{}) {``, where ``T{`` would open the body)."""
    stack = list(_named(node))
    while stack:
        current = stack.pop()
        if current.type == "parenthesized_expression":
            continue
        if current.type == "composite_literal":
            kind = current.child_by_field_name("type")
            if kind is not None and kind.type in ("type_identifier", "qualified_type"):
                return True
            continue
        stack.extend(current.named_children)
    return False


def _alone(texts: list[str]) -> str | None:
    """``texts`` joined by ``&&`` as gofmt writes them as an ``if`` condition: as
    the right of ``_ =`` (go/printer gives both depth 1), less one pair of
    parentheses around the whole, which gofmt strips from a condition."""
    source = f"package p\n\nvar _ = {' && '.join(texts)}\n"
    root = _parse(source, "go")
    if any(n.is_error or n.is_missing for n in _walk(root)):
        return None
    spec = next((n for n in _walk(root) if n.type == "var_spec"), None)
    value = None if spec is None else spec.child_by_field_name("value")
    items = [] if value is None else _named(value)
    if len(items) != 1:
        return None
    node = items[0]
    while node.type == "parenthesized_expression" and len(_named(node)) == 1 and not _needs_parentheses(node):
        node = _named(node)[0]
    return kept_text(node, source.encode("utf-8"))


def _split(
    call: Node, data: bytes, shadowed: frozenset[str], inert: frozenset[str],
    pure: Callable[[Node], bool] | None,
) -> tuple[Node, list[tuple[int, int, bytes]]] | None:
    """The edits that nest ``if c1 && … && ck && … && cn { body }`` (the read in
    ``ck``, ``k > 1``, no ``else``) as ``if c1 && … { if ck && … { body } }``: the
    same program, since the outer ``if`` runs the inner one exactly when its
    conditions hold, and nothing else. In the inner ``if`` the read runs first and
    unconditionally, so its work can be kept in front of it, inside the outer one.
    ``None`` when the read is in no such ``if``, or the split cannot be written as
    gofmt would."""
    child, parent = call, call.parent
    while parent is not None and parent.type != "if_statement":
        if parent.type in _BODIES or parent.type in ("func_literal", "source_file"):
            return None
        child, parent = parent, parent.parent
    if parent is None:
        return None
    statement = parent
    condition = statement.child_by_field_name("condition")
    block = statement.child_by_field_name("consequence")
    if (
        condition is None or block is None or condition.id != child.id
        or statement.child_by_field_name("alternative") is not None
    ):
        return None
    if b"\n" in condition.text or any(n.type == "comment" for n in _walk(condition)):
        return None
    conjuncts = _conjuncts(condition)
    k = next(
        (i for i, c in enumerate(conjuncts) if c.start_byte <= call.start_byte and call.end_byte <= c.end_byte), 0
    )
    if k == 0:
        return None
    # The read must run first and unconditionally within its conjunct, which is
    # where it runs within the inner `if`.
    if isinstance(_statement(call, shadowed, inert, pure, until=conjuncts[k]), str):
        return None
    left = _alone([_text(c) for c in conjuncts[:k]])
    right = _alone([_text(c) for c in conjuncts[k:]])
    if left is None or right is None:
        return None
    close = block.children[-1] if block.children else None
    if close is None or close.type != "}" or b"\n" not in block.text or not _starts_its_line(data, close):
        return None
    if any(n.type in _VERBATIM and b"\n" in n.text for n in _walk(block)):
        return None
    line = data.rfind(b"\n", 0, statement.start_byte) + 1
    rest = data[line:]
    indent = rest[:len(rest) - len(rest.lstrip(b" \t"))]
    if indent.strip(b"\t") != b"":
        return None
    newline = _newline_of(data, statement).encode("utf-8")
    edits = [
        (condition.start_byte, condition.end_byte,
         f"{left} {{".encode("utf-8") + newline + indent + b"\tif " + right.encode("utf-8")),
    ]
    start = data.find(b"\n", block.start_byte) + 1
    while 0 < start <= close.start_byte:
        end = data.find(b"\n", start)
        end = len(data) if end == -1 else end
        if data[start:end].strip(b" \t\r"):
            edits.append((start, start, b"\t"))
        start = end + 1
    edits.append((block.end_byte, block.end_byte, newline + indent + b"}"))
    return statement, edits


def _nest_once(
    source: str, flag_key: str, accessors: Iterable[str], spellings: frozenset[str], package: frozenset[str],
    checker: go_pure_calls.Checker | None, path: str | None,
) -> str:
    readers = go_handle_reads.readers_of(accessors)
    data = source.encode("utf-8")
    root = _parse(source, "go")
    shadowed = shadowed_names(root) | package
    inert = inert_packages(root) | inert_types(root)
    pure = None if checker is None else checker.predicate(path, root, source)
    chosen: list[tuple[Node, list[tuple[int, int, bytes]]]] = []
    for node in _walk(root):
        if node.type != "call_expression" or not _is_read(node, flag_key, readers, spellings):
            continue
        parts = _working_parts(node, shadowed, inert, pure)
        if not parts or not isinstance(_statement(node, shadowed, inert, pure), str):
            continue
        if any(b"\n" in p.text for p in parts) or any(kept_text(p, data) is None for p in parts):
            continue
        found = _split(node, data, shadowed, inert, pure)
        if found is None:
            continue
        statement, _ = found
        # One split per `if` per pass, and none inside another's body: the
        # outer one re-indents it.
        if any(s.start_byte <= statement.start_byte and statement.end_byte <= s.end_byte
               or statement.start_byte <= s.start_byte and s.end_byte <= statement.end_byte for s, _ in chosen):
            continue
        chosen.append(found)
    if not chosen:
        return source
    for start, end, text in sorted((e for _, edits in chosen for e in edits), key=lambda e: (e[0], e[1]), reverse=True):
        data = data[:start] + text + data[end:]
    return data.decode("utf-8")


def _nest(
    source: str, flag_key: str, accessors: Iterable[str], spellings: Iterable[str] = (),
    package: frozenset[str] = frozenset(), checker: go_pure_calls.Checker | None = None,
    path: str | None = None,
) -> str:
    """``source`` with each ``if`` whose condition holds a read that does work on
    the right of an ``&&`` nested in two (:func:`_split`), so that the read runs
    first in the inner one; a nesting that does not parse is not written."""
    spellings = frozenset(spellings)
    if flag_key not in source and not any(s in source for s in spellings):
        return source
    accessors = tuple(accessors)
    for _ in range(_NEST_PASSES):
        nested = _nest_once(source, flag_key, accessors, spellings, package, checker, path)
        if nested == source or _errors(nested) > _errors(source):
            return source
        source = nested
    return source


def _reason(call: Node, why: str) -> str:
    return (
        f"the read `{_flat(_text(call))}` evaluates a receiver or argument that does work, "
        f"which the fold would drop, and the work cannot be kept: {why}"
    )


def rewrite(
    source: str, flag_key: str, accessors: Iterable[str], spellings: Iterable[str] = (),
    package: frozenset[str] = frozenset(), checker: go_pure_calls.Checker | None = None,
    path: str | None = None,
) -> tuple[str, list[str]]:
    """``(rewritten source, the texts of the reads whose work was kept)``."""
    text, calls, _ = _rewrite(source, flag_key, accessors, spellings, package, checker, path)
    return text, calls


def decide_operands(
    source: str, flag_key: str, treatment: bool, accessors: Iterable[str], spellings: Iterable[str] = (),
    package: frozenset[str] = frozenset(), checker: go_pure_calls.Checker | None = None,
    path: str | None = None,
) -> tuple[str, list[str]]:
    """``L && <read>`` with the read answering ``false``, and ``L || <read>`` with it
    answering ``true``, written as the read alone (the engine then folds it and the
    branch it decides), and how many.

    The engine folds such a condition only when ``L`` holds no call at all, and
    keeps ``len(xs) > 0 && false`` because it cannot tell ``len`` from a call
    that does something: the flag is left half removed. Dropping ``L`` loses
    nothing when no part of it does work (:func:`does_work`: builtins that can
    be constant, conversions, calls proven to only read, no receive, no type
    assertion), and the read is the operand that decides, so ``L`` is not even
    the half that would run last. Only a read that is the right operand itself
    is taken, and only when nothing in the read itself is a call: the receiver
    and arguments a read keeps are :func:`scan`'s business, not this rewrite's.
    An ``L`` with no call at all is left to the engine, which folds it."""
    spellings = frozenset(spellings)
    if flag_key not in source and not any(x in source for x in spellings):
        return source, []
    readers = go_handle_reads.readers_of(accessors)
    data = source.encode("utf-8")
    root = _parse(source, "go")
    shadowed = shadowed_names(root) | package
    inert = inert_packages(root) | inert_types(root)
    pure = None if checker is None else checker.predicate(path, root, source)
    wanted = "&&" if not treatment else "||"
    edits: list[tuple[int, int, bytes]] = []
    for node in _walk(root):
        if node.type != "call_expression" or not _is_read(node, flag_key, readers, spellings):
            continue
        parent = node.parent
        if parent is None or parent.type != "binary_expression":
            continue
        operator = parent.child_by_field_name("operator")
        right = parent.child_by_field_name("right")
        left = parent.child_by_field_name("left")
        if operator is None or _text(operator) != wanted or right is None or right.id != node.id or left is None:
            continue
        if any(c.type == "call_expression" for c in _walk(node) if c.id != node.id):
            continue
        if not any(c.type == "call_expression" for c in _walk(left)):
            continue
        if does_work(left, shadowed, inert, pure):
            continue
        if any(c.type == "comment" for c in _walk(parent)):
            continue
        edits.append((parent.start_byte, parent.end_byte, data[node.start_byte:node.end_byte]))
    # Nested parents overlap: the outermost one's rewrite already holds the inner.
    edits = [
        e for i, e in enumerate(edits)
        if not any(j != i and o[0] <= e[0] and e[1] <= o[1] for j, o in enumerate(edits))
    ]
    for start, end, text in sorted(edits, reverse=True):
        data = data[:start] + text + data[end:]
    return data.decode("utf-8"), [_flat(text.decode("utf-8")) for _, _, text in edits]


def _reads_left(source: str, flag_key: str, accessors, spellings) -> bool:
    """Whether ``source`` still holds a read of this flag."""
    readers = go_handle_reads.readers_of(accessors)
    return any(
        n.type == "call_expression" and _is_read(n, flag_key, readers, frozenset(spellings))
        for n in _walk(_parse(source, "go"))
    )


#: What a report names the call of ANOTHER flag's read that the fold dropped.
DROPPED = "dropped flag read"


def _accessor_names(accessors: Iterable[str]) -> frozenset[str]:
    return frozenset(name for names in go_handle_reads.readers_of(accessors).values() for name in names)


def drop_decided(
    source: str, flag_key: str, treatment: bool, accessors: Iterable[str], spellings: Iterable[str] = (),
    package: frozenset[str] = frozenset(), checker: go_pure_calls.Checker | None = None,
    path: str | None = None,
) -> tuple[str, list[str]]:
    """``(source, the dropped texts)``: the operand beside a folded read that the read decides.

    ``!Q || !<read>`` with the read folded to ``true`` is ``!Q || true``: the engine keeps
    ``Q`` when it holds a call, and the condition (and the branch it makes dead) stays.
    When ``Q`` is built only of calls of a configured flag accessor (another flag's read,
    ruled side-effect free) whose receiver and arguments do no work, and the folded read
    decides the chain (``|| true``, ``&& false``, through ``!`` and parentheses), ``Q`` is
    written as the literal that leaves the chain to the fold (``false || true``), so the engine
    finishes it. Anything else about ``Q`` (a call that is not an accessor, an accessor
    argument that does work, a read of this flag) is left alone and the gate refuses as before."""
    spellings = frozenset(spellings)
    if flag_key not in source and not any(s in source for s in spellings):
        return source, []
    names = _accessor_names(accessors)
    readers = go_handle_reads.readers_of(accessors)
    data = source.encode("utf-8")
    root = _parse(source, "go")
    shadowed = shadowed_names(root) | package
    if {"true", "false"} & shadowed:
        return source, []
    inert = inert_packages(root) | inert_types(root)
    pure = None if checker is None else checker.predicate(path, root, source)

    def callee(call: Node) -> str:
        function = call.child_by_field_name("function")
        if function is not None and function.type == "selector_expression":
            function = function.child_by_field_name("field")
        return "" if function is None else _text(function)

    def accessor_read(call: Node) -> bool:
        return callee(call) in names and call.child_by_field_name("type_arguments") is None

    def either(call: Node) -> bool:
        return accessor_read(call) or (pure is not None and pure(call))

    edits: list[tuple[int, int, bytes]] = []
    dropped: list[str] = []
    for read in _walk(root):
        if read.type != "call_expression" or not _is_read(read, flag_key, readers, spellings):
            continue
        value, node = treatment, read
        while node.parent is not None:
            parent = node.parent
            if parent.type == "parenthesized_expression":
                node = parent
            elif parent.type == "unary_expression" and _text(parent).lstrip().startswith("!"):
                value, node = not value, parent
            elif parent.type == "binary_expression":
                operator = parent.child_by_field_name("operator")
                left, right = parent.child_by_field_name("left"), parent.child_by_field_name("right")
                symbol = "" if operator is None else _text(operator)
                if symbol not in ("&&", "||") or right is None or right.id != node.id or left is None:
                    break
                if value != (symbol == "||"):
                    break
                if (
                    does_work(left, shadowed, inert, pure)
                    and not does_work(left, shadowed, inert, either)
                    and not any(
                        c.type == "call_expression" and _is_read(c, flag_key, readers, spellings) for c in _walk(left)
                    )
                    and b"\n" not in left.text
                ):
                    edits.append((left.start_byte, left.end_byte, b"false" if symbol == "||" else b"true"))
                    dropped.append(_flat(_text(left)))
                node = parent
            else:
                break
    if not edits:
        return source, []
    for start, end, text in sorted(set(edits), reverse=True):
        data = data[:start] + text + data[end:]
    return data.decode("utf-8"), dropped


def _rewrite(
    source: str, flag_key: str, accessors: Iterable[str], spellings: Iterable[str] = (),
    package: frozenset[str] = frozenset(), checker: go_pure_calls.Checker | None = None,
    path: str | None = None,
) -> tuple[str, list[str], bool]:
    """:func:`rewrite`, and whether a discarded read was replaced outright."""
    nested = _nest(source, flag_key, accessors, spellings, package, checker, path)
    hoists, _ = scan(nested, flag_key, accessors, spellings, package, checker, path)
    if not hoists:
        return source, [], False
    source = nested
    data = source.encode("utf-8")
    edits: list[tuple[int, int, bytes]] = []
    for hoist in hoists:
        indent = _indent_of(data, hoist.statement)
        newline = _newline_of(data, hoist.statement)
        if hoist.bare:
            lines = (newline + indent).join([*hoist.comments, *(f"_ = {p}" for p in hoist.expressions)])
            edits.append((hoist.statement.start_byte, hoist.statement.end_byte, lines.encode("utf-8")))
            continue
        lines = "".join(f"_ = {p}{newline}{indent}" for p in hoist.expressions)
        start = hoist.statement.start_byte
        edits.append((start, start, lines.encode("utf-8")))
    for start, end, text in sorted(edits, reverse=True):
        data = data[:start] + text + data[end:]
    return data.decode("utf-8"), [_flat(_text(h.call)) for h in hoists], any(h.bare for h in hoists)


@dataclass
class Prepass(mock_stubs.Prepass):
    """Keeps each read's working receiver and arguments before the engine folds it."""

    #: The bare names this flag's key is declared under in the candidate files.
    names: frozenset[str] = field(default_factory=frozenset)
    #: Per file, why the rewrite was not written: its output would not parse.
    unparseable: dict[str, str] = field(default_factory=dict)
    #: A discarded read was replaced by its kept work: that is the fold, so the
    #: run did fold a read although the engine saw none.
    removed_a_read: bool = False
    #: Per file, the ``_ = <call>`` statements this pass wrote, so the pull
    #: request can tell them from a stranded local that was kept as a discard.
    kept_lines: dict[str, list[str]] = field(default_factory=dict)
    #: Proves calls into the checkout pure, once per run, for this pass and its gate.
    purity: go_pure_calls.Checker | None = None

    def spellings(self, path: str) -> frozenset[str]:
        return self.names | self.key_texts.get(path, frozenset())

    def apply(self, paths: list[str]) -> None:
        for path in paths:
            try:
                source = mock_stubs._read_exact(path)
            except (OSError, UnicodeDecodeError):
                continue
            key = os.path.abspath(path)
            if key in self.originals:
                continue
            spellings = self.spellings(path)
            if not _mentions(source, self.flag_key, spellings):
                continue
            if self.purity is None:
                self.purity = go_pure_calls.Checker(self.repo_dir)
            shadows = package_shadows(path, source)
            stripped, others = drop_decided(
                source, self.flag_key, self.treatment, self.accessors, spellings, shadows, self.purity, path
            )
            decided, dropped = decide_operands(
                stripped, self.flag_key, self.treatment, self.accessors, spellings, shadows, self.purity, path
            )
            dropped = [*dropped, *others]
            resolved, calls, bare = _rewrite(
                decided, self.flag_key, self.accessors, spellings, shadows, self.purity, path
            )
            if dropped:
                bare = True
            elif not calls:
                continue
            resolved = resolved if calls else decided
            # Whatever this pass writes, the engine has to read: a copy that is
            # not Go would abort it with an error that blames the customer's
            # file. The file is left as it is and the run refuses, naming this.
            if _errors(resolved) > _errors(source):
                self.unparseable[key] = (
                    "the receivers and arguments kept ahead of it are not valid Go, which the engine could not read"
                )
                continue
            self.removed_a_read = self.removed_a_read or bare
            self.kept_lines[key] = discarded_calls.introduced(source, resolved)
            self.spelled[key] = path
            self.originals[key] = source
            self.removals[key] = [mock_stubs.Removal(KIND, c) for c in calls] + [
                mock_stubs.Removal(DECIDED_KIND if c not in others else DROPPED, c) for c in dropped
            ]
            self.edited[key] = resolved
            mock_stubs._write_exact(path, resolved)

    def report(self, repo_dir: str) -> tuple[tuple[str, str, str], ...]:
        return ()


def _instantiations(node: Node) -> list[Node]:
    """The explicit instantiations ``f[int](x)`` under ``node``, a function
    literal's body left out. Tree-sitter reads them as ``type_conversion_expression``
    over a ``generic_type``, the same as ``T[int](x)``, a conversion to a generic type: only
    the declaration tells a call from a conversion, so each counts as a call."""
    found: list[Node] = []
    stack = [node]
    while stack:
        current = stack.pop()
        if current.type == "func_literal":
            continue
        if current.type == "type_conversion_expression":
            kind = current.child_by_field_name("type")
            if kind is not None and kind.type == "generic_type":
                found.append(current)
        stack.extend(current.children)
    return found


def _dropped_instantiation(
    baseline: str, content: str, flag_key: str, accessors: Iterable[str], spellings: frozenset[str]
) -> str | None:
    """Why ``content`` is refused when an explicit instantiation (``gen[int](1)``)
    that was an operand of ``&&`` or ``||`` is gone from it.

    The engine folds ``x && false`` to ``false`` when ``x`` holds no call, and
    reads an instantiation as a conversion, so ``gen[int](1) > 0 && <read>``
    loses the call. The read need not be written there: a local bound to it
    (``on := <read>; … && on``) is inlined first and lands in the same place,
    so every instantiation inside an ``&&``/``||`` chain of a file that
    mentions the flag counts. A call is work this pass cannot prove absent:
    the declaration of ``gen`` is not read here."""
    if flag_key not in baseline and not any(x in baseline for x in spellings):
        return None
    flat_before, flat_after = _flat(baseline), _flat(content)
    seen: set[str] = set()
    for chain in _walk(_parse(baseline, "go")):
        if chain.type != "binary_expression":
            continue
        operator = chain.child_by_field_name("operator")
        if operator is None or _text(operator) not in ("&&", "||"):
            continue
        for call in _instantiations(chain):
            text = _flat(_text(call))
            if text in seen:
                continue
            seen.add(text)
            if flat_after.count(text) < flat_before.count(text):
                return (
                    f"the explicit instantiation `{text}` in an `&&` or `||` condition would be dropped by the fold, "
                    "and it may be a call that does work"
                )
    return None


def refusal_reason(
    passes: Iterable[mock_stubs.Prepass],
    path: str,
    baseline: str,
    content: str,
    flag_key: str,
    accessors: Iterable[str],
    repo_dir: str | None = None,
) -> str | None:
    """Why ``content`` (``path``'s result, from ``baseline``, what the engine
    saw) is refused: a read that does work was folded without its work kept,
    or a read whose work was kept was not folded, so it would run twice."""
    key = os.path.abspath(path)
    mine = [p for p in passes if isinstance(p, Prepass)]
    kept = [r.text for p in mine for r in p.removals.get(key, ()) if r.kind == KIND]
    spellings: frozenset[str] = frozenset()
    for p in mine:
        spellings |= p.spellings(p.spelled.get(key, path))
    flat_before, flat_after = _flat(baseline), _flat(content)
    for text in kept:
        if text in flat_after:
            return (
                f"the read `{text}` was not folded after its receiver and arguments that do work "
                "were kept, so they would run twice"
            )
    # A read whose left operand was dropped to let the engine fold it: if the
    # engine declined (its key is shadowed, say), the operand is gone for nothing.
    for text in (r.text for p in mine for r in p.removals.get(key, ()) if r.kind == DECIDED_KIND):
        if text in flat_after:
            return (
                f"the read `{text}` was not folded after the work-free operand beside it was dropped, "
                "so the condition now means something else"
            )
    # Another flag's read dropped beside one of this flag's: if the engine then
    # left this flag's read standing, the other flag's read is gone for nothing.
    if any(r.kind == DROPPED for p in mine for r in p.removals.get(key, ())) and _reads_left(
        content, flag_key, accessors, spellings
    ):
        return (
            "another flag's read was dropped beside this flag's read, which the engine then left "
            "standing, so the condition now means something else"
        )
    dropped = _dropped_instantiation(baseline, content, flag_key, accessors, spellings)
    if dropped is not None:
        return dropped
    package = package_shadows(path, baseline) if _mentions(baseline, flag_key, spellings) else frozenset()
    checker = next((p.purity for p in mine if p.purity is not None), None) or go_pure_calls.Checker(repo_dir)
    hoists, declines = scan(baseline, flag_key, accessors, spellings, package, checker, path)
    found = [(h.call, "it was not rewritten before the fold") for h in hoists]
    found += [(d.call, d.reason) for d in declines]
    unclaimed = list(kept)
    broken = next((p.unparseable[key] for p in mine if key in p.unparseable), None)
    for call, why in sorted(found, key=lambda f: f[0].start_byte):
        if broken is not None:
            why = broken
        text = _flat(_text(call))
        if text in unclaimed:
            unclaimed.remove(text)
            continue
        if flat_after.count(text) < flat_before.count(text):
            return _reason(call, why)
    return None
