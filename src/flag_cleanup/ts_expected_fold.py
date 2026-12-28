"""Whether a rewritten file has exactly the statements its original has with the
flag's value filled in.

The checks on where a statement went (:func:`ts_syntax._captured_body` and
:func:`ts_syntax._asi_merged_statements`) compare the two texts, and lines that read
alike can be paired the wrong way round: a right rewrite is then refused. This module
answers from the original alone. It folds the original's syntax tree by the rules of
the language, folds the result's the same way (nothing is left to fill in there), and
compares the two. A statement that became a body, or ran into its neighbour, has
another place in the tree, so the trees differ.

It only ever clears a refusal, and it clears it for the whole file: the two trees must
mean the same everywhere, not only where a statement was suspected of moving. Whatever
it does not know (a read it does not recognise, an edit of another pass, a scope it
would have to resolve) makes the trees differ, and the refusal stands.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Sequence

from tree_sitter import Node

from flag_cleanup import ts_syntax

_JUMPS = frozenset({"return_statement", "throw_statement", "break_statement", "continue_statement"})
_LISTS = frozenset({"program", "statement_block", "class_static_block"})
_LOOPS = {"while_statement": "condition", "for_statement": "condition", "do_statement": "condition"}
#: Left out of a tree: they carry no meaning of their own once it is one.
_SILENT = frozenset({"comment", ";", "empty_statement", "hash_bang_line"})
_FUNCTIONS = frozenset({"arrow_function", "function_expression"})
_FOLDABLE = frozenset(
    {
        "call_expression", "await_expression", "parenthesized_expression", "unary_expression", "binary_expression",
        "ternary_expression", "identifier", "true", "false",
    }
)
_WHOLE = frozenset({"string", "regex", "number"})
#: What a block keeps to itself: without its braces the names would be the block's around it.
_SCOPED = frozenset(
    {
        "declaration", "class_declaration", "abstract_class_declaration", "enum_declaration", "block",
        "function_declaration", "generator_function_declaration", "interface_declaration", "type_alias_declaration",
    }
)
#: Top-level declarations that do nothing by themselves, so an unused one can go.
_UNUSED = frozenset(
    {"function_declaration", "generator_function_declaration", "interface_declaration", "type_alias_declaration"}
)
#: Where a line break between two parts means nothing. A comment that spans lines is a line
#: break to JavaScript and not to the grammar: `return /* … */ x` returns nothing.
_LINES_APART = frozenset(
    {
        "program", "statement_block", "class_body", "interface_body", "enum_body", "object_type", "object", "array",
        "arguments", "formal_parameters", "switch_body", "switch_case", "switch_default", "union_type",
        "named_imports", "export_clause", "jsx_expression", "object_pattern",
    }
)
_ODD_LINE = re.compile("\r(?!\n)|[\u2028\u2029]")
#: Not labels to JavaScript, though the grammar reads `default:` outside a `switch` as one.
_NO_LABEL = frozenset({"default", "case", "else", "await", "yield", "let", "static"})
#: Between parentheses these mean something else where they are called or read from:
#: `(a?.b).c`, and the receiver of `(a.b)()`.
_GROUPED = frozenset({"member_expression", "subscript_expression", "call_expression", "non_null_expression"})


_WRAPPERS = frozenset(
    {"parenthesized_expression", "non_null_expression", "as_expression", "satisfies_expression", "type_assertion"}
)


class _Unknown(Exception):
    """The file holds something this module does not judge."""


def proves(before: str, after: str, language: str, served: bool, read_markers: Sequence[str]) -> bool:
    """Whether ``after`` is ``before`` with every read of the flag as ``served``."""
    old, new = ts_syntax._parse(before, language), ts_syntax._parse(after, language)
    if old.has_error or new.has_error or _ODD_LINE.search(before) or _ODD_LINE.search(after):
        return False
    if not _labels(new) <= _labels(old):
        return False  # an unused one is left out below, and a removal adds none
    words = _words(new)
    if any(n.type.startswith("jsx_") for n in ts_syntax._walk(new)):
        # A tag is a call of the name that the build is set to, by default this one.
        words |= {"React", "h", "Fragment"}
        if "@jsx" in after:
            return False
    try:
        expected = _Fold(old, served, frozenset(read_markers), words).statements(old)
        found = _Fold(new, None, frozenset(), words).statements(new)
        return _same_file(expected, found, words)
    except (_Unknown, RecursionError):
        return False


def _words(root: Node) -> set[str]:
    return {_text(n) for n in ts_syntax._walk(root) if not n.child_count and n.type != "string_fragment"}


def _labels(root: Node) -> Counter:
    return Counter(
        _text(n.child_by_field_name("label")) for n in ts_syntax._walk(root) if n.type == "labeled_statement"
    )


def _same_file(expected: list, found: list, words: set[str]) -> bool:
    """Whether the statements are the same in the same order, but for imports and
    declarations the result has no use for."""
    at = 0
    for statement in expected:
        if at < len(found) and (
            found[at] == statement
            or statement[0] == found[at][0] == "import" and _narrowed(statement, found[at], words)
        ):
            at += 1
            continue
        if statement[0] == "import":
            names = [name for _kind, _source, name in statement[2]]
        elif statement[0] in _UNUSED:
            names = [part[1] for part in statement[1:] if part[0] in ("identifier", "type_identifier")][:1]
        else:
            return False
        # `import './a'` names nothing: it is there for what loading it does.
        if not names or not words.isdisjoint(names):
            return False
    return at == len(found)


def _narrowed(old: tuple, new: tuple, words: set[str]) -> bool:
    """Whether ``new`` is the import ``old`` without names the result does not use."""
    gone = set(old[2]) - set(new[2])
    return old[1] == new[1] and set(new[2]) <= set(old[2]) and words.isdisjoint(name for _kind, _source, name in gone)


def _text(node: Node) -> str:
    return (node.text or b"").decode("utf-8", "replace")


def _negated(value):
    if isinstance(value, bool):
        return not value
    return value[1] if value[0] == "not" else ("not", value)


class _Fold:
    """One file as nested tuples, with the reads of the flag as ``served``.

    A boolean stands for a value the fold knows; every other value is a tuple."""

    def __init__(self, root: Node, served: bool | None, markers: frozenset[str], words: set[str]) -> None:
        self.served = served
        self.markers = markers
        #: The words of the result. A name it no longer has can go with its declaration:
        #: were it still used, the use would be in this tree and not in the result's.
        self.words = words
        self.known: dict[str, bool] = {}
        #: The names the file calls: a marker among them is a method, not a key.
        self.called = {
            _text(callee).rsplit(".", 1)[-1]
            for node in ts_syntax._walk(root)
            if node.type == "call_expression" and (callee := node.child_by_field_name("function")) is not None
        }
        for node in ts_syntax._walk(root):
            # A `using` declaration, which the grammar takes apart into other statements.
            if not node.child_count and _text(node) == "using":
                raise _Unknown
            if node.type == "comment" and b"\n" in (node.text or b"") and node.parent.type not in _LINES_APART:
                raise _Unknown
            # `\\u0061bc` is the name `abc`.
            if "identifier" in node.type and b"\\" in (node.text or b"") and not node.child_count:
                raise _Unknown
        if served is not None:
            self._constants(root)

    def _constants(self, root: Node) -> None:
        """The names a ``const`` gives a known value: bound once in the file, and used
        nowhere outside the block that declares them."""
        uses: dict[str, list[Node]] = {}
        declared: list[tuple[str, Node, Node]] = []
        for node in ts_syntax._walk(root):
            if node.type in ("identifier", "shorthand_property_identifier", "shorthand_property_identifier_pattern"):
                uses.setdefault(_text(node), []).append(node)
            elif node.type in ("property_identifier", "string") and node.parent.type in ("enum_body", "enum_assignment"):
                uses.setdefault(_text(node).strip("'\""), []).append(node)  # a name to the members below it
            elif node.type == "variable_declarator" and node.parent is not None and node.parent.type == "lexical_declaration":
                name, value = node.child_by_field_name("name"), node.child_by_field_name("value")
                if _text(node.parent.children[0]) == "const" and name.type == "identifier" and value is not None:
                    if value.type in _FOLDABLE:
                        declared.append((_text(name), node.parent.parent, value))
        bound = Counter(_text(n) for n in ts_syntax.binding_nodes(root))
        for name, block, value in sorted(declared, key=lambda d: d[2].start_byte):
            if bound[name] != 1 or block is None or block.type not in _LISTS:
                continue
            if any(
                n.type != "identifier"  # `{ on }` keeps the name, so the `const` stays
                or not block.start_byte <= n.start_byte < block.end_byte
                or n.parent is not None and n.parent.type in ("import_specifier", "import_clause", "namespace_import",
                                                              "import_require_clause", "export_specifier")
                for n in uses[name]
            ):
                continue
            folded = self.value(value)
            if isinstance(folded, bool):
                self.known[name] = folded

    # --- Statements ----------------------------------------------------------

    def statements(self, holder: Node) -> list:
        found: list = []
        ended = False
        for child in holder.named_children:
            if not ended:
                found.extend(self.statement(child))
                ended = bool(found) and _ends(found[-1])
            elif child.type in ("function_declaration", "generator_function_declaration"):
                found.append(self.tree(child))  # hoisted: it is there all the same
            else:
                self._drop(child)
        return found

    def body(self, node: Node | None) -> list:
        """The statements of a branch or a loop, whose braces make no difference."""
        if node is None:
            return []
        if node.type == "else_clause":
            return self.body(ts_syntax._body(node))
        return self.statements(node) if node.type == "statement_block" else self.statement(node)

    def _drop(self, node: Node | None) -> None:
        """Leaves ``node``, which never runs, out. Its declarations count even so: a ``var``
        belongs to the function around it, and a name can hide another one."""
        if node is None:
            return
        declaring = [node] if node.type.endswith("declaration") else []
        for inner in ts_syntax._walk(node):
            if inner.type in ("import", "export"):
                raise _Unknown  # they count wherever they stand
            # By the word itself: a `var` stands in a declaration and in each kind of `for`.
            if inner.type in ("var", "function") and inner.parent is not None:
                declaring.append(inner.parent)
        for holder in declaring:
            header = [c for c in holder.children if c != ts_syntax._body(holder)]
            if any(_text(n) in self.words for part in header for n in ts_syntax._walk(part) if "identifier" in n.type):
                raise _Unknown

    def statement(self, node: Node) -> list:
        kind = node.type
        if kind in _SILENT:
            return []
        if kind == "statement_block":
            inner = self.statements(node)
            return [("block", tuple(inner))] if any(s[0] in _SCOPED for s in inner) else inner
        if kind == "import_statement":
            return [self._import(node)]
        if kind == "if_statement":
            return self._if(node)
        if kind == "expression_statement":
            return self._expression(node)
        if kind == "lexical_declaration":
            return self._declaration(node)
        if kind == "labeled_statement":
            label, held = node.child_by_field_name("label"), node.child_by_field_name("body")
            if held is None or held.type.endswith("declaration"):
                raise _Unknown  # no JavaScript, but for a function
            inner = self.statement(held)
            if not inner:
                return []
            name = _text(label) if label is not None else ""
            if name in _NO_LABEL:
                raise _Unknown
            return [("labeled", name, tuple(inner))] if _jumps_to(inner, name) else inner
        if kind in _LOOPS and kind != "do_statement":
            condition = node.child_by_field_name("condition")
            if condition is not None and self.condition(condition) is False:
                self._drop(node.child_by_field_name("body"))
                first = node.child_by_field_name("initializer")
                kept = self.statement(first) if first is not None else []
                return [("block", tuple(kept))] if any(s[0] in _SCOPED for s in kept) else kept
        return [self.tree(node)]

    def _if(self, node: Node) -> list:
        test = self.condition(node.child_by_field_name("condition"))
        taken, other = node.child_by_field_name("consequence"), node.child_by_field_name("alternative")
        if isinstance(test, bool):
            self._drop(other if test else taken)
            kept = taken if test else other
            if kept is not None and kept.type == "else_clause":
                kept = ts_syntax._body(kept)
            return self.statement(kept) if kept is not None else []
        yes, no = self.body(taken), self.body(other)
        if not yes and no:
            test, yes, no = _negated(test), no, []
        if not yes and not no and _inert(test):
            return []
        return [("if", test, tuple(yes), tuple(no))]

    def _expression(self, node: Node) -> list:
        named = [c for c in node.named_children if c.type != "comment"]
        value = self.value(named[0]) if len(named) == 1 else self.tree(node)
        if isinstance(value, bool):
            return []
        # A directive is an expression statement too, and stays.
        return [("expression", value)]

    def _declaration(self, node: Node) -> list:
        kept = []
        for declarator in node.named_children:
            if declarator.type != "variable_declarator":
                continue
            name, value = declarator.child_by_field_name("name"), declarator.child_by_field_name("value")
            if _text(name) in self.known:
                continue
            built = self.tree(declarator)
            if name.type == "identifier" and _text(name) not in self.words:
                if value is None or value.type in _FUNCTIONS or _inert(built[-1]):
                    continue
            kept.append(built)
        return [("declaration", _text(node.children[0]), tuple(kept))] if kept else []

    def _import(self, node: Node) -> tuple:
        """The module, and each name with what it is there."""
        names = []
        other = []
        for inner in ts_syntax._walk(node):
            if inner.type == "import_specifier":
                source, alias = inner.child_by_field_name("name"), inner.child_by_field_name("alias")
                names.append(("named", _text(inner), _text(alias if alias is not None else source)))
            elif inner.type == "namespace_import" or inner.type == "identifier" and inner.parent.type == "import_clause":
                names.append((inner.type, _text(inner), _text(inner).split()[-1].lstrip("*")))
            elif inner.type in ("import_require_clause", "import_attribute", "type", "typeof"):
                other.append(_text(inner))
        source = node.child_by_field_name("source")
        return ("import", (_text(source) if source is not None else "", *other), tuple(names))

    # --- Values --------------------------------------------------------------

    def condition(self, node: Node | None):
        """``node`` where only its truth counts."""
        return self.value(node, truth=True) if node is not None else ("nothing",)

    def value(self, node: Node, truth: bool = False):
        kind = node.type
        if kind == "parenthesized_expression":
            named = [c for c in node.named_children if c.type != "comment"]
            return self.value(named[0], truth) if len(named) == 1 else self.tree(node)
        if kind in ("true", "false"):
            return kind == "true"
        if kind == "identifier" and _text(node) in self.known:
            return self.known[_text(node)]
        if self.served is not None and kind in ("call_expression", "await_expression") and self._is_read(node):
            return self.served
        if kind == "unary_expression" and _operator(node) == "!":
            inner = self.condition(node.child_by_field_name("argument"))
            return _negated(inner) if truth or isinstance(inner, bool) else ("!", inner)
        if kind == "binary_expression" and _operator(node) in ("&&", "||"):
            return self._logical(node, truth)
        if kind == "ternary_expression":
            test = self.condition(node.child_by_field_name("condition"))
            yes, no = (node.child_by_field_name(f) for f in ("consequence", "alternative"))
            if isinstance(test, bool):
                return self.value(yes if test else no, truth)
            return ("?", test, self.value(yes, truth), self.value(no, truth))
        return self.tree(node)

    def _logical(self, node: Node, truth: bool):
        operator = _operator(node)
        left = self.value(node.child_by_field_name("left"), truth)
        right = self.value(node.child_by_field_name("right"), truth)
        neutral = operator == "&&"  # `true && x` and `false || x` are `x`
        if isinstance(left, bool):
            return right if left is neutral else left  # identity: bools
        if isinstance(right, bool) and truth:
            if right is neutral:  # identity: bools
                return left
            if _inert(left):
                return right
        # `a && (b && c)` and `(a && b) && c` are the same.
        parts: list = []
        for side in (left, right):
            parts.extend(side[1:] if isinstance(side, tuple) and side[0] == operator else [side])
        return (operator, *parts)

    def _is_read(self, node: Node) -> bool:
        if node.type == "await_expression":
            inner = node.named_children[-1] if node.named_children else None
            return inner is not None and inner.type == "call_expression" and self._is_read(inner)
        arguments, callee = node.child_by_field_name("arguments"), node.child_by_field_name("function")
        if arguments is None or callee is None or _text(callee).rsplit(".", 1)[-1] not in self.markers:
            return False
        for argument in arguments.named_children:
            spelled = _text(argument)
            if argument.type in ("string", "template_string"):
                return argument.type == "string" and spelled[1:-1] in self.markers
            name = spelled.rsplit(".", 1)[-1]
            if argument.type in ("identifier", "member_expression") and name in self.markers - self.called:
                return True
        return False

    def _operand(self, holder: Node, child: Node, value):
        """``value`` as what ``holder`` calls, reads from, deletes or asks the type of.

        There the way it is written counts. `(a.b)()` hands `a` on as `this`, and what a
        condition gives does not: `(<read> && a.b)()`. So nothing but a plain name may
        come out of a condition the flag decided, through whatever casts and
        parentheses, and parentheses of the source's own are kept in mind."""
        asked = holder.type == "unary_expression" and _operator(holder) in ("delete", "typeof")
        if not asked and child not in (holder.child_by_field_name("function"), holder.child_by_field_name("object")):
            if holder.type != "non_null_expression":
                return value
        inner = child
        while inner.type in _WRAPPERS:
            inner = next(c for c in inner.named_children if c.type != "comment")
            if inner.type == "type_arguments":  # `<T>x`
                inner = inner.next_named_sibling
        if inner.type in ("ternary_expression", "binary_expression"):
            folded = value
            while isinstance(folded, tuple) and folded[0] in _WRAPPERS:
                folded = folded[-1] if folded[0] == "type_assertion" else folded[1]
            if isinstance(folded, tuple) and folded[0] not in ("?", "&&", "||", "binary_expression"):
                if asked or folded[0] != "identifier" or folded[1] == "eval":
                    raise _Unknown
        if child.type == "parenthesized_expression" and isinstance(value, tuple):
            if value[0] in _GROUPED or value == ("identifier", "eval"):
                return ("grouped", value)
        return value

    def tree(self, node: Node) -> tuple:
        """Any other node: its type and what it holds."""
        kind = node.type
        if kind in _WHOLE or not node.child_count:
            return (kind, _text(node))
        parts: list = []
        for child in node.children:
            if child.type in _SILENT:
                # `for (a;;)` is not `for (; a;)`, and `static; x() {}` not `static x() {}`.
                if child.type != "comment" and kind in ("for_statement", "class_body"):
                    parts.append(";")
                continue
            if child.type in _LISTS:
                parts.append(("body", tuple(self.statements(child))))
            elif ts_syntax._body(node) == child:
                parts.append(("body", tuple(self.body(child))))
            elif child.is_named:
                value = self.value(child)
                if child.type in _WRAPPERS:
                    value = self._operand(node, child, value)
                parts.append(value)
            else:
                parts.append(_text(child))
        if kind == "template_string":
            # Its text stands between the `${ }`, in no node of its own in some grammars.
            text, at = node.text or b"", 0
            for child in node.named_children:
                if child.type == "template_substitution":
                    parts.append(text[at : child.start_byte - node.start_byte].decode("utf-8", "replace"))
                    at = child.end_byte - node.start_byte
            parts.append(text[at:].decode("utf-8", "replace"))
        return (kind, *parts)


def _operator(node: Node) -> str:
    operator = node.child_by_field_name("operator")
    return _text(operator) if operator is not None else ""


def _inert(value) -> bool:
    """Whether evaluating ``value`` does nothing: names, members and plain values."""
    if not isinstance(value, tuple):
        return True
    if value[0] in (
        "call_expression", "new_expression", "assignment_expression", "augmented_assignment_expression",
        "update_expression", "await_expression", "yield_expression", "unary_expression", "nothing",
    ):
        return False
    return all(_inert(part) for part in value[1:])


def _jumps_to(statements: list, label: str) -> bool:
    stack: list = list(statements)
    while stack:
        part = stack.pop()
        if isinstance(part, tuple):
            if part and part[0] in ("break_statement", "continue_statement") and ("statement_identifier", label) in part:
                return True
            stack.extend(part)
    return False


def _ends(statement) -> bool:
    """Whether nothing after ``statement`` runs."""
    if statement[0] in _JUMPS:
        return True
    return statement[0] == "if" and bool(statement[2]) and bool(statement[3]) and all(
        _ends(branch[-1]) for branch in (statement[2], statement[3])
    )
