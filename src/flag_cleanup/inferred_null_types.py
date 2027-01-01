"""The type a Kotlin or Dart ``null`` had, where only the removed branch gave it.

``val x = if (<read>) load() else null`` folded to ``val x = null`` is a
``Nothing?`` (``dynamic`` in Dart), which a member read or an assignment on
``x`` may not survive, and which can pick another overload. Nothing is refused:
where such a variable is used in a way its type decides, the type is written
only if the deleted branch shows it by itself (a literal, or ``as T``), and
otherwise the pull request names the variable.

Such a use is a member read or an assignment and, in Kotlin, also the same
through another variable or a generic function's result (``listOf(x)[0].name``),
a ``for`` over it, and passing it to a function your checkout overloads. A
property other files can see is looked for by name in the Kotlin files that can
mean it: through a receiver (``a.x``), or bare in a subclass or an extension of
its class, and a top-level one bare in its package or where it is imported.
``toString()`` and ``hashCode()`` answer the same on any type.
"""

from __future__ import annotations

import functools
import os
import re
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field

from tree_sitter import Node

from flag_cleanup import file_deletion, mock_stubs, source_index, syntax

#: The ``bindings`` kind of a variable left a ``null`` with no type.
UNTYPED_NULL = "untyped null"
_SCOPES = ("class_declaration", "object_declaration", "function_declaration")
_TYPES = ("user_type", "nullable_type", "function_type", "parenthesized_type")
#: Calls with no argument that a ``null`` of any type answers alike. ``equals``
#: and ``orEmpty`` are not: the first no longer compiles on a bare ``null``, the
#: second becomes the ``String`` one whatever the type was.
_ALIKE = frozenset({"toString", "hashCode"})
#: Kotlin functions whose result has the type of an argument, or holds it.
_GENERIC = frozenset({
    "arrayListOf", "arrayOf", "checkNotNull", "linkedSetOf", "listOf", "listOfNotNull", "mapOf", "mutableListOf",
    "mutableMapOf", "mutableSetOf", "Pair", "requireNotNull", "sequenceOf", "setOf", "Triple",
})
#: Types each language has without an import.
_KOTLIN_BUILTIN = frozenset({
    "Any", "String", "Char", "CharSequence", "Int", "Long", "Short", "Byte", "Float", "Double", "Boolean", "Number",
    "UInt", "ULong", "Unit", "List", "MutableList", "Set", "MutableSet", "Map", "MutableMap", "Array", "Pair",
    "Collection", "Iterable", "Sequence",
})
_DART_BUILTIN = frozenset({
    "String", "int", "double", "bool", "num", "List", "Map", "Set", "Object", "Iterable", "DateTime", "Duration",
    "Future", "Stream", "Uri", "dynamic", "Function",
})


def _text(node: Node) -> str:
    return node.text.decode("utf-8", "replace")


def _walk(node: Node) -> Iterator[Node]:
    stack = [node]
    while stack:
        current = stack.pop()
        yield current
        stack.extend(reversed(current.named_children))


def _parts(node: Node) -> list[Node]:
    return [c for c in node.named_children if "comment" not in c.type]


def _is_null(node: Node) -> bool:
    return node.type == "identifier" and _text(node) == "null"


def _leaves(node: Node) -> Iterator[Node]:
    """The expressions ``node`` can give, through parentheses, ``if``, ``when``
    and blocks."""
    parts = _parts(node)
    if node.type == "parenthesized_expression" and len(parts) == 1:
        yield from _leaves(parts[0])
    elif node.type == "binary_expression" and len(parts) == 2 and any(c.type == "?:" for c in node.children) and (
        _only_null(parts[0]) or _only_null(parts[1])
    ):
        yield from _leaves(parts[0])
        yield from _leaves(parts[1])
    elif node.type == "block" and parts:
        yield from _leaves(parts[-1])
    elif node.type == "if_expression" and len(parts) == 3:
        yield from _leaves(parts[1])
        yield from _leaves(parts[2])
    elif node.type == "when_expression":
        for entry in parts:
            if entry.type == "when_entry":
                yield from _leaves(_parts(entry)[-1])
    else:
        yield node


def _only_null(node: Node) -> bool:
    found = list(_leaves(node))
    return bool(found) and all(map(_is_null, found))


def _scope(node: Node) -> tuple[str, ...]:
    found = []
    while node.parent is not None:
        node = node.parent
        if node.type in _SCOPES:
            name = node.child_by_field_name("name")
            found.append(_text(name) if name is not None else "")
    return tuple(found)


def _variables(node: Node) -> Iterator[tuple[Node, Node]]:
    """``(name, declaration)`` of the variables ``node`` itself declares."""
    for child in _parts(node):
        if child.type == "variable_declaration":
            yield _parts(child)[0], child
        elif child.type == "multi_variable_declaration":
            for part in _parts(child):
                yield _parts(part)[0], part


def _visible_variables(node: Node) -> set[str]:
    found: set[str] = set()
    while node is not None:
        for child in node.named_children:
            if child.type == "type_parameters":
                found.update(_text(n) for n in _walk(child) if n.type == "identifier")
        node = node.parent
    return found


def _nullable(written: Node) -> str:
    """The type node ``written``, made nullable."""
    text = _text(written)
    if "->" in text:
        return text if text.startswith("(") and text.endswith(")?") else f"({text})?"
    return text if text.endswith("?") else f"{text}?"


def _getter_value(property_: Node) -> Node | None:
    """The value of ``val x get() = …``."""
    getter = next((c for c in _parts(property_) if c.type == "getter"), None)
    if getter is None or any(c.type in _TYPES for c in getter.named_children):
        return None
    body = next((c for c in _parts(getter) if c.type == "function_body"), None)
    if body is None or not any(c.type == "=" for c in body.children) or not _parts(body):
        return None
    return _parts(body)[0]


def _sites(root: Node) -> dict[tuple, list[tuple[str, Node, Node, Node]]]:
    """``{key: [(kind, declaration, name, value)]}``: each name whose type is
    inferred from one value."""
    found: dict[tuple, list[tuple[str, Node, Node, Node]]] = {}
    for node in _walk(root):
        parts = _parts(node)
        if node.type == "property_declaration":
            declared = next((c for c in parts if c.type == "variable_declaration"), None)
            if declared is None or any(c.type in _TYPES for c in declared.named_children):
                continue
            after = [
                c for c in parts
                if c.start_byte >= declared.end_byte and c.type not in ("getter", "setter", "property_delegate")
            ]
            value = after[0] if after else _getter_value(node)
            if value is not None:
                name = _parts(declared)[0]
                found.setdefault(("val", _scope(node), _text(name)), []).append(("val", declared, name, value))
        elif node.type == "function_declaration":
            body = next((c for c in parts if c.type == "function_body"), None)
            parameters = next((c for c in parts if c.type == "function_value_parameters"), None)
            if body is None or parameters is None or not _parts(body):
                continue
            # A type before the parameters is the receiver's, one after them the result's.
            if any(c.type in _TYPES and c.start_byte >= parameters.end_byte for c in parts):
                continue
            if _parts(body)[0].type != "block" and any(c.type == "=" for c in body.children):
                name = node.child_by_field_name("name")
                found.setdefault(("fun", _scope(node), _text(name)), []).append(("fun", node, name, _parts(body)[0]))
    return found


def _delegated(root: Node) -> dict[tuple, list[tuple[Node, Node, str]]]:
    """``{key: [(declaration, name, delegate)]}``: each delegated property
    written without a type."""
    found: dict[tuple, list[tuple[Node, Node, str]]] = {}
    for node in _walk(root):
        if node.type != "property_declaration":
            continue
        declared = next((c for c in _parts(node) if c.type == "variable_declaration"), None)
        delegate = next((c for c in _parts(node) if c.type == "property_delegate"), None)
        if declared is None or delegate is None or any(c.type in _TYPES for c in declared.named_children):
            continue
        name = _parts(declared)[0]
        found.setdefault((_scope(node), _text(name)), []).append((declared, name, _text(delegate)))
    return found


def _nulled_delegates(old: Node, new: Node) -> Iterator[tuple[str, Node, Node, list[Node]]]:
    """The delegated properties whose delegate the removal changed and left a
    ``null`` in, to be listed: no type is ever written on one. A delegate with a
    type argument (``lazy<T> { … }``) has its type."""
    before = _delegated(old)
    for key, sites in _delegated(new).items():
        previous = [text for _, _, text in before.get(key, [])]
        for index, (node, name, text) in enumerate(sites):
            same = previous[index] == text if len(previous) == len(sites) else text in previous
            if not same and re.search(r"\bnull\b", text) and not re.match(r"[^{]*\w<[^{]*>", text):
                yield "val", node, name, []


_TYPE_DECLARATIONS = (
    "class_declaration", "object_declaration", "type_alias",  # Kotlin
    "class_definition", "mixin_declaration", "enum_declaration", "extension_type_declaration",  # Dart
)


def _declared_type(node: Node) -> str:
    """The name of the type the declaration ``node`` declares."""
    name = node.child_by_field_name("name")
    if name is None:
        inner = next((c for c in node.named_children if c.type == "mixin_application_class"), node)
        name = next((c for c in inner.named_children if c.type in ("identifier", "type_identifier")), None)
    return "" if name is None else _text(name)


def _usable(at: Node) -> set[str]:
    """The type names that can be written at ``at``: those of the file's
    top-level declarations and of the ones around ``at``, and its imports."""
    around = [at]
    while around[-1].parent is not None:
        around.append(around[-1].parent)
    found = {_declared_type(node) for node in (*around, *around[-1].named_children) if node.type in _TYPE_DECLARATIONS}
    for node in around[-1].named_children:
        if node.type == "import":
            imported = re.fullmatch(r"import\s+[\w.]+\.(\w+)\s*;?", _text(node).strip())
            if imported:
                found.add(imported.group(1))
    return found


def _visible(written: str, usable: set[str]) -> bool:
    """Whether every name in ``written`` is one of ``usable``."""
    return all(name in usable for name in re.findall(r"(?<![.\w])[A-Za-z_]\w*", written))


def _literal(leaf: Node, at: Node, negated: bool = False) -> str | None:
    """The nullable type ``leaf`` shows by itself, for a variable at ``at``."""
    kind, text = leaf.type, _text(leaf)
    if kind == "unary_expression" and text.startswith("-"):
        return _literal(_parts(leaf)[-1], at, True) if _parts(leaf)[-1].type.endswith("_literal") else None
    if kind == "string_literal":
        return "String?"
    if kind == "character_literal":
        return "Char?"
    if kind == "float_literal":
        return "Float?" if text[-1] in "fF" else "Double?"
    if kind == "number_literal":
        digits = text.replace("_", "")
        bare = digits.rstrip("uUL")
        value = int(bare, 0) if bare[:2].lower() in ("0x", "0b") else int(bare)
        if "u" in digits or "U" in digits:
            return "ULong?" if digits.endswith("L") or value >= 2**32 else "UInt?"
        # `-2147483648` is an `Int`, the same digits without the sign a `Long`.
        return "Long?" if digits.endswith("L") or value >= 2**31 + negated else "Int?"
    if kind == "identifier":
        return "Boolean?" if text in ("true", "false") else None
    if kind == "as_expression" and " as?" not in text:
        written = next((c for c in _parts(leaf) if c.type in _TYPES), None)
        # `(T & Any)` cannot be made nullable by a `?` at its end.
        if written is None or written.type == "nullable_type" or "&" in _text(written):
            return None
        if not _visible(_text(written), _KOTLIN_BUILTIN | _usable(at) | _visible_variables(at)):
            return None
        return _nullable(written)
    return None


def _last(node: Node) -> tuple[str, str]:
    """``(name, qualified)`` of what ``node`` names: ``x`` and ``this.x`` are the
    name, ``a.x`` is a member called it."""
    while node.type in ("parenthesized_expression", "unary_expression") and _parts(node):
        node = _parts(node)[0]
    if node.type == "identifier":
        return _text(node), ""
    if node.type == "navigation_expression":
        receiver, member = _parts(node)[0], _parts(node)[-1]
        if member.type == "identifier":
            return (_text(member), "") if _text(receiver) == "this" else ("", _text(member))
    return "", ""


def _arguments(call: Node) -> Iterator[Node]:
    for child in _parts(call):
        if child.type == "value_arguments":
            for argument in _parts(child):
                if _parts(argument):
                    yield _parts(argument)[-1]


def _alike(node: Node) -> bool:
    """Whether ``node`` calls something every ``null`` answers alike."""
    if node.type != "call_expression" or list(_arguments(node)):
        return False
    callee = _parts(node)[0]
    return callee.type == "navigation_expression" and _text(_parts(callee)[-1]) in _ALIKE


def _sources(value: Node) -> Iterator[Node]:
    """``value``, and what it may hand on unchanged: the arguments of a generic
    function, what is indexed, what a member of such a result is read from."""
    while value.type in ("parenthesized_expression", "unary_expression") and _parts(value):
        value = _parts(value)[0]
    yield value
    if value.type == "index_expression":
        yield from _sources(_parts(value)[0])
    elif value.type == "call_expression" and not _alike(value):
        callee = _parts(value)[0]
        if callee.type == "navigation_expression":
            yield from _sources(_parts(callee)[0])
        elif _text(callee) in _GENERIC:
            for argument in _arguments(value):
                yield from _sources(argument)


def _mentioned(value: Node) -> set[str]:
    """Every name ``value`` may hand on."""
    found = set()
    for source in _sources(value):
        found.update(_last(source))
        if source.type == "call_expression":
            found.update(_last(_parts(source)[0]))
    return found - {""}


def _aliases(root: Node) -> list[tuple[str, Node]]:
    """``(y, value)`` of each ``val y = value``."""
    found = []
    for node in _walk(root):
        if node.type == "property_declaration":
            declared = next((c for c in _parts(node) if c.type == "variable_declaration"), None)
            if declared is not None and _parts(node)[-1] != declared:
                found.append((_text(_parts(declared)[0]), _parts(node)[-1]))
    return found


def _passed_to(root: Node, names: set[str]) -> set[str]:
    """The functions ``root`` calls with one of ``names``, or with a variable that is one."""
    names, aliases = set(names), _aliases(root)
    while found := [a for a in aliases if a[0] not in names and _mentioned(a[1]) & names]:
        names.update(name for name, _ in found)
    return {
        "".join(_last(_parts(node)[0]))
        for node in _walk(root)
        if node.type == "call_expression" and any(_mentioned(a) & names for a in _arguments(node))
    } - {""}


@dataclass
class _Uses:
    """The names used in a way their type decides: by themselves, as a member
    of something else, and as a function whose result is. By name: one too many
    costs a line."""

    names: set[str] = field(default_factory=set)
    members: set[str] = field(default_factory=set)
    called: set[str] = field(default_factory=set)
    called_members: set[str] = field(default_factory=set)

    def add(self, value: Node) -> None:
        for source in _sources(value):
            name, member = _last(source)
            self.names.add(name)
            self.members.add(member)
            if source.type == "call_expression" and not _alike(source):
                name, member = _last(_parts(source)[0])
                self.called.add(name)
                self.called_members.add(member)

    def read(self, root: Node, overloaded: frozenset[str]) -> None:
        for node in _walk(root):
            if node.type in ("navigation_expression", "assignment"):
                # `this.x` alone names `x` and reads nothing on it.
                if node.type == "navigation_expression" and (
                    _text(_parts(node)[0]) == "this" or (node.parent.type == "call_expression" and _alike(node.parent))
                ):
                    continue
                self.add(_parts(node)[0])
            elif node.type == "for_statement":
                for part in _parts(node)[1:-1]:
                    self.add(part)
            elif node.type == "call_expression":
                if "".join(_last(_parts(node)[0])) in overloaded:
                    for argument in _arguments(node):
                        self.add(argument)
        # `val y = x`: what `y` is used for, `x` is.
        aliases = _aliases(root)
        while found := [a for a in aliases if a[0] in self.names | self.members]:
            for alias in found:
                aliases.remove(alias)
                self.add(alias[1])


def _overloads(roots: list[Node]) -> frozenset[str]:
    """The functions declared twice with as many parameters of other types."""
    found: dict[tuple[str, int], set[tuple[str, ...]]] = {}
    for root in roots:
        for node in _walk(root):
            if node.type != "function_declaration" or node.child_by_field_name("name") is None:
                continue
            types = tuple(
                _text(_parts(p)[-1]) for c in node.named_children if c.type == "function_value_parameters"
                for p in _parts(c) if p.type == "parameter"
            )
            found.setdefault((_text(node.child_by_field_name("name")), len(types)), set()).add(types)
    return frozenset(name for (name, count), types in found.items() if count and len(types) > 1)


def _seen_elsewhere(declaration: Node) -> bool:
    """Whether another file can name what ``declaration`` declares."""
    node = declaration if declaration.type == "function_declaration" else declaration.parent
    modifiers = next((c for c in node.named_children if c.type == "modifiers"), None)
    if modifiers is not None and "private" in _text(modifiers).split():
        return False
    while (node := node.parent) is not None:
        if node.type in ("function_declaration", "lambda_literal", "anonymous_initializer", "getter", "setter"):
            return False
    return True


def _owner(declaration: Node) -> str:
    """The class or object ``declaration`` is a member of, or ``""`` at the top
    level. A companion's members are its class's."""
    node = declaration if declaration.type == "function_declaration" else declaration.parent
    while (node := node.parent) is not None:
        if node.type in ("class_declaration", "object_declaration"):
            name = node.child_by_field_name("name")
            return _text(name) if name is not None else ""
    return ""


def _extends(kind: str, declaration: Node, name: Node) -> bool:
    """Whether ``declaration`` has a receiver, so is read through one."""
    node = declaration if kind == "fun" else declaration.parent
    return any(c.type in _TYPES and c.end_byte < name.start_byte for c in _parts(node))


def _package(root: Node) -> str:
    header = next((c for c in _parts(root) if c.type == "package_header"), None)
    return "" if header is None else _text(_parts(header)[0])


def _imports(root: Node) -> set[str]:
    return {
        "".join(_text(node).split()[1:2]).rstrip(";")
        for node in _walk(root) if node.type == "import"
    }


def _inherits(root: Node, owner: str) -> bool:
    """Whether code of ``root`` can name a member of ``owner`` bare: a class
    that derives from it, or an extension of it."""
    for node in _walk(root):
        if node.type == "delegation_specifiers":
            if re.search(rf"(?<![\w.]){re.escape(owner)}(?![\w])", _text(node)):
                return True
        elif node.type == "function_declaration":
            name = node.child_by_field_name("name")
            if any(c.type in _TYPES and c.end_byte < name.start_byte and _text(c).split("<")[0].rstrip("?") == owner
                   for c in _parts(node)):
                return True
    return False


def _under_receiver(root: Node, owner: str) -> bool:
    """Whether code of ``root`` may name a member of ``owner`` bare inside
    ``with``, ``run`` or ``apply``: it has such a scope and spells ``owner``."""
    text = root.text  # root-text-ok
    return bool(
        re.search(rb"\bwith\s*\(|\.\s*(?:run|apply)\s*\{", text)
        and re.search(rb"\b" + re.escape(owner).encode() + rb"\b", text)
    )


def _used_from(
    root: Node, uses: _Uses, kind: str, name: str, owner: str, extension: bool, package: str
) -> bool:
    """Whether another file, ``root``, reads this very declaration as ``uses`` says."""
    bare, through = (uses.called, uses.called_members) if kind == "fun" else (uses.names, uses.members)
    imports = _imports(root)
    if owner:
        return name in through or (name in bare and (
            _inherits(root, owner) or _under_receiver(root, owner)
            or any(i.endswith((f"{owner}.{name}", f"{owner}.Companion.{name}", f"{owner}.*")) for i in imports)
        ))
    qualified = f"{package}.{name}" if package else name
    if name in through and package and qualified.encode() in root.text:  # root-text-ok
        return True
    visible = _package(root) == package or qualified in imports or f"{package}.*" in imports
    return visible and (name in bare or (extension and name in through))


def _settled(before: str, after: str, others: Callable[[str], list[Node]] = lambda pattern: []) -> tuple[str, list[str], list[str]]:
    """``after`` with the types the removed branch shows written, the names of
    the other used variables left a ``null`` with none, and the names typed.
    ``others`` parses the checkout's other Kotlin files that ``pattern`` is found in."""
    old_root = syntax._parse(before, "kt")
    olds = _sites(old_root)
    new_root = syntax._parse(after, "kt")
    lost = list(_nulled_delegates(old_root, new_root))
    for key, sites in _sites(new_root).items():
        previous = olds.get(key, [])
        kept = Counter(old[1].parent.text for old in previous if _only_null(old[3]))
        for index, (kind, node, name, value) in enumerate(sites):
            if not _only_null(value):
                continue
            if len(previous) == len(sites):
                matched = [previous[index]]
            elif kept[node.parent.text]:
                kept[node.parent.text] -= 1
                continue  # it was there before the fold
            else:
                matched = previous
            gone = [
                leaf for old in matched if not _only_null(old[3])
                for leaf in _leaves(old[3]) if not _is_null(leaf)
            ]
            if gone:
                lost.append((kind, node, name, gone))
    if not lost:
        return after, [], []
    names = {_text(name) for _, _, name, _ in lost}
    shared = {_text(name) for _, node, name, _ in lost if _seen_elsewhere(node)}
    elsewhere = others(rf"\b(?:{'|'.join(map(re.escape, sorted(shared)))})\b") if shared else []
    called = set().union(*(_passed_to(root, names) for root in [new_root, *elsewhere]))
    declaring = others(rf"\bfun\b[^(=\n]*?\b(?:{'|'.join(map(re.escape, sorted(called)))})\s*\(") if called else []
    overloaded = _overloads([new_root, *declaring]) & called
    here = _Uses()
    here.read(new_root, overloaded)
    there = []
    for root in elsewhere:
        uses = _Uses()
        uses.read(root, overloaded)
        there.append((root, uses))
    package = _package(new_root)
    edits: dict[tuple[int, int], str] = {}
    untyped: list[str] = []
    typed: list[str] = []
    for kind, node, name, gone in lost:
        text = _text(name)
        used = text in (here.called if kind == "fun" else here.names)
        if not used and _seen_elsewhere(node):
            used = text in (here.called_members if kind == "fun" else here.members) or any(
                _used_from(root, uses, kind, text, _owner(node), _extends(kind, node, name), package)
                for root, uses in there
            )
        if not used:
            continue
        types = {_literal(leaf, name) for leaf in gone}
        if len(types) != 1 or None in types:
            untyped.append(text)
            continue
        written = types.pop()
        typed.append(text)
        if kind == "val":
            edits[name.end_byte, name.end_byte] = f": {written}"
        else:
            parameters = next(c for c in node.named_children if c.type == "function_value_parameters")
            edits[parameters.end_byte, parameters.end_byte] = f": {written}"
    return _edited(after, edits), untyped, typed


def _edited(content: str, edits: dict[tuple[int, int], str]) -> str:
    data = content.encode("utf-8")
    for (start, end), new in sorted(edits.items(), reverse=True):
        data = data[:start] + new.encode("utf-8") + data[end:]
    return data.decode("utf-8")


def _errors(content: str, language: str) -> int:
    """How many places of ``content`` the grammar cannot read."""
    stack, found = [syntax._parse(content, language)], 0
    while stack:
        node = stack.pop()
        found += node.is_error or node.is_missing
        stack.extend(node.children)
    return found


# -- Dart


_DART_DECLARATORS = ("initialized_identifier", "initialized_variable_definition", "static_final_declaration")
_DART_LITERALS = {
    "string_literal": "String", "decimal_integer_literal": "int", "hex_integer_literal": "int",
    "decimal_floating_point_literal": "double", "true": "bool", "false": "bool",
}


def _dart_name(node: Node) -> Node | None:
    """The name a declarator or a parameter declares."""
    found = node.child_by_field_name("name")
    if found is not None:
        return found
    names = [c for c in node.named_children if c.type == "identifier"]
    if not names:
        return None
    return names[-1] if node.type == "formal_parameter" else names[0]


def _dart_type(node: Node) -> str | None:
    """The type the declaration around the declarator ``node`` writes."""
    for part in (node, node.parent, node.parent.parent):
        if part is None or part.type in ("block", "class_body", "program"):
            break
        for index, child in enumerate(part.children):
            if child.type in ("type_identifier", "function_type", "void_type"):
                after = part.children[index + 1 : index + 3]
                return _text(child) + "".join(_text(c) for c in after if c.type in ("type_arguments", "nullable_type"))
        if part.type == "formal_parameter":
            break
    return None


def _dart_declarators(root: Node) -> dict[tuple, list[tuple[Node, Node, list[Node]]]]:
    """``{key: [(declarator, name, value)]}`` of every variable without a type."""
    found: dict[tuple, list[tuple[Node, Node, list[Node]]]] = {}
    for node in _walk(root):
        if node.type not in _DART_DECLARATORS or _dart_type(node) is not None:
            continue
        name = _dart_name(node)
        if name is None:
            continue
        value = [
            c for c in _parts(node)
            if c.start_byte >= name.end_byte and c.type != "initialized_identifier"
        ]
        if not value:
            continue
        scope = []
        above = node.parent
        while above is not None:
            if above.type == "class_definition":
                scope.append(_text(above.child_by_field_name("name")))
            elif above.type == "function_body" and above.prev_named_sibling is not None:
                scope.append(_text(above.prev_named_sibling))
            above = above.parent
        # A signature the fold changed still names its function.
        key = (tuple(t.split("(")[0] for t in scope), _text(name))
        found.setdefault(key, []).append((node, name, value))
    return found


def _dart_null(value: list[Node]) -> bool:
    if len(value) != 1:
        return False
    node = value[0]
    while node.type == "parenthesized_expression" and len(_parts(node)) == 1:
        node = _parts(node)[0]
    return node.type == "null_literal"


def _dart_leaves(value: list[Node]) -> Iterator[list[Node]]:
    """The values ``value`` can give, through parentheses and conditionals."""
    if len(value) == 1 and value[0].type == "parenthesized_expression":
        yield from _dart_leaves(_parts(value[0]))
    elif len(value) == 1 and value[0].type == "conditional_expression":
        node = value[0]
        for side in ("consequence", "alternative"):
            yield from _dart_leaves([c for c in node.children_by_field_name(side) if c.is_named])
    else:
        yield value


def _dart_literal(leaf: list[Node], at: Node) -> str | None:
    """The type ``leaf`` shows by itself, for a variable at ``at``."""
    if len(leaf) != 1:
        return None
    node = leaf[0]
    if node.type == "unary_expression" and _text(node).startswith("-"):
        return _dart_literal([_parts(node)[-1]], at)
    if node.type in _DART_LITERALS:
        return _DART_LITERALS[node.type]
    if node.type == "type_cast_expression":
        cast = _parts(node)[-1]
        written = "".join(_text(c) for c in _parts(cast) if c.type != "as_operator")
        if written.endswith("?") or not _visible(written, _DART_BUILTIN | _usable(at)):
            return None
        return written
    return None


def _dart_used(root: Node) -> set[str]:
    """The names a plain ``.member`` is called on."""
    names = set()
    for node in _walk(root):
        if node.type == "identifier":
            following = node.next_named_sibling
            if following is not None and following.type == "selector" and _text(following).startswith("."):
                names.add(_text(node))
    return names


def _settled_dart(before: str, after: str) -> tuple[str, list[str], list[str]]:
    olds = _dart_declarators(syntax._parse(before, "dart"))
    new_root = syntax._parse(after, "dart")
    names = _dart_used(new_root)
    edits: dict[tuple[int, int], str] = {}
    untyped: list[str] = []
    typed: list[str] = []
    for key, sites in _dart_declarators(new_root).items():
        previous = olds.get(key, [])
        kept = Counter(old[0].text for old in previous if _dart_null(old[2]))
        for index, (node, name, value) in enumerate(sites):
            if not _dart_null(value) or _text(name) not in names:
                continue
            if len(previous) == len(sites):
                matched = [previous[index]]
            elif kept[node.text]:
                kept[node.text] -= 1
                continue  # it was there before the fold
            else:
                matched = previous
            gone = [
                leaf for old in matched if not _dart_null(old[2])
                for leaf in _dart_leaves(old[2]) if not _dart_null(leaf)
            ]
            if not gone:
                continue
            types = {_dart_literal(leaf, name) for leaf in gone}
            declaration = node if node.type == "initialized_variable_definition" else node.parent.parent
            top_level = declaration.type == "program"
            if top_level:  # its list is a child of the whole file, its `var` the sibling before
                declaration = node.parent
            several = sum(1 for part in _walk(declaration) if part.type in _DART_DECLARATORS) > 1
            if len(types) != 1 or None in types or several:
                untyped.append(_text(name))
                continue
            written = types.pop()
            written += "" if written == "dynamic" else "?"
            typed.append(_text(name))
            keywords = [declaration.prev_sibling] if top_level else declaration.children
            var = next((c for c in keywords if c is not None and c.type == "inferred_type"), None)
            if var is not None:
                edits[var.start_byte, var.end_byte] = written
            else:
                edits[name.start_byte, name.start_byte] = f"{written} "
    return _edited(after, edits), untyped, typed


def settle(summaries: list, rewrite, repo_dir: str) -> tuple[list, tuple[tuple[str, str, str], ...]]:
    """The summaries with every type the removed branch shows written, on disk
    too, and a row for each used variable left without one."""
    result, rows = [], []

    texts: dict[str, str] = {}
    parsed: dict[str, Node] = {}

    def others(path: str, pattern: str) -> list[Node]:
        """The other Kotlin files ``pattern`` is found in, parsed."""
        own, wanted, found = os.path.realpath(path), re.compile(pattern), []
        for file in source_index.files(repo_dir, (".kt",)):
            key = file.resolved
            if key == own:
                continue
            if key not in texts:
                try:
                    texts[key] = file.path.read_text("utf-8", "replace")
                except OSError:  # a link to nothing
                    texts[key] = ""
            if wanted.search(texts[key]):
                if key not in parsed:
                    parsed[key] = syntax._parse(texts[key], "kt")
                found.append(parsed[key])
        return found

    for s in summaries:
        path = str(s.path)
        if not path.endswith((".kt", ".kts", ".dart")) or s.original_content == s.content or file_deletion.deleted(s):
            result.append(s)
            continue
        language = "dart" if path.endswith(".dart") else "kt"
        if language == "dart":
            content, untyped, typed = _settled_dart(s.original_content, s.content)
        else:
            content, untyped, typed = _settled(s.original_content, s.content, functools.partial(others, path))
        # Nothing checks the text after this, so a type that does not parse is listed.
        if typed and _errors(content, language) > _errors(s.content, language):
            content, untyped = s.content, untyped + typed
        rows += [(os.path.relpath(path, repo_dir), UNTYPED_NULL, name) for name in untyped]
        if content != s.content:
            mock_stubs._write_exact(path, content)
            result.append(rewrite(s.path, s.original_content, content, getattr(s, "deleted", False)))
        else:
            result.append(s)
    return result, tuple(dict.fromkeys(rows))
