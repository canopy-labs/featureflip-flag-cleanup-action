"""Flag reads that are handed a function, in the languages TypeScript aside.

``flags.isEnabled("key") { on -> show(on) }`` answers through the function it is
given. Folded like any other read, the call goes and the function never runs, so
a read the run removed refuses the flag when it was handed one. TypeScript and
JavaScript have their own module (their names resolve through imports).

The question is asked of the FINISHED rewrite: whatever folded the read, the
call is in the customer's text and gone from the result. A read that stood in an
arm the flag's value kills, or in a test the run deleted, would never have run,
so it is no lost function.

A function handed to the read itself counts whatever it takes, alone or in a
list. One held inside a map, an object or a constructor's arguments counts when
its key or method is named as a callback (`on…`, `callback`, `done`), or when
the type built or implemented is one that is called back (`…Listener`,
`Runnable`, an interface with one method). Any other is ordinary.

A function is:

- one written in place, as an argument, inside a list or a map given as one, or
  after the call (a trailing lambda, a block);
- a reference to one (``::show``, ``&method(:show)``, ``[$this, 'show']``,
  ``show(...)``, a key path, an operator);
- a call that builds one from another (``functools.partial``, ``bind``);
- a name in scope that the file declares or assigns as one, or types as one.

Where the read's value is used, only what is visibly a function refuses. A value
is DROPPED only as a statement of its own (not the last of a Ruby, Kotlin, Swift
or lambda body), Go's `go`, `defer` and `_ =`, a braceless `if` or `when` branch,
and a Ruby modifier statement that is not last. There the argument is the only
way the answer can leave, so it must be proven to be no function, or be plainly
the context.

Harmless, because the function never gets the answer: a function without
parameters that only gives a literal (a default), and the fallback of an Unleash
client's read, once the file proves the client is Unleash's.

A read in the arm the flag's value kills never runs: of an `if` or a ternary
whose whole condition is a read with this key, or its negation, where the run
removed that condition.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass
from bisect import bisect_left
from difflib import SequenceMatcher
from functools import cached_property

from tree_sitter import Node

from flag_cleanup import cross_file_keys, syntax, inert_calls  # after syntax: the import cycle

FUNCTION, PLAIN, UNKNOWN = "function", "plain", "unknown"

LANGUAGES = frozenset({"java", "kt", "csharp", "go", "swift", "python", "ruby", "php", "dart"})


@dataclass(frozen=True)
class _Language:
    #: Node types of a call. Dart has none: see `_dart_calls`.
    calls: frozenset[str]
    #: Node types that are a function written in place, or a reference to one.
    functions: frozenset[str]
    #: Node types whose value is certainly no function.
    plain: frozenset[str]
    #: Node types that hold other values: an argument wrapper, a list, a map.
    holders: frozenset[str]
    #: Node types of a member access (`this.show`).
    members: frozenset[str]
    #: Types a function has, as the declaration spells them.
    function_types: re.Pattern[str]
    #: Whether a bare name can be a function the file declares.
    names_functions: bool = False


_PLAIN_TYPES = re.compile(
    r"(?:string|String|bool|boolean|Bool|Boolean|int|Int|Integer|long|Long|float|Float|double|Double|str)\??"
)


def _types(pattern: str) -> re.Pattern[str]:
    return re.compile(pattern, re.DOTALL)


_LANGUAGES = {
    "java": _Language(
        calls=frozenset({"method_invocation"}),
        functions=frozenset({"lambda_expression", "method_reference"}),
        plain=frozenset({
            "string_literal", "decimal_integer_literal", "decimal_floating_point_literal", "true", "false",
            "null_literal", "character_literal", "binary_expression", "unary_expression", "class_literal",
        }),
        holders=frozenset({"array_initializer", "parenthesized_expression", "cast_expression", "ternary_expression"}),
        members=frozenset({"field_access"}),
        function_types=_types(
            r"(?:[\w.]*\.)?(?:Runnable|Callable|\w*(?:Consumer|Supplier|Function|Predicate|Operator|Callback|Listener"
            r"|Handler))(?:<.*>)?"
        ),
    ),
    "kt": _Language(
        calls=frozenset({"call_expression"}),
        functions=frozenset({"lambda_literal", "anonymous_function", "callable_reference", "annotated_lambda"}),
        plain=frozenset({
            "string_literal", "number_literal", "float_literal", "boolean_literal", "null_literal",
            "character_literal", "binary_expression", "unary_expression",
        }),
        holders=frozenset({
            "value_argument", "parenthesized_expression", "spread_expression", "as_expression", "if_expression",
        }),
        members=frozenset({"navigation_expression"}),
        function_types=_types(
            r".*->.*|(?:[\w.]*\.)?(?:Runnable|Callable|\w*(?:Consumer|Supplier|Function|Predicate|Callback|Listener"
            r"|Handler))(?:<.*>)?\??"
        ),
    ),
    "csharp": _Language(
        calls=frozenset({"invocation_expression"}),
        functions=frozenset({"lambda_expression", "anonymous_method_expression"}),
        plain=frozenset({
            "string_literal", "verbatim_string_literal", "raw_string_literal", "interpolated_string_expression",
            "integer_literal", "real_literal", "boolean_literal", "null_literal", "character_literal",
            "binary_expression", "prefix_unary_expression", "typeof_expression",
        }),
        holders=frozenset({
            "argument", "parenthesized_expression", "cast_expression", "conditional_expression",
            "initializer_expression", "array_creation_expression", "implicit_array_creation_expression",
            "collection_expression", "collection_element",
        }),
        members=frozenset({"member_access_expression"}),
        function_types=_types(r"(?:[\w.]*\.)?(?:Action|Func|Predicate|\w*(?:Handler|Callback|Delegate))(?:<.*>)?\??"),
        names_functions=True,
    ),
    "go": _Language(
        calls=frozenset({"call_expression"}),
        functions=frozenset({"func_literal"}),
        plain=frozenset({
            "interpreted_string_literal", "raw_string_literal", "int_literal", "float_literal", "true", "false",
            "nil", "rune_literal", "binary_expression",
        }),
        holders=frozenset({
            "parenthesized_expression", "variadic_argument", "composite_literal", "literal_value", "literal_element",
            "keyed_element", "unary_expression",
        }),
        members=frozenset({"selector_expression"}),
        function_types=_types(r"func\b.*|(?:\w+\.)?\w*(?:Func|Handler|Callback)"),
        names_functions=True,
    ),
    "swift": _Language(
        calls=frozenset({"call_expression"}),
        functions=frozenset({"lambda_literal", "key_path_expression"}),
        plain=frozenset({
            "line_string_literal", "multi_line_string_literal", "integer_literal", "real_literal", "boolean_literal",
            "nil",
        }),
        holders=frozenset({"array_literal", "dictionary_literal", "tuple_expression"}),
        members=frozenset({"navigation_expression"}),
        function_types=_types(r".*->.*"),
        names_functions=True,
    ),
    "python": _Language(
        calls=frozenset({"call"}),
        functions=frozenset({"lambda"}),
        plain=frozenset({
            "string", "concatenated_string", "integer", "float", "true", "false", "none", "comparison_operator",
            "not_operator",
        }),
        holders=frozenset({
            "keyword_argument", "parenthesized_expression", "list", "tuple", "set", "dictionary", "pair",
            "list_splat", "dictionary_splat", "conditional_expression", "boolean_operator",
        }),
        members=frozenset({"attribute"}),
        function_types=_types(r".*\bCallable\b.*"),
        names_functions=True,
    ),
    "ruby": _Language(
        calls=frozenset({"call"}),
        functions=frozenset({"lambda", "block", "do_block"}),
        plain=frozenset({"string", "simple_symbol", "integer", "float", "true", "false", "nil"}),
        holders=frozenset({"array", "hash", "pair", "parenthesized_statements", "splat_argument", "conditional"}),
        members=frozenset(),
        function_types=_types(r"&"),
    ),
    "php": _Language(
        calls=frozenset({
            "member_call_expression", "nullsafe_member_call_expression", "scoped_call_expression",
            "function_call_expression",
        }),
        functions=frozenset({"anonymous_function", "anonymous_function_creation_expression", "arrow_function"}),
        plain=frozenset({"integer", "float", "boolean", "null", "binary_expression", "unary_op_expression"}),
        holders=frozenset({
            "argument", "array_element_initializer", "parenthesized_expression", "conditional_expression",
        }),
        members=frozenset({"member_access_expression"}),
        function_types=_types(r"\??\\?(?:callable|Closure)"),
    ),
    "dart": _Language(
        calls=frozenset(),
        functions=frozenset({"function_expression"}),
        plain=frozenset({
            "string_literal", "decimal_integer_literal", "decimal_floating_point_literal", "true", "false",
            "null_literal",
        }),
        holders=frozenset({
            "argument", "named_argument", "list_literal", "set_or_map_literal", "pair", "parenthesized_expression",
        }),
        members=frozenset(),
        function_types=_types(r".*\bFunction\b.*|VoidCallback\??|ValueChanged<.*>\??"),
        names_functions=True,
    ),
}


@dataclass(frozen=True)
class _Call:
    name: str
    start: int
    end: int
    #: The node the call is, or for Dart its argument selector.
    node: Node
    arguments: tuple[Node, ...]
    #: Functions written after the arguments: a trailing lambda, a block.
    trailing: tuple[Node, ...] = ()


def _text(node: Node | None) -> str:
    return "" if node is None else node.text.decode("utf-8", "replace")


def _last_name(node: Node | None) -> str:
    """The last name of a callee: `a.b.show` is `show`."""
    while node is not None and node.named_children and node.type not in ("identifier", "simple_identifier", "name"):
        # `IsEnabled<bool>`, `IsEnabled[bool]`: the name is before what it is given.
        node = node.named_children[0 if node.type in ("generic_name", "index_expression") else -1]
    return _text(node)


def _named(node: Node | None) -> tuple[Node, ...]:
    return () if node is None else tuple(c for c in node.named_children if "comment" not in c.type)


def _child(node: Node, kind: str) -> Node | None:
    return next((c for c in node.named_children if c.type == kind), None)


def _call(node: Node, language: str) -> _Call | None:
    span = (node.start_byte, node.end_byte, node)
    if language == "java":
        return _Call(_text(node.child_by_field_name("name")), *span, _named(node.child_by_field_name("arguments")))
    if language == "kt":
        held = _named(node)
        if not held:
            return None
        callee, trailing = held[0], tuple(c for c in held[1:] if c.type == "annotated_lambda")
        arguments = _named(_child(node, "value_arguments"))
        # `f(a) { }` is a call of `f(a)` with the lambda.
        if trailing and callee.type == "call_expression" and _child(callee, "annotated_lambda") is None:
            arguments = _named(_child(callee, "value_arguments"))
            callee = _named(callee)[0]
        elif node.parent is not None and node.parent.type == "call_expression" and _child(
            node.parent, "annotated_lambda"
        ) is not None and _named(node.parent)[0] == node:
            return None
        return _Call(_last_name(callee), *span, arguments, trailing)
    if language == "swift":
        held, suffix = _named(node), _child(node, "call_suffix")
        if not held or suffix is None:
            return None
        arguments = _named(_child(suffix, "value_arguments"))
        trailing = tuple(c for c in suffix.named_children if c.type == "lambda_literal")
        return _Call(_last_name(held[0]), *span, arguments, trailing)
    if language == "ruby":
        block = node.child_by_field_name("block")
        return _Call(
            _text(node.child_by_field_name("method")), *span, _named(node.child_by_field_name("arguments")),
            () if block is None else (block,),
        )
    callee = node.child_by_field_name("function") or node.child_by_field_name("name")
    return _Call(_last_name(callee), *span, _named(node.child_by_field_name("arguments")))


def _dart_head(selector: Node) -> Node:
    """Where the chain a selector belongs to starts."""
    head = selector
    while head.type in ("selector", "cascade_section") and head.prev_named_sibling is not None:
        head = head.prev_named_sibling
    return head


def _dart_call(selector: Node) -> _Call | None:
    """`a.b(c)` is a name followed by sibling selectors: the one holding the
    arguments, and the callee's name just before it."""
    part = _child(selector, "argument_part")
    before = selector.prev_named_sibling
    if part is None or before is None or selector.parent is None:
        return None
    return _Call(
        _last_name(before), _dart_head(selector).start_byte, selector.end_byte, selector,
        _named(_child(part, "arguments")),
    )


def _calls(root: Node, language: str) -> Iterator[_Call]:
    table = _LANGUAGES[language]
    for node in cross_file_keys.walk(root):
        if language == "dart":
            found = _dart_call(node) if node.type == "selector" else None
        else:
            found = _call(node, language) if node.type in table.calls else None
        if found is not None:
            yield found


# -- what an argument is -------------------------------------------------------


#: Nodes whose declarations are visible only inside them.
_FUNCTION_SCOPES = frozenset({
    "method_declaration", "constructor_declaration", "compact_constructor_declaration", "function_declaration",
    "function_definition", "local_function_statement", "secondary_constructor", "anonymous_initializer",
    "init_declaration", "accessor_declaration", "method", "singleton_method", "function_body", "lambda",
    "lambda_expression", "lambda_literal", "anonymous_function", "anonymous_function_creation_expression",
    "anonymous_method_expression", "arrow_function", "func_literal", "function_expression", "block", "do_block",
})

#: Nodes that hold members.
_TYPE_SCOPES = frozenset({
    "class_declaration", "class_definition", "class", "module", "object_declaration", "object_literal",
    "struct_declaration", "record_declaration", "interface_declaration", "enum_declaration", "trait_declaration",
    "extension_declaration", "mixin_declaration",
})


def _scope(node: Node, language: str, functions: bool = True) -> Node:
    """The function (unless ``functions`` is off) or type ``node`` stands in,
    or the file."""
    held = node
    while held.parent is not None:
        held = held.parent
        kind = held.type
        # A `block` is a Ruby function, and only a braced body elsewhere.
        if kind in _TYPE_SCOPES:
            return held
        if functions and kind in _FUNCTION_SCOPES and (kind not in ("block", "do_block") or language == "ruby"):
            return held
        # Dart writes the body beside the signature that names the parameters.
        if functions and language == "dart" and kind.endswith("_signature"):
            body = held
            while body.next_named_sibling is None and body.parent is not None and body.parent.type.endswith(
                "signature"
            ):
                body = body.parent
            if body.next_named_sibling is not None and body.next_named_sibling.type == "function_body":
                return body.next_named_sibling
    return held


@dataclass(frozen=True)
class _Binding:
    #: The type as written; ``()`` for a function declaration.
    written: str
    value: Node | None
    #: Where the name is visible.
    scope: Node


#: Languages where assigning to a new name declares it where the assignment is.
_DECLARES_BY_ASSIGNING = frozenset({"python", "ruby", "php"})


def _declarations(root: Node, language: str) -> dict[str, list[_Binding]]:
    """``name -> bindings`` of what the file declares and assigns."""
    found: dict[str, list[_Binding]] = {}
    assignments: list[tuple[Node, Node, Node]] = []

    def add(name: Node | None, kind: Node | str | None = None, value: Node | None = None,
            scope: Node | None = None) -> None:
        if name is not None:
            found.setdefault(_text(name).lstrip("$@"), []).append(_Binding(
                kind if isinstance(kind, str) else _text(kind), value,
                _scope(name, language) if scope is None else scope,
            ))

    functions = _LANGUAGES[language].names_functions
    for node in cross_file_keys.walk(root):
        kind = node.type
        if functions and kind in (
            "function_declaration", "method_declaration", "local_function_statement", "function_definition",
            "function_signature", "protocol_function_declaration",
        ):
            # From outside the signature, so a Dart method is its class's.
            declared = node
            while declared.parent is not None and (
                declared.parent.type.endswith("signature")
                # Dart's local function is a lambda holding its own name.
                or (language == "dart" and declared.parent.type == "lambda_expression")
            ):
                declared = declared.parent
            add(node.child_by_field_name("name"), "()", scope=_scope(declared, language))
        if kind in ("assignment", "assignment_expression", "assignment_statement"):
            held = _named(node)
            left = node.child_by_field_name("left") or node.child_by_field_name("target")
            right = node.child_by_field_name("right") or node.child_by_field_name("result")
            left = left if left is not None else next(iter(held), None)
            # Dart's `right` is only the first link of a chain.
            right = right if right is not None and language != "dart" else (held[-1] if len(held) > 1 else None)
            if left is None or right is None:
                continue
            if language == "go":
                assignments.extend((node, a, b) for a, b in zip(_named(left), _named(right)))
            else:
                assignments.append((node, left, right))
            continue
        if language == "java":
            if kind == "formal_parameter":
                add(node.child_by_field_name("name"), node.child_by_field_name("type"))
            elif kind in ("field_declaration", "local_variable_declaration"):
                for each in node.named_children:
                    if each.type == "variable_declarator":
                        add(each.child_by_field_name("name"), node.child_by_field_name("type"),
                            each.child_by_field_name("value"))
        elif language == "kt":
            if kind in ("parameter", "class_parameter"):
                held = [c for c in _named(node) if c.type != "modifiers"]
                if len(held) > 1:
                    add(held[0], held[1], held[2] if len(held) > 2 else None)
            elif kind == "property_declaration":
                variable = _child(node, "variable_declaration")
                if variable is not None:
                    held, after = _named(variable), [c for c in _named(node) if c.start_byte > variable.end_byte]
                    add(held[0], held[1] if len(held) > 1 else None, after[0] if after else None)
        elif language == "csharp":
            if kind in ("parameter", "property_declaration"):
                add(node.child_by_field_name("name"), node.child_by_field_name("type"))
            elif kind == "variable_declaration":
                for each in node.named_children:
                    if each.type == "variable_declarator":
                        held = _named(each)
                        add(each.child_by_field_name("name"), node.child_by_field_name("type"),
                            held[-1] if len(held) > 1 else None)
        elif language == "go":
            if kind in ("parameter_declaration", "field_declaration", "var_spec", "const_spec"):
                value = node.child_by_field_name("value")
                for name in node.children_by_field_name("name"):
                    add(name, node.child_by_field_name("type"), _named(value)[0] if _named(value) else None,
                        scope=root if kind == "field_declaration" else None)
            elif kind == "short_var_declaration":
                for name, value in zip(_named(node.child_by_field_name("left")),
                                       _named(node.child_by_field_name("right"))):
                    add(name, None, value)
        elif language == "swift":
            if kind == "parameter":
                held = [c for c in _named(node) if c.type != "parameter_modifiers"]
                names = [c for c in held if c.type == "simple_identifier"]
                if names:
                    add(names[-1], held[-1])
            elif kind == "property_declaration":
                annotation = _child(node, "type_annotation")
                add(node.child_by_field_name("name"), _text(annotation).lstrip(": "),
                    node.child_by_field_name("value"))
        elif language == "python":
            if kind == "typed_parameter":
                add(_named(node)[0], node.child_by_field_name("type"))
            elif kind == "typed_default_parameter":
                add(node.child_by_field_name("name"), node.child_by_field_name("type"))
        elif language == "ruby":
            if kind == "block_parameter":
                add(node.child_by_field_name("name"), "&")
        elif language == "php":
            if kind in ("simple_parameter", "property_promotion_parameter"):
                add(node.child_by_field_name("name"), node.child_by_field_name("type"))
            elif kind == "const_element" and len(_named(node)) == 2:
                add(_named(node)[0], None, _named(node)[1])
            elif kind == "function_definition":
                add(node.child_by_field_name("name"), "()", scope=root)
        elif language == "dart":
            if kind == "formal_parameter" and _child(node, "formal_parameter_list") is not None:
                # The old way to write a function parameter.
                add(_child(node, "identifier"), "void Function()")
            elif kind == "formal_parameter":
                held = _named(node)
                typed = next((c for c in held if c.type == "function_type"), None)
                add(node.child_by_field_name("name"), typed or (held[0] if len(held) > 1 else None))
            elif kind in ("initialized_identifier", "initialized_variable_definition", "static_final_declaration"):
                held = _named(node)
                names = [i for i, c in enumerate(held) if c.type == "identifier"]
                if names:
                    at = names[0]
                    typed = held[at - 1] if at else None
                    # A field writes its type before the list of names.
                    if typed is None and node.parent.type == "initialized_identifier_list":
                        typed = node.parent.prev_named_sibling
                    add(held[at], typed, held[at + 1] if len(held) > at + 1 else None)
    # After the declarations: an assignment to a name the function does not
    # declare writes a member.
    for node, left, right in assignments:
        written = _text(left)
        name = re.search(r"(\w+)\s*$", written)
        if name is None or name.group(1) == "_":
            continue
        scope = _scope(node, language)
        member = written.startswith("@") or "." in written or "->" in written or "::" in written
        if member or (language not in _DECLARES_BY_ASSIGNING and not any(
            b.scope == scope for b in found.get(name.group(1), ())
        )):
            scope = _scope(node, language, functions=False)
        # The annotation of `x: Callable = make()`.
        found.setdefault(name.group(1), []).append(
            _Binding(_text(node.child_by_field_name("type")), right, scope)
        )
    return found


#: A type, or a factory, whose product is called back.
_CALLBACK_TYPE = re.compile(
    r"\w*(?:Callback|Listener|Handler|Observer|Consumer|Delegate|Block|Function|Supplier|Predicate)"
    r"|Runnable|Callable|Action|Func"
)

#: A member, or a key, that is given an answer, by its name.
_CALLBACK_KEY = re.compile(
    r"[oO]n[A-Z_]\w*|\w*(?:[cC]allback|[hH]andler|[lL]istener|[oO]bserver)s?"
    r"|(?i:cbs?|next|success|error|done|resolve|reject|then|complete|handler|listener|callback)"
)

#: A bare name.
_NAMES = frozenset({"identifier", "simple_identifier", "variable_name", "instance_variable"})

def _key_name(node: Node | None) -> str:
    """The name a key or a member spells."""
    found = re.search(r"(\w+)[\"'`:\s]*$", _text(node))
    return "" if found is None else found.group(1)


def _keyed(entry: Node) -> tuple[Node | None, Node]:
    """``(key, value)`` of an entry of a map, an argument or an initializer."""
    held = _named(entry)
    if entry.type == "value_argument":
        label = entry.child_by_field_name("name")
        if label is None and len(held) > 1 and held[0].type in ("identifier", "value_argument_label"):
            label = held[0]
        return label, held[-1] if held else entry
    if entry.type == "argument" and len(held) > 1:
        return held[0], held[-1]
    # Kotlin: `"onDone" to show`.
    if entry.type == "infix_expression" and len(held) == 3 and _text(held[1]) == "to":
        return held[0], held[2]
    if entry.type in (
        "pair", "keyed_element", "keyword_argument", "named_argument", "array_element_initializer",
        "assignment_expression",
    ) and len(held) > 1:
        return held[0], held[-1]
    return None, entry


#: How deep one name may lead to the next.
_NESTED = 40


_LITERAL = r"(?:true|false|null|nil|None|True|False|-?\d+(?:\.\d+)?|\"[^\"\\$#]*\"|'[^'\\]*')"
#: A function without parameters whose body is one literal, in every spelling.
_SUPPLIER = re.compile(
    r"(?:\(\s*\)\s*(?:->|=>)?|->\s*(?:\(\s*\))?|lambda\s*:|fn\s*\(\s*\)\s*=>|func\s*\(\s*\)\s*[\w.]*"
    r"|function\s*\(\s*\))?\s*(?:\{\s*(?:(?:return\s+)?L\s*;?\s*)?\}|do\s+(?:L\s+)?end|\(?\s*L\s*\)?)".replace("L", _LITERAL)
)


def _supplier(node: Node) -> bool:
    """Whether a function is only a default: it takes nothing, and gives a literal or nothing."""
    return _SUPPLIER.fullmatch(_text(node).strip()) is not None


def _last(node: Node | None) -> list[Node]:
    held = _named(node)
    return [held[-1]] if held else []


def _gives(node: Node, language: str) -> list[Node] | None:
    """The values a form that chooses or wraps can give: a Kotlin block,
    ``when`` or ``try``, a Java ``switch``. None for anything else."""
    if language == "kt":
        if node.type == "block":
            return _last(node)
        if node.type == "when_expression":
            return [v for entry in _named(node) if entry.type == "when_entry" for v in _last(entry)]
        if node.type == "try_expression":
            blocks = [c for c in _named(node) if c.type == "block"]
            blocks += [b for c in _named(node) if c.type == "catch_block" for b in _named(c) if b.type == "block"]
            return blocks
    if language != "java" or node.type != "switch_expression":
        return None
    values, pending = [], []
    for case in _named(node.child_by_field_name("body")):
        held = _named(case)
        if case.type == "switch_rule" and held and held[-1].type == "expression_statement":
            values += _last(held[-1])
        else:
            pending.append(case)
    # A block or a `case x:` group gives what it yields.
    while pending:
        current = pending.pop()
        if current.type == "yield_statement":
            values += _last(current)
        elif current.type not in ("switch_expression", "lambda_expression", "class_body"):
            pending.extend(_named(current))
    return values


class _File:
    def __init__(self, root: Node, language: str) -> None:
        self.root, self.language, self.table = root, language, _LANGUAGES[language]
        self.declared = _declarations(root, language)
        self.found: dict[tuple, str] = {}
        self.asked: set[tuple] = set()
        self.changed, self.depth, self.cut = False, 0, False
        self.flag_key = ""

    @cached_property
    def go_index(self) -> dict[str, dict]:
        """What a Go file declares, by name: ``types``, ``functions``, and
        ``member_names`` that a method, interface method, struct field or
        function goes by."""
        index: dict[str, dict] = {"types": {}, "functions": {}, "member_names": {}, "locals": {}}
        for node in cross_file_keys.walk(self.root):
            if node.type in ("type_spec", "type_alias"):
                index["types"].setdefault(_text(node.child_by_field_name("name")), []).append(node)
            elif node.type == "function_declaration":
                index["functions"].setdefault(_text(node.child_by_field_name("name")), node)
            if node.type in (
                "method_declaration", "method_elem", "method_spec", "field_declaration", "function_declaration",
            ):
                for name in node.children_by_field_name("name"):
                    index["member_names"][_text(name)] = True
        return index

    @cached_property
    def types(self) -> dict[str, list[Node]]:
        """The types the file declares, by name."""
        found: dict[str, list[Node]] = {}
        for node in cross_file_keys.walk(self.root):
            if node.type in _TYPE_SCOPES:
                name = node.child_by_field_name("name") or next(
                    (c for c in node.named_children if "identifier" in c.type or c.type in ("name", "constant")), None
                )
                found.setdefault(_text(name), []).append(node)
        return found

    @cached_property
    def one_method(self) -> frozenset[str]:
        """The types the file declares with a single method to fill in."""
        found = set()
        for node in cross_file_keys.walk(self.root):
            if node.type not in ("interface_declaration", "class_declaration", "protocol_declaration"):
                continue
            if not re.search(r"\b(?:interface|protocol)\b", _text(node).split("{")[0]):
                continue
            methods = sum(
                each.type in ("method_declaration", "function_declaration", "protocol_function_declaration")
                for each in cross_file_keys.walk(node)
            )
            if methods == 1:
                found.add(_text(node.child_by_field_name("name") or _child(node, "identifier")))
        return frozenset(found)

    def bindings(self, name: str, at: Node | None) -> list[_Binding]:
        """The bindings of ``name`` seen from ``at``, the innermost ones; or,
        for a member (``at`` None), every one that is no function's local."""
        held = self.declared.get(name, [])
        if at is None:
            return [b for b in held if b.scope.type not in _FUNCTION_SCOPES]
        seen = [b for b in held if b.scope.start_byte <= at.start_byte < b.scope.end_byte]
        if not seen:
            return []
        inner = min(b.scope.end_byte - b.scope.start_byte for b in seen)
        return [b for b in seen if b.scope.end_byte - b.scope.start_byte == inner]

    def kind(self, node: Node) -> str:
        """Whether an argument is or holds a function the read's answer could be
        given to, is certainly none, or neither is known."""
        table, language = self.table, self.language
        kind = node.type
        if kind in table.functions:
            return PLAIN if _supplier(node) else FUNCTION
        if (gives := _gives(node, language)) is not None:
            return _worst(self.kind(c) for c in gives) if gives else UNKNOWN
        if kind in ("object_creation_expression", "object_literal", "anonymous_object_creation_expression"):
            return self._made(node)
        if kind == "composite_literal":
            typed = node.child_by_field_name("type")
            element = None if typed is None else typed.child_by_field_name("element")
            if _CALLBACK_TYPE.fullmatch(_last_name(typed)) or getattr(element, "type", "") == "function_type":
                return FUNCTION
            return self._built(_named(node.child_by_field_name("body")))
        if kind == "dictionary_literal":
            keys, values = node.children_by_field_name("key"), node.children_by_field_name("value")
            return _worst(self._member(k, v) for k, v in zip(keys, values))
        if kind in ("hash", "dictionary", "set_or_map_literal", "initializer_expression"):
            return _worst(self._member(*_keyed(e)) for e in _named(node))
        if kind.startswith(("binary", "elvis")) and len(held := _named(node)) == 2 and any(
            c.type in ("??", "?:", "||", "or") for c in node.children
        ):
            return _worst(self.kind(c) for c in held)
        if language == "kt" and len(held := _named(node)) == 3 and _text(held[1]) == "to":
            return self._member(held[0], held[2])
        if kind in table.plain:
            return PLAIN
        if language == "kt" and kind == "navigation_expression" and any(c.type == "::" for c in node.children):
            return FUNCTION
        if language == "swift":
            if _text(node).startswith("\\"):
                return FUNCTION
            if kind == "value_argument":
                value = node.child_by_field_name("value")
                if value is not None and value.is_named:
                    return self.kind(value)
                # `+` or `<` alone is an operator function.
                return FUNCTION if not node.named_child_count else UNKNOWN
            # `show(_:)` names a function without calling it.
            if kind == "call_expression" and "_:" in _text(node):
                return FUNCTION
        if language == "ruby":
            if kind == "block_argument":
                return FUNCTION
            if kind == "call" and _text(node.child_by_field_name("method")) in ("method", "lambda", "proc", "new"):
                method, receiver = _text(node.child_by_field_name("method")), _text(node.child_by_field_name("receiver"))
                if method != "new" or receiver == "Proc":
                    block = node.child_by_field_name("block")
                    return PLAIN if block is not None and _supplier(block) else FUNCTION
                if _CALLBACK_TYPE.fullmatch(receiver.split("::")[-1]):
                    return FUNCTION
                return self._built(_named(node.child_by_field_name("arguments")))
        if language == "php":
            if kind in ("string", "encapsed_string"):
                value = _text(node).strip("'\"")
                if any(b.written == "()" for b in self.declared.get(value, ())):
                    return FUNCTION
                # A string may name a function: `'strlen'`, `'Show::print'`.
                return UNKNOWN if re.fullmatch(r"\\?[A-Za-z_][\w\\]*(?:::\w+)?", value) else PLAIN
            if kind.endswith("call_expression"):
                arguments = node.child_by_field_name("arguments")
                if arguments is not None and _child(arguments, "variadic_placeholder") is not None:
                    return FUNCTION
            if kind == "array_creation_expression":
                items = _named(node)
                if len(items) == 2 and all(i.named_child_count == 1 for i in items):
                    target, method = items[0].named_children[0], items[1].named_children[0]
                    if (
                        method.type == "string" and target.type in ("variable_name", "class_constant_access_expression")
                        and (not _is_context(target) or _text(method).strip("'\"") in self.declared)
                    ):
                        return FUNCTION
                return _worst(self._member(*_keyed(i)) for i in items)
        if kind in table.holders or kind in ("array", "list", "tuple", "set", "list_literal", "array_initializer",
                                             "array_creation_expression", "implicit_array_creation_expression",
                                             "collection_expression", "array_literal"):
            if language == "dart" and any(c.type == "selector" for c in node.named_children):
                return self._dart_chain(node)
            held = [c for c in _named(node) if c.type not in ("label", "modifiers")]
            if kind in ("keyword_argument", "pair", "keyed_element", "named_argument", "array_element_initializer"):
                held = held[-1:]
            elif kind in ("argument", "value_argument", "cast_expression", "as_expression"):
                held = held[:1] if kind == "as_expression" else held[-1:]
            elif kind in ("conditional_expression", "ternary_expression", "if_expression", "conditional"):
                held = held[1:] if language != "python" else [held[0], held[-1]]
            return _worst(self.kind(c) for c in held)
        if language == "dart" and kind == "this":
            return UNKNOWN
        # Dart writes a chain flat: what it gives is its last link.
        if language == "dart" and kind == "selector":
            return UNKNOWN if _child(node, "argument_part") is not None else self.name(_last_name(node), None)
        if kind in table.calls:
            call = _call(node, language)
            if call is None:
                return UNKNOWN
            if call.name in ("partial", "partialmethod", "bind") or _CALLBACK_TYPE.fullmatch(call.name):
                return FUNCTION
            return self._built(call.arguments)
        if kind in table.members:
            return self.name(_last_name(node), None)
        if kind == "generic_name":
            # `Show<bool>` names `Show`.
            return self.name(_text(_named(node)[0]), node)
        if kind in ("identifier", "simple_identifier", "variable_name", "instance_variable", "constant"):
            return self.name(_text(node).lstrip("$@"), node)
        return UNKNOWN

    def _member(self, key: Node | None, value: Node) -> str:
        """What one member of a map or an object adds: a function counts where
        its name says it is called back."""
        found = self.kind(value)
        if key is None or found != FUNCTION or _CALLBACK_KEY.fullmatch(_key_name(key)):
            return found
        return UNKNOWN

    def _built(self, arguments: Iterable[Node]) -> str:
        """Something made from arguments, by a type that names no callback."""
        found = []
        for argument in arguments:
            key, value = _keyed(argument)
            each = self.kind(value)
            # A bare function given to build with is the thing's own business,
            # unless it is given under a callback's name.
            value = _value(value)
            bare = value.type in self.table.functions | self.table.members | _NAMES
            if each == FUNCTION and bare and not (
                key is not None and _CALLBACK_KEY.fullmatch(_key_name(key))
            ):
                each = UNKNOWN
            found.append(each)
        return FUNCTION if FUNCTION in found else UNKNOWN

    def _made(self, node: Node) -> str:
        """An object made in place, with or without a body of its own."""
        # PHP holds an anonymous class one node further in.
        node = _child(node, "anonymous_class") or node
        body = _child(node, "class_body") or _child(node, "declaration_list")
        if body is None and node.type == "object_literal":
            body = node
        head = _text(node) if body is None or body == node else _text(node)[: body.start_byte - node.start_byte]
        named = re.search(r"(?:new|object\s*:)\s*(?:[\w\\]+[.\\])*(\w+)", head)
        if named and (_CALLBACK_TYPE.fullmatch(named.group(1)) or named.group(1) in self.one_method):
            return FUNCTION
        if body is not None:
            for each in cross_file_keys.walk(body):
                if each.type in ("method_declaration", "function_declaration"):
                    name = each.child_by_field_name("name") or _child(each, "identifier")
                    if _CALLBACK_KEY.fullmatch(_text(name)):
                        return FUNCTION
                elif each.type == "property_declaration" and (variable := _child(each, "variable_declaration")):
                    after = [c for c in _named(each) if c.start_byte > variable.end_byte]
                    if after and self._member(_named(variable)[0], after[0]) == FUNCTION:
                        return FUNCTION
            return UNKNOWN
        found = []
        for each in _named(node):
            if each.type in ("argument_list", "arguments"):
                found.append(self._built(_named(each)))
            elif each.type == "initializer_expression":
                found.append(self.kind(each))
            elif node.type == "anonymous_object_creation_expression" and each.type not in ("identifier",):
                found.append(self.kind(each))
        if node.type == "anonymous_object_creation_expression":
            # `new { OnDone = f }` writes its members side by side.
            for key, value in re.findall(r"(\w+)\s*=\s*([^,{}]+(?:=>[^,{}]*(?:\{[^{}]*\})?)?)", _text(node)):
                if "=>" in value and _CALLBACK_KEY.fullmatch(key):
                    return FUNCTION
        return FUNCTION if FUNCTION in found else UNKNOWN

    def _dart_chain(self, node: Node) -> str:
        """An argument written as a chain: `this.show`, `make(f)`."""
        held = _named(node)
        calls = [c for c in held if c.type == "selector" and _child(c, "argument_part") is not None]
        if not calls:
            return self.name(_last_name(held[-1]), None)
        if _CALLBACK_TYPE.fullmatch(_last_name(calls[0].prev_named_sibling)):
            return FUNCTION
        return self._built(_named(_child(_child(calls[0], "argument_part"), "arguments")))

    def name(self, name: str, at: Node | None) -> str:
        """What the name holds, seen from ``at``; a member's when ``at`` is None.

        Names can be assigned from each other, so a question met again is given
        what the last round found, at first the least there is, and the rounds
        go on until none changes an answer."""
        # Kotlin's grammar reads these as names.
        if name in ("true", "false", "null"):
            return PLAIN
        bound = self.bindings(name, at)
        question = (name, at is None, tuple((b.scope.start_byte, b.scope.end_byte) for b in bound))
        if self.depth:
            return self._round(question, bound, at)
        while True:
            self.asked, self.changed = set(), False
            found = self._round(question, bound, at)
            if not self.changed:
                return found

    def _round(self, question: tuple, bound: list[_Binding], at: Node | None) -> str:
        before = self.found.get(question, PLAIN)
        if question in self.asked:
            return before
        if self.depth >= _NESTED:
            self.cut = True
            return FUNCTION
        self.asked.add(question)
        self.depth += 1
        try:
            kinds = []
            for each in bound:
                written = each.written.strip()
                if written == "()" or (written and self.table.function_types.fullmatch(written)):
                    kinds.append(FUNCTION)
                elif written and _PLAIN_TYPES.fullmatch(written):
                    kinds.append(PLAIN)
                elif each.value is not None:
                    kinds.append(self.kind(each.value))
                else:
                    kinds.append(UNKNOWN)
        finally:
            self.depth -= 1
        answer = _worst(kinds) if kinds else UNKNOWN
        # Another object may have a member of this name.
        answer = UNKNOWN if at is None and answer == PLAIN else answer
        answer = _worst((answer, before))
        if answer != before:
            self.changed, self.found[question] = True, answer
        return answer


def _worst(kinds: Iterable[str]) -> str:
    found = set(kinds)
    return FUNCTION if FUNCTION in found else UNKNOWN if UNKNOWN in found else PLAIN


# -- the read ------------------------------------------------------------------

_STRINGS = frozenset({
    "string_literal", "line_string_literal", "interpreted_string_literal", "raw_string_literal",
    "verbatim_string_literal", "string", "simple_symbol", "encapsed_string",
})


#: A literal that is its text: plain quotes around it, or a symbol. A prefixed,
#: joined, escaped, interpolated or `%q` literal settles nothing.
_PLAIN_LITERAL = re.compile(r"""'[^'\\$]*'|"[^"\\$#]*"|`[^`]*`|:\w+[?!]?""")


def _plain(node: Node) -> list[str]:
    written = _text(node)
    return [written.lstrip(":").strip("'\"`")] if _PLAIN_LITERAL.fullmatch(written) else []


def _strings(argument: Node, file: _File) -> list[str]:
    """The key an argument is, as a literal or through a constant this file
    declares; nothing for any other argument, whatever it contains. A scoped
    constant is its owner's: one whose owner the file does not declare under
    that very name (an import alias, a qualified name) settles nothing."""
    held = argument
    while held.type in ("argument", "value_argument", "keyword_argument", "named_argument") and _named(held):
        held = _named(held)[-1]
    if held.type in _STRINGS:
        return _plain(held)
    found: list[str] = []
    written = re.fullmatch(r"(?:([\w$]+)\s*(?:\.|::|->)\s*)?[$@]{0,2}(\w+)", _text(held))
    if written is None:
        return found
    owner, name = written.groups()
    if owner is None:
        bound = file.bindings(name, held)
    else:
        if owner.lstrip("$") in ("this", "self", "static"):
            types = [_scope(held, file.language, functions=False)]
        else:
            types = file.types.get(owner, [])
        bound = [b for b in file.declared.get(name, ()) if b.scope in types]
    return [
        key for b in bound if b.value is not None and b.value.type in _STRINGS for key in _plain(b.value)
    ]


def _value(argument: Node) -> Node:
    """What an argument passes, out of its wrapper."""
    while argument.type in (
        "argument", "value_argument", "keyword_argument", "named_argument", "literal_element",
    ) and _named(argument):
        argument = _named(argument)[-1]
    return argument


#: A name that says it is the evaluation context.
_CONTEXT = re.compile(r"(?i:user|ctx|context|attributes|evaluationcontext|evalcontext)|\w*(?:Context|Ctx|_context)")
#: The last word of a name that says it is the context.
_CONTEXT_WORDS = frozenset({
    "user", "ctx", "context", "attributes", "traits", "id", "request", "tenant", "account", "org", "organization",
    "customer", "team", "member", "project", "group", "groups", "workspace",
})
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
_BUILDS_CONTEXT = frozenset(
    "as build compute create derive evaluate extract fetch find from generate get load make new parse prepare read "
    "require resolve to use with".split()
)
#: Verbs that are nouns before an id (``postId``, ``buildId``).
_NOUNS = frozenset(
    "block build check log mark open order post process record report request select start store track".split()
)
#: A value named for what receives an answer.
_SINK = re.compile(_CALLBACK_KEY.pattern + r"|sink|\w*(?:Sink|_sink|_callback|_cb)")
#: Calls whose arguments are a map, side by side.
_MAP_OF = frozenset({"mapOf", "hashMapOf", "mutableMapOf", "linkedMapOf"})


def _names_context(name: str, called: bool = False) -> bool:
    words = [w.lower() for w in _WORDS.findall(name)]
    if words[-2:] == ["cancellation", "token"]:
        return True
    if not words or words[-1] not in _CONTEXT_WORDS or _CALLBACK_KEY.fullmatch(name) is not None:
        return False
    first = words[0]
    if len(words) == 1:
        return True
    if words[-1] == "id" and first in _NOUNS:
        return True
    if first in _BUILDS_CONTEXT:
        return called
    return first not in _VERBS and (first not in _NOUNS or first in ("request", "order"))


def _does(name: str) -> bool:
    """Whether a name starts with a verb (`notifyUser`, `set_context`)."""
    words = _WORDS.findall(name)
    return bool(words) and words[0].lower() in _VERBS


def _is_context(argument: Node, pattern: re.Pattern[str] | None = None) -> bool:
    """Whether an argument's own name, or what a call chain starts from or
    makes, says it is the context. ``pattern``: the names that can stand before
    the key, where an id may be the key itself."""
    if any(c.type == "selector" for c in _named(argument)):
        # Dart writes `User(id: id)` as a name and a call side by side.
        written = re.sub(r"^\w+\s*:\s*", "", _text(argument))
    else:
        written = _text(_value(argument))
    if written.startswith("&"):
        written = written[1:]
    # The names of a chain, without what each call is handed.
    bare = written
    while (shorter := re.sub(r"\([^()]*\)|\{[^{}]*\}|\[[^\[\]]*\]", "\x00", bare)) != bare:
        bare = shorter
    bare = re.sub(r"\s+", "", bare.removeprefix("new ").strip())
    if not re.fullmatch(r"[\w$@.?!:>\\\x00-]+", bare):
        return False
    names = re.findall(r"[A-Za-z_]\w*", bare)
    if not names:
        return False

    def says(name: str, called: bool) -> bool:
        if pattern is not None:
            return pattern.fullmatch(name) is not None and not _does(name)
        return _names_context(name, called)

    if "\x00" not in bare:
        return names[0] == "CancellationToken" or says(names[-1], False)
    last = [n for n in names if n not in ("build", "builder", "create", "of", "new", "Build", "Create", "New")]
    return any(says(n, True) for n in (names[0], *last[-1:]))


#: A number, a boolean or nothing: not a key.
_NO_KEY = re.compile(r"true|false|True|False|null|nil|None|-?\d+(?:\.\d+)?")
#: Languages whose flag reads take the key first. Go and Python have accessors
#: that take it later.
_KEY_FIRST = frozenset({"kt", "java", "swift", "ruby", "php", "dart", "csharp"})


def _could_be_key(argument: Node, file: _File) -> bool:
    value = _value(argument)
    return not (
        _NO_KEY.fullmatch(_text(value)) or value.type in file.table.functions
        or file.kind(argument) == FUNCTION or _is_data(argument, file)
        or value.type in ("object_creation_expression", "composite_literal")
    )


def _may_read(call: _Call, file: _File, flag_key: str) -> bool:
    """Whether the call may read ``flag_key``: no only where every argument that
    could be the key is settled, and none is this one."""
    arguments = call.arguments[:1] if file.language in _KEY_FIRST else call.arguments
    settled = False
    for argument in arguments:
        keys = _strings(argument, file)
        if flag_key in keys:
            return True
        if keys:
            settled = True
        elif _could_be_key(argument, file):
            return True
    return not settled


_WRAPPERS = frozenset({
    "parenthesized_expression", "await_expression", "await", "try_expression", "expression_list",
})

#: Where the last statement of a body may be the body's value.
_GIVES_LAST = frozenset({"kt", "swift", "ruby"})

_BODIES_OF_STATEMENTS = frozenset({
    "block", "statements", "body_statement", "block_body", "then", "program", "source_file", "lambda_literal",
})


def _followed(node: Node) -> bool:
    """Whether a statement comes after ``node`` in its body."""
    after = node.next_named_sibling
    while after is not None and "comment" in after.type:
        after = after.next_named_sibling
    return after is not None and after.type not in ("else", "elsif", "rescue", "ensure")


#: A function written in place, whose last statement may be what it gives.
_LAMBDAS = frozenset({
    "lambda", "lambda_expression", "lambda_literal", "anonymous_function", "anonymous_function_creation_expression",
    "anonymous_method_expression", "arrow_function", "func_literal", "function_expression", "do_block",
})


def _ends_a_lambda(statement: Node) -> bool:
    body = statement.parent
    if _followed(statement) or body is None:
        return False
    if body.type == "statement_list":
        body = body.parent
    outer = body.parent
    while outer is not None and outer.type == "function_expression_body":
        outer = outer.parent
    return outer is not None and outer.type in _LAMBDAS


def _dropped(call: _Call, language: str, source: bytes) -> bool:
    """Whether the call's value is certainly left behind: the positions are
    listed, and anywhere else it counts as used."""
    node = call.node
    if language == "dart":
        # The chain is flat among its siblings: the statement is their parent.
        held = node.parent
        if node.next_named_sibling is not None or _dart_head(node) != _named(held)[0]:
            return False
        while held.type in ("await_expression", "unary_expression"):
            held = held.parent
        return held.type == "expression_statement" and not _ends_a_lambda(held)
    while node.parent is not None and node.parent.type in _WRAPPERS:
        node = node.parent
    parent = node.parent
    if parent is None:
        return False
    if language == "go":
        if parent.type in ("go_statement", "defer_statement"):
            return True
        if parent.type == "assignment_statement" and _text(parent.child_by_field_name("left")) == "_":
            return True
    if parent.parent is not None and parent.parent.type == "switch_rule":
        # Java: `case A -> read;` is the value of a switch that gives one.
        choice = parent.parent.parent.parent
        if choice.parent.type not in ("block", "expression_statement"):
            return False
    if language not in _GIVES_LAST:
        return parent.type == "expression_statement" and not _ends_a_lambda(parent)
    if language == "ruby" and parent.type.endswith("_modifier"):
        return node == parent.child_by_field_name("body") and _followed(parent)
    if language == "kt" and parent.type in ("if_expression", "when_entry"):
        # A branch written without braces.
        if node == parent.child_by_field_name("condition") or (
            parent.type == "when_entry" and node != _named(parent)[-1]
        ):
            return False
        choice = parent.parent if parent.type == "when_entry" else parent
        while choice.parent is not None and choice.parent.type == "if_expression":
            choice = choice.parent
        held = choice.parent
        if held is None or held.type not in _BODIES_OF_STATEMENTS:
            return False
        return _followed(choice) or not (held.type == "lambda_literal" or _ends_a_lambda(choice))
    return parent.type in _BODIES_OF_STATEMENTS and _followed(node)


#: Types of a flag SDK's client, whose second argument is the context.
_CLIENTS = re.compile(r"\b(?:I?Featureflip|I?L[Dd]|I?Unleash)Client\b|\bIUnleash\b|\bUnleash::Client\b")


def _context_slot(call: _Call, file: _File, source: bytes, argument: Node) -> bool:
    """Whether the file proves the call is on an SDK client, and the argument
    is not named for something done."""
    if _does(_last_name(_value(argument))):
        return False
    written = source[call.start : call.end].decode("utf-8", "replace")
    held = re.search(rf"([\w$@]+)(?:\(\))?\s*(?:\?\.|\.|->|&\.)\s*{re.escape(call.name)}", written)
    return held is not None and any(
        _CLIENTS.search(bound.written) or (bound.value is not None and _CLIENTS.search(_text(bound.value)))
        for bound in file.declared.get(held.group(1).lstrip("$@"), ())
    )


def _unleash(call: _Call, file: _File, text: str) -> bool:
    """Whether the file proves the read is an Unleash client's."""
    language, node = file.language, call.node
    if language in ("java", "kt"):
        if not re.search(r"^import\s+(?:io\.getunleash|no\.finn\.unleash)\b", text, re.MULTILINE):
            return False
        if language == "java":
            held = node.child_by_field_name("object")
        else:
            held = next(iter(_named(node)), None)
            while held is not None and held.type == "call_expression":
                held = next(iter(_named(held)), None)
            held = next(iter(_named(held)), None) if held is not None else None
        name = _last_name(held) if held is not None else ""
        return any(
            re.fullmatch(r"(?:Default)?Unleash\??", bound.written) or (
                bound.value is not None and _text(bound.value).startswith(("new DefaultUnleash", "DefaultUnleash("))
            )
            for bound in file.declared.get(name, ())
        )
    if language in ("python", "ruby"):
        held = node.child_by_field_name("receiver") or node.child_by_field_name("function")
        if language == "python":
            held = None if held is None else held.child_by_field_name("object")
        made = r"UnleashClient\(" if language == "python" else r"Unleash::Client\.new\b"
        return any(
            bound.written == "UnleashClient" or (bound.value is not None and re.match(made, _text(bound.value)))
            for bound in file.declared.get(_last_name(held).lstrip("@$"), ())
        )
    return False


def _written_into(argument: Node, file: _File) -> bool:
    """Whether the read can answer by writing into the argument: C#'s `out` and
    `ref`, Go's pointer to a variable and its channels."""
    if file.language == "csharp":
        return any(c.type in ("out", "ref") or _text(c) in ("out", "ref") for c in argument.children)
    if file.language != "go":
        return False
    written = _text(argument)
    if re.fullmatch(r"&[A-Za-z_][\w.]*", written):
        return not _is_context(argument)
    return any(
        b.written.startswith("chan") or (b.value is not None and _text(b.value).startswith("make(chan"))
        for b in file.declared.get(written, ())
    )


def _is_data(argument: Node, file: _File) -> bool:
    """A map with keys, none a callback's and no value a function; so is a list
    of keyword arguments in Ruby."""
    value = _value(argument)
    if file.language == "php" and value.type == "array_creation_expression":
        # `[$id, 'eu']`: a context and words.
        items = [_named(i)[-1] for i in _named(value) if _named(i)]
        if len(items) > 1 and _is_context(items[0]) and all(
            i.type in ("string", "integer") and _text(i).strip("'\"") not in file.declared for i in items[1:]
        ):
            return True
    if value.type in ("hash", "dictionary", "set_or_map_literal", "dictionary_literal", "array_creation_expression",
                      "composite_literal", "pair"):
        keyed = value.type == "pair" or re.search(r":|=>", _text(value)) is not None
    else:
        found = _call(value, file.language) if value.type in file.table.calls else None
        keyed = found is not None and (found.name in _MAP_OF or _text(value).startswith("Map.of("))
    if not keyed:
        return False
    entries = [_keyed(n) for n in cross_file_keys.walk(value)]
    # Swift writes the keys and values side by side.
    entries += zip(value.children_by_field_name("key"), value.children_by_field_name("value"))
    for key, held in entries:
        held = _value(held)
        # A bare name that says it is a callback, and that nothing shows to be data.
        if key is not None and held.type in _NAMES and _SINK.fullmatch(_text(held).lstrip("$@")):
            if file.kind(held) != PLAIN:
                return False
    return not any(
        _CALLBACK_KEY.fullmatch(_key_name(_keyed(n)[0])) if _keyed(n)[0] is not None else
        n.type in file.table.functions
        for n in cross_file_keys.walk(value)
    ) and not any(n.type in file.table.functions for n in cross_file_keys.walk(value))


#: Go's predeclared types that hold no function: not ``any``, which holds one.
_GO_BUILTINS = frozenset({
    "bool", "byte", "rune", "string", "error", "int", "int8", "int16", "int32", "int64", "uint", "uint8", "uint16",
    "uint32", "uint64", "uintptr", "float32", "float64", "complex64", "complex128",
})


def _go_scalar(node: Node, file: _File, generic: frozenset[str]) -> bool:
    """A predeclared type that holds no function, or ``context.Context``."""
    if node.type == "qualified_type":
        return _text(node) == "context.Context"
    name = _text(node)
    return (
        node.type == "type_identifier" and name in _GO_BUILTINS
        and name not in generic and name not in file.go_index["types"]
    )


def _go_shared_element(node: Node | None, file: _File, generic: frozenset[str]) -> bool:
    """A scalar the callee cannot write the answer into through the caller's
    slice, map or variadic."""
    return node is not None and _go_scalar(node, file, generic) and _text(node) != "bool"


def _go_parameter_type(node: Node, file: _File, generic: frozenset[str]) -> bool:
    """A scalar, an array of them, or a slice or map of them that the answer
    cannot be written into."""
    if node.type == "slice_type":
        return _go_shared_element(node.child_by_field_name("element"), file, generic)
    if node.type == "array_type":
        element = node.child_by_field_name("element")
        return element is not None and _go_scalar(element, file, generic)
    if node.type == "map_type":
        key = node.child_by_field_name("key")
        return (
            key is not None and _go_scalar(key, file, generic)
            and _go_shared_element(node.child_by_field_name("value"), file, generic)
        )
    return _go_scalar(node, file, generic)


def _go_is_function_type(node: Node | None, file: _File) -> bool:
    """A func type, written out or through the names the file declares."""
    seen: set[str] = set()
    while node is not None and node.type == "type_identifier" and _text(node) not in seen:
        seen.add(_text(node))
        declared = file.go_index["types"].get(_text(node))
        node = declared[0].child_by_field_name("type") if declared else None
    return node is not None and node.type == "function_type"


_GO_LITERALS = frozenset({
    "interpreted_string_literal", "raw_string_literal", "int_literal", "float_literal", "rune_literal",
    "true", "false", "nil",
})


def _go_only_read(first: Node, body: Node) -> bool:
    """Whether what ``first`` keeps is only returned or tested afterwards: it may
    lead back to what gave it, so nothing may call it, write to it or pass it on."""
    if first.type == "return_statement":
        return True
    held = first.child_by_field_name("left") or _named(first)[0]
    if first.type == "var_declaration":
        kept = {_text(n) for n in held.children_by_field_name("name")}
    else:
        kept = {_text(n) for n in _named(held)}
    for node in cross_file_keys.walk(body):
        if node.type != "identifier" or _text(node) not in kept or node.end_byte <= first.end_byte:
            continue
        child, parent = node, node.parent
        while parent is not None and (
            parent.type in ("binary_expression", "parenthesized_expression", "expression_list")
            or parent.type == "unary_expression" and _text(parent).startswith("!")
        ):
            child, parent = parent, parent.parent
        if parent is None or not (
            parent.type == "return_statement"
            or parent.type == "if_statement" and parent.child_by_field_name("condition") == child
        ):
            return False
    return True


def _go_only_asks(function: Node, call: _Call, file: _File, index: int) -> bool:
    """Whether the accessor's body uses the parameter at ``index`` only as what
    it asks for the value: named once, as the receiver of the one call its
    first statement returns or keeps, with the key among that call's arguments.
    Nothing before that call returns can hand the answer to the parameter; after
    it, what was kept is only returned or tested, and the method asked is not one
    the file declares, which could hand the answer over itself."""
    names: list[str] = []
    for parameter in _named(function.child_by_field_name("parameters")):
        declared = parameter.children_by_field_name("name")
        if index < len(names) + max(len(declared), 1) and index >= len(names):
            if parameter.type != "parameter_declaration" or not declared or _go_is_function_type(
                parameter.child_by_field_name("type"), file
            ):
                return False
        names.extend([_text(n) for n in declared] or [""])
    body = function.child_by_field_name("body")
    if index >= len(names) or body is None:
        return False
    name = names[index]
    keys = {
        names[at] for at, argument in enumerate(call.arguments[: len(names)])
        if file.flag_key in _strings(argument, file)
    }
    statements = [c for c in _named(body) if c.type != "comment"]
    if statements and statements[0].type == "statement_list":
        statements = [c for c in _named(statements[0]) if c.type != "comment"]
    if not statements:
        return False
    first = statements[0]
    if first.type == "return_statement":
        given = _named(first)
    elif first.type == "short_var_declaration":
        given = (first.child_by_field_name("right"),)
    elif first.type == "var_declaration" and len(specs := _named(first)) == 1:
        given = (specs[0].child_by_field_name("value"),)
    else:
        return False
    if len(given) == 1 and given[0] is not None and given[0].type == "expression_list":
        given = _named(given[0])
    if len(given) != 1 or given[0] is None or given[0].type != "call_expression":
        return False
    asked = given[0].child_by_field_name("function")
    if asked is None or asked.type != "selector_expression":
        return False
    if any(
        n.type == "method_declaration" and _text(n.child_by_field_name("name")) == _text(asked.child_by_field_name("field"))
        for n in cross_file_keys.walk(file.root)
    ):
        return False
    if not _go_only_read(first, body):
        return False
    receiver = asked.child_by_field_name("operand")
    arguments = [c for c in _named(given[0].child_by_field_name("arguments")) if c.type != "comment"]
    uses = [
        n for n in cross_file_keys.walk(body) if n.type.endswith("identifier") and _text(n) == name
    ]
    return (
        receiver is not None and receiver.type == "identifier" and len(uses) == 1 and uses[0].id == receiver.id
        and all(
            a.type in _GO_LITERALS or (a.type == "identifier" and _text(a) in names) for a in arguments
        )
        and any(a.type == "identifier" and _text(a) in keys for a in arguments)
    )


def _go_generic(function: Node) -> frozenset[str]:
    held = function.child_by_field_name("type_parameters")
    return frozenset(
        _text(name) for each in _named(held) for name in each.children_by_field_name("name")
    )


def _go_local(name: str, call: _Call, file: _File) -> bool:
    """Whether ``name`` is a variable or parameter where the call stands."""
    # `()` is the file's own function declaration.
    if any(bound.written != "()" for bound in file.bindings(name, call.node)):
        return True
    held = call.node
    while held.parent is not None and held.parent.parent is not None:
        held = held.parent
    locals_ = file.go_index["locals"]
    if held.id not in locals_:
        found: set[str] = set()
        for node in cross_file_keys.walk(held):
            if node.type in ("parameter_declaration", "variadic_parameter_declaration", "var_spec", "const_spec"):
                names = node.children_by_field_name("name")
            elif node.type in ("short_var_declaration", "range_clause", "receive_statement"):
                names = _named(node.child_by_field_name("left"))
            elif node.type == "type_switch_statement":
                names = _named(node.child_by_field_name("alias"))
            else:
                continue
            found.update(_text(n) for n in names)
        locals_[held.id] = found
    return name in locals_[held.id]


def _go_function(name: str, call: _Call, file: _File) -> Node | None:
    """The function the file declares as ``name``, methods aside, where no
    variable of that name hides it at the call."""
    node = file.go_index["functions"].get(name)
    return None if node is None or _go_local(name, call, file) else node


def _go_takes_no_function(call: _Call, file: _File, index: int, typed: frozenset[str]) -> bool:
    """Whether Go says the argument at ``index`` is no function to call back: by
    the type of what the function it calls gives back, by the type or the one use
    of the parameter of the read the file declares, or because the call is an SDK's typed read, none of which calls
    back."""
    value = _value(call.arguments[index])
    if value.type == "call_expression":
        called = value.child_by_field_name("function")
        if called is not None and called.type == "identifier" and (
            made := _go_function(_text(called), call, file)
        ):
            result = made.child_by_field_name("result")
            if result is not None and _go_scalar(result, file, _go_generic(made)):
                return True
    callee = call.node.child_by_field_name("function")
    if callee is not None and callee.type == "identifier" and (node := _go_function(call.name, call, file)):
        if _go_only_asks(node, call, file, index):
            return True
        position = 0
        for parameter in _named(node.child_by_field_name("parameters")):
            names = len(parameter.children_by_field_name("name")) or 1
            if index < position + names or parameter.type == "variadic_parameter_declaration":
                kind = parameter.child_by_field_name("type")
                # A variadic's type is its element's.
                each = _go_shared_element if parameter.type == "variadic_parameter_declaration" else _go_parameter_type
                return kind is not None and each(kind, file, _go_generic(node))
            position += names
        return False
    return call.name in typed and call.name not in file.go_index["member_names"]


def _declared_free(argument: Node, file: _File) -> bool:
    """Whether the argument is a call to a name the customer listed in
    ``side-effect-free-calls``."""
    value = _value(argument)
    if file.language == "dart":
        found = next((_dart_call(c) for c in reversed(_named(argument)) if c.type == "selector"), None)
    else:
        found = _call(value, file.language) if value.type in file.table.calls else None
    return found is not None and found.name in inert_calls.declared()


def _handed(call: _Call, file: _File, text: str, typed: frozenset[str] = frozenset()) -> str | None:
    """What makes the call one that may answer through an argument, or None."""
    trailing = call.trailing
    # Kotlin's is written as `true { false }` when it is folded.
    if file.language != "kt":
        trailing = tuple(t for t in trailing if not _supplier(t))
    if trailing:
        if file.language == "ruby" and call.name == "is_enabled?" and _unleash(call, file, text):
            return None
        return "a function"
    source = text.encode("utf-8")
    dropped = _dropped(call, file.language, source)
    for index, argument in enumerate(call.arguments):
        if _written_into(argument, file):
            return "a variable it writes into"
        file.cut = False
        kind = file.kind(argument)
        if file.cut:
            return "an argument that takes too many steps to follow and may be a function"
        if kind == PLAIN:
            continue
        if file.language == "go" and re.match(r"unleash\.WithFallback\(", _text(argument)) and re.search(
            r'"github\.com/(?:Unleash|unleash)/unleash-(?:client-go|go-sdk)(?:/v\d+)?"', text
        ) and kind != FUNCTION:
            continue
        # A name first is the key's own constant, unless Go or Python read the
        # key from a later argument.
        if index == 0 and kind == UNKNOWN and not (
            file.language in ("go", "python") and any(file.flag_key in _strings(a, file) for a in call.arguments[1:])
        ):
            continue
        if kind == FUNCTION:
            if index and call.name in ("isEnabled", "is_enabled", "is_enabled?") and _unleash(call, file, text):
                continue
            if file.language == "go" and re.match(r"unleash\.WithFallbackFunc\(", _text(argument)) and re.search(
                r'"github\.com/(?:Unleash|unleash)/unleash-(?:client-go|go-sdk)(?:/v\d+)?"', text
            ):
                continue
            return "a function"
        if dropped and not (
            _is_context(argument) or _is_data(argument, file) or (index == 1 and _context_slot(call, file, source, argument))
            or _declared_free(argument, file)
        ):
            if file.language == "go" and _go_takes_no_function(call, file, index, typed):
                continue
            return "an argument that may be a function, and drops the read's value"
    return None


# -- which reads the run removed -------------------------------------------------


def _leaves(root: Node) -> list[Node]:
    found, pending = [], [root]
    while pending:
        node = pending.pop()
        if node.child_count and node.type not in _STRINGS:
            pending.extend(reversed(node.children))
        elif "comment" not in node.type and node.end_byte > node.start_byte:
            found.append(node)
    return found


def _lines(source: str) -> list[bytes]:
    """The lines of the whole file: a tree's own text starts at its first token."""
    return [line.strip() for line in source.encode("utf-8").split(b"\n")]


def _rows(leaves: list[Node]) -> dict[int, list[int]]:
    found: dict[int, list[int]] = {}
    for index, leaf in enumerate(leaves):
        found.setdefault(leaf.start_point[0], []).append(index)
    return found


#: Tokens old times new above which a replaced stretch is aligned by bits.
_LONG = 250_000


def _common(old: list[bytes], new: list[bytes]) -> Iterator[tuple[int, int]]:
    """The index pairs of a longest common subsequence, by bit-parallel rows:
    each row is one integer as wide as ``old``."""
    where: dict[bytes, int] = {}
    for i, token in enumerate(old):
        where[token] = where.get(token, 0) | (1 << i)
    full = (1 << len(old)) - 1
    rows = [full]
    for token in new:
        row = rows[-1]
        held = row & where.get(token, 0)
        rows.append(((row + held) | (row - held)) & full)
    i, j = len(old), len(new)
    while i and j:
        if rows[j] >> (i - 1) & 1:
            i -= 1
            continue
        j -= 1
        if j and not rows[j] >> (i - 1) & 1:
            continue
        i -= 1
        yield i, j


def _opcodes(old: list[bytes], new: list[bytes]) -> Iterable[tuple[str, int, int, int, int]]:
    """``SequenceMatcher``'s opcodes over the lines. A long file is aligned by
    bits instead: many like lines make difflib cubic."""
    if len(old) * len(new) <= _LONG:
        return SequenceMatcher(None, old, new, autojunk=False).get_opcodes()
    found, a, c = [], 0, 0
    for i, j in [*reversed(list(_common(old, new))), (len(old), len(new))]:
        if i > a or j > c:
            found.append(("replace", a, i, c, j))
        if i < len(old):
            found.append(("equal", i, i + 1, j, j + 1))
        a, c = i + 1, j + 1
    return found


class _Result:
    """Where each token of the original stands in the rewrite, if it does.

    Lines are aligned first, and tokens only within the lines that changed, so
    a read that went is not matched to one spelled alike somewhere else."""

    def __init__(self, before: str, after: str, language: str) -> None:
        self.before = _leaves(syntax._parse(before, language))
        self.starts = [leaf.start_byte for leaf in self.before]
        self.after = syntax._parse(after, language)
        self.other = other = _leaves(self.after)
        old_lines, new_lines = _lines(before), _lines(after)
        old_rows, new_rows = _rows(self.before), _rows(other)
        self.at: dict[int, int] = {}
        for tag, a, b, c, d in _opcodes(old_lines, new_lines):
            old = [i for row in range(a, b) for i in old_rows.get(row, ())]
            new = [i for row in range(c, d) for i in new_rows.get(row, ())]
            if tag == "equal":
                self.at.update(zip(old, new))
            elif tag == "replace" and len(old) * len(new) > _LONG:
                pairs = _common([self.before[i].text for i in old], [other[i].text for i in new])
                self.at.update((old[i], new[j]) for i, j in pairs)
            elif tag == "replace":
                matcher = SequenceMatcher(
                    None, [self.before[i].text for i in old], [other[i].text for i in new], autojunk=False
                )
                for block in matcher.get_matching_blocks():
                    self.at.update((old[block.a + i], new[block.b + i]) for i in range(block.size))

    def keeps(self, call: _Call, wanted: frozenset[str]) -> bool:
        """Whether the call's own tokens all stand in the result, together. The
        functions it is handed are left out: a fold inside one changes the
        function, not which call this is."""
        inside = [(n.start_byte, n.end_byte) for n in (*call.trailing, *call.arguments) if n.type in _BODIES]
        # An argument that itself reads a flag may have folded.
        inside += [
            (n.start_byte, n.end_byte) for n in call.arguments
            if any(re.search(rf"(?<![\w]){re.escape(name)}\s*[(<]", _text(n)) for name in wanted)
        ]
        tokens = [
            i for i in range(bisect_left(self.starts, call.start), bisect_left(self.starts, call.end))
            if self.before[i].end_byte <= call.end
            and not any(a <= self.before[i].start_byte < b for a, b in inside)
        ]
        if not all(i in self.at for i in tokens):
            return False
        return all(
            self.at[j] - self.at[i] == 1 if j == i + 1 else self.at[j] > self.at[i]
            for i, j in zip(tokens, tokens[1:])
        )

    def counterpart(self, choice: Node) -> Node | None:
        """The choice in the result that ``choice``'s ``if`` or ``?`` became."""
        word = next((c for c in choice.children if c.type in ("if", "?")), choice)
        at = self.at.get(bisect_left(self.starts, word.start_byte))
        held = None if at is None else self.other[at]
        while held is not None and held.type != choice.type:
            held = held.parent
        return held


_BODIES = frozenset().union(*(t.functions for t in _LANGUAGES.values()))


# -- reads that would never have run ----------------------------------------------


#: The choices whose arms are read, per language. Anything else is never dead:
#: `unless`, `when`, `guard`, Dart's ternary and collection-`if`.
_CHOICES = {
    "java": ("if_statement", "ternary_expression"),
    "csharp": ("if_statement", "conditional_expression"),
    "go": ("if_statement",),
    "ruby": ("if", "conditional"),
    "php": ("if_statement", "conditional_expression"),
    "python": ("if_statement", "conditional_expression"),
    "swift": ("if_statement", "ternary_expression"),
    "kt": ("if_expression",),
    "dart": ("if_statement",),
}


def _plain_if(node: Node, language: str) -> tuple[str, Node, None] | None:
    """An ``if`` statement that is its condition and its body and nothing else:
    no ``else``, no comment between them, no Go init statement, one condition."""
    if node.type != ("if" if language == "ruby" else "if_expression" if language == "kt" else "if_statement"):
        return None
    if any(c.type == "else" for c in node.children) or node.children_by_field_name("alternative"):
        return None
    named = node.named_children
    if any("comment" in c.type for c in named):
        return None
    if language == "dart":
        # The condition has no node: it is flat, between `if` and the body.
        body = node.children_by_field_name("consequence")
        if len(body) != 1 or named[-1] != body[0]:
            return None
        head = node.text[: body[0].start_byte - node.start_byte].decode("utf-8", "replace")
        return re.sub(r"^\s*if\b", "", head).strip(), body[0], None
    condition = node.children_by_field_name("condition")
    if len(condition) != 1 or len(named) != 2 or named[0] != condition[0]:
        return None
    return _text(named[0]).strip(), named[1], None


def _choice(node: Node, language: str) -> tuple[str, Node, Node | None] | None:
    """``(condition, consequence, alternative)`` where the grammar gives exactly
    one of each, as three different nodes; no alternative for a plain ``if``."""
    if node.type not in _CHOICES[language]:
        return None
    if (plain := _plain_if(node, language)) is not None:
        return plain
    named = [c for c in _named(node) if "comment" not in c.type]
    only = node.children_by_field_name
    condition = only("condition")
    if language == "python" and node.type == "conditional_expression":
        # `a if c else b`: no fields, and the condition stands in the middle.
        if len(named) != 3:
            return None
        arms, condition = ([named[0]], [named[2]]), [named[1]]
    elif language in ("kt", "swift") and node.type != "ternary_expression":
        # The arms stand either side of `else`, in no field.
        other = next((c for c in node.children if c.type == "else"), None)
        if other is None or len(condition) != 1:
            return None
        arms = (
            [c for c in named if condition[0].end_byte <= c.start_byte and c.end_byte <= other.start_byte
             and c != other],
            [c for c in named if c.start_byte >= other.end_byte],
        )
    elif language == "swift":
        arms = only("if_true"), only("if_false")
    else:
        body = "body" if language == "php" else "consequence"
        arms = only(body), only("alternative")
    if len(arms[0]) != 1 or len(arms[1]) != 1:
        return None
    consequence, alternative = arms[0][0], arms[1][0]
    if language == "dart":
        # The condition has no node of its own.
        head = node.text[: consequence.start_byte - node.start_byte].decode("utf-8", "replace")
        written = re.sub(r"^\s*if\b", "", head).strip()
    elif len(condition) == 1 and condition[0] not in (consequence, alternative):
        written = _text(condition[0]).strip()
    else:
        return None
    return None if consequence == alternative else (written, consequence, alternative)


def _dead(call: _Call, language: str, reading: list[_Call], text: Callable[[_Call], str], treatment: bool,
          gone: Callable[[_Call, Node], bool]) -> bool:
    """Whether the call stands in the arm the flag's value kills, of a choice
    whose whole condition is one of ``reading`` (calls with this flag's key, as
    written) or its negation, where the run removed that condition."""
    node = call.node
    while (parent := node.parent) is not None:
        if (choice := _choice(parent, language)) is not None:
            written, consequence, alternative = choice
            negated = False
            while True:
                if written.startswith("(") and written.endswith(")"):
                    written = written[1:-1].strip()
                elif written.startswith(("!", "not ")):
                    negated, written = not negated, written[1 if written[0] == "!" else 4 :].strip()
                else:
                    break
            written = "".join(written.removeprefix("await ").split())
            # The condition stands before its consequence; between the arms in
            # `a if c else b`.
            low, high = parent.start_byte, consequence.start_byte
            if language == "python" and parent.type == "conditional_expression":
                low, high = consequence.end_byte, alternative.start_byte
            condition = None
            for index in range(bisect_left(reading, low, key=lambda c: c.start), len(reading)):
                if reading[index].start >= high:
                    break
                if text(reading[index]) == written:
                    condition = reading[index]
                    break
            if condition is not None and node == (alternative if treatment != negated else consequence):
                if gone(condition, parent):
                    return True
        node = parent
    return False


def _deleted(call: _Call, after: str) -> bool:
    """Whether the call stood in a function the run deleted whole (a test)."""
    node = call.node
    while (parent := node.parent) is not None:
        name = parent.child_by_field_name("name")
        if name is not None and re.fullmatch(r"(?:\w+_)?(?:function|method)(?:_declaration|_definition)?", parent.type):
            if not re.search(rf"(?<![\w$]){re.escape(_text(name))}(?![\w$])", after):
                return True
        node = parent
    return False


def removed(
    before: str, after: str, language: str, flag_key: str, treatment: bool, wanted: frozenset[str],
    worth: Callable[[_Call, _File], object],
) -> Iterator[tuple[_Call, object]]:
    """``(call, worth(call, file))`` for each read of ``flag_key`` through one of
    ``wanted`` that the run removed, though it ran, and that ``worth`` takes.
    ``worth`` is asked first: it is the cheaper question."""
    if before == after or not any(name in before for name in wanted):
        return
    root = syntax._parse(before, language)
    file = None
    result = None
    reading = None
    source = before.encode("utf-8")

    def text(c: _Call) -> str:
        # Kotlin reads `!a.b()` as a call on `!a`.
        return "".join(source[c.start : c.end].decode("utf-8", "replace").split()).lstrip("!")

    squashed = "".join(after.split())
    left = None

    def keyed(c: _Call, held: _File) -> bool:
        """Whether the call has this key where a key stands: first in the seven
        languages that take it there, any direct argument in Go and Python."""
        arguments = c.arguments[:1] if held.language in _KEY_FIRST else c.arguments
        return any(flag_key in _strings(a, held) for a in arguments)

    def gone(condition: _Call, choice: Node) -> bool:
        """Whether the run removed the read an arm was decided by. A like one
        left anywhere leaves it undecided: the two may be paired wrongly."""
        nonlocal result, left
        result = result or _Result(before, after, language)
        if result.keeps(condition, wanted) or text(condition) in squashed:
            return False
        if language in _KEY_FIRST or (there := result.counterpart(choice)) is None:
            return True
        # A later key slot: the condition may only have been rewritten, as
        # when a local it is handed is inlined.
        left = left or _File(result.after, language)
        return not any(c.name == condition.name and keyed(c, left) for c in _calls(there, language))

    for call in _calls(root, language):
        if call.name not in wanted:
            continue
        file = file or _File(root, language)
        file.flag_key = flag_key
        if not _may_read(call, file, flag_key):
            continue
        found = worth(call, file)
        if not found or _deleted(call, after):
            continue
        if reading is None:
            reading = sorted(
                (c for c in _calls(root, language) if c.name in wanted and keyed(c, file)), key=lambda c: c.start
            )
        if _dead(call, language, reading, text, treatment, gone):
            continue
        result = result or _Result(before, after, language)
        if not result.keeps(call, wanted):
            yield call, found


def place(call: _Call, source: bytes) -> str:
    """``line N (`...`)``: where a read stands, as a refusal names it."""
    line = source.count(b"\n", 0, call.start) + 1
    shown = " ".join(source[call.start:call.end].decode("utf-8", "replace").split())
    shown = shown if len(shown) <= 100 else shown[:97] + "..."
    return f"line {line} (`{shown}`)"


def reason(
    before: str, after: str, language: str, flag_key: str, treatment: bool, names: Iterable[str],
    typed: frozenset[str] = frozenset(),
) -> str | None:
    """Why the rewrite from ``before`` to ``after`` refuses: a read through one
    of ``names`` that is gone and was handed a function. ``typed``: the names of
    SDK reads."""
    for call, why in removed(
        before, after, language, flag_key, treatment, frozenset(names),
        lambda call, file: _handed(call, file, before, typed),
    ):
        return (
            f"{place(call, before.encode('utf-8'))} reads the flag and hands the read {why}: folding the read "
            "removes the call, so the function would never get the answer. Take the answer from the read's value, "
            "or remove this read by hand, then run again"
        )
    return None


def called_literal(before: str, after: str, language: str) -> str | None:
    """Kotlin parses ``true { on -> show(on) }``, which does not compile: what
    a folded read with a trailing lambda leaves. Never written, whatever
    :func:`reason` decides."""
    if language != "kt":
        return None

    def found(source: str) -> list[str]:
        return [
            _text(node) for node in cross_file_keys.walk(syntax._parse(source, language))
            if node.type == "call_expression" and (held := _named(node))
            and _text(held[0]) in ("true", "false")
        ]

    if before == after or len(made := found(after)) <= len(found(before)):
        return None
    return (
        f"the rewrite calls a boolean (`{' '.join(made[0].split())[:80]}`), which does not compile: a read with a "
        "trailing lambda was folded. Remove that read by hand, then run again"
    )


def reasons(
    texts: Mapping[str, tuple[str, str]], language: str, flag_key: str, treatment: bool, names: Iterable[str],
    typed: Iterable[str] = (),
) -> dict[str, str]:
    """:func:`called_literal` or :func:`reason` for each rewritten file, by path."""
    wanted, sdk = tuple(names), frozenset(typed)
    found = {}
    for path, (before, after) in texts.items():
        why = reason(before, after, language, flag_key, treatment, wanted, sdk) or called_literal(before, after, language)
        if why is not None:
            found[path] = why
    return found
