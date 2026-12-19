"""Where a computed key of a ``flag-maps`` map comes from, when the run can tell.

``featureToggles[featureName] = state`` writes a key the line does not spell,
so :mod:`flag_cleanup.ts_flag_maps` refuses the flag: the key may be the
flag's, written by the program, and folding the flag's reads to one value
would then change what the program does. Two kinds of key are told apart
here instead.

* A key that comes only from OUTSIDE the program: the URL (a
  ``URLSearchParams`` of the file's, ``location.*``), the browser's storage
  (``localStorage.getItem``), or an environment variable (``process.env``),
  carried through bindings and through string operations that only take
  characters from it (``substring``, ``slice``, ``split``, ``trim`` …). That
  is an override a person sets by hand. Once the flag is gone, an override
  naming it sets a key nothing reads, so it is inert. A program that writes
  the flag's override itself (a link to ``?__feature.<key>=true``) spells the
  key, and the key accounting refuses it there.
* A key a test helper takes as a parameter, when the helper sits in a test
  file or a test directory (nothing outside the repository imports it) and
  every mention of it in the checkout is its declaration, a plain import or
  re-export, or a direct call. The keys are then the string literals its
  callers pass.

A string literal is a key too, so the result is a set of literals and
whether something from outside joins them. Anything else (a call to a
function of the program, a concatenation, a ``let`` reassigned, a binding
the run cannot pin to one declaration) is unknown, and the write refuses as
before.
"""

from __future__ import annotations

import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import PurePosixPath

from tree_sitter import Node

from flag_cleanup import trusted_sources


@dataclass(frozen=True)
class Keys:
    """The keys an expression may be: ``literals``, and anything from outside
    the program when ``external``. With ``pieces``, a key may be any part of
    a literal (``'a=b'.split('=')``)."""

    literals: frozenset[str] = frozenset()
    external: bool = False
    pieces: bool = False

    def may_be(self, flag_key: str) -> bool:
        if self.pieces:
            return any(flag_key in literal for literal in self.literals)
        return flag_key in self.literals


_NONE = Keys()
_OUTSIDE = Keys(external=True)
#: How many hops a key is followed through, bindings and calls together.
_DEPTH = 24

_TRANSPARENT = frozenset(
    {"parenthesized_expression", "as_expression", "satisfies_expression", "non_null_expression", "type_assertion"}
)
#: String methods whose result holds only characters of their receiver.
_PIECES = frozenset(
    {"substring", "substr", "slice", "trim", "trimStart", "trimEnd", "toLowerCase", "toUpperCase",
     "toLocaleLowerCase", "toLocaleUpperCase", "at", "charAt"}
)
#: Array methods that hand their callback each element as its first argument.
_ITERATORS = frozenset({"every", "some", "forEach", "map", "filter", "find", "findIndex", "flatMap", "findLast"})
#: Array methods that change the array.
_MUTATORS = frozenset({"push", "unshift", "splice", "fill", "copyWithin", "sort", "reverse", "pop", "shift"})
_LOCATION_PARTS = frozenset({"search", "hash", "href", "pathname", "host", "hostname", "origin", "port", "protocol"})
_STORAGES = frozenset({"localStorage", "sessionStorage"})
_SCOPES = frozenset(
    {"program", "statement_block", "arrow_function", "function_declaration", "function_expression", "function",
     "generator_function", "generator_function_declaration", "method_definition", "for_in_statement",
     "for_statement", "catch_clause", "class_body"}
)
_FUNCTIONS = frozenset(
    {"arrow_function", "function_declaration", "function_expression", "function", "generator_function",
     "generator_function_declaration", "method_definition"}
)
_NAMED_ELSEWHERE = frozenset(
    {"function_declaration", "generator_function_declaration", "class_declaration", "import_specifier",
     "namespace_import", "import_clause", "export_specifier", "type_alias_declaration", "interface_declaration",
     "enum_declaration", "internal_module"}
)
#: Directories and file names that hold tests and their support code.
_TEST_PARTS = frozenset({"test", "tests", "__tests__", "__mocks__", "spec", "testing", "test-utils", "testutils"})
_TEST_NAME = re.compile(r"\.(?:test|spec)\.[^.]+$|^test-utils\.[^.]+$")


def _text(node: Node) -> str:
    return node.text.decode("utf-8")


def _walk(node: Node) -> Iterator[Node]:
    stack = [node]
    while stack:
        current = stack.pop()
        yield current
        stack.extend(current.children)


def _strip(node: Node | None) -> Node | None:
    while node is not None and node.type in _TRANSPARENT and node.named_children:
        node = node.named_children[0]
    return node


def _contains(outer: Node, inner: Node) -> bool:
    return outer.start_byte <= inner.start_byte and inner.end_byte <= outer.end_byte


def _union(*found: Keys | None) -> Keys | None:
    if any(k is None for k in found):
        return None
    keys = [k for k in found if k is not None]
    return Keys(
        frozenset().union(*(k.literals for k in keys)),
        any(k.external for k in keys),
        any(k.pieces for k in keys),
    )


def is_test_support(path: str, repo_dir: str) -> bool:
    """A test file, or a file under a test directory of the checkout."""
    try:
        relative = PurePosixPath(path).relative_to(PurePosixPath(repo_dir))
    except ValueError:
        relative = PurePosixPath(path)
    return bool(_TEST_NAME.search(relative.name)) or any(part in _TEST_PARTS for part in relative.parts[:-1])


class KeySources:
    """Follows computed keys through the files of one checkout.

    ``code`` maps every code file the run reads to its text; ``parse`` gives a
    file's tree (cached by the caller).
    """

    def __init__(self, repo_dir: str, code: Mapping[str, str], parse) -> None:
        self._repo_dir = repo_dir
        self._code = code
        self._parse = parse
        self._callers: dict[str, list[tuple[str, Node]] | None] = {}

    # --- Entry ---------------------------------------------------------------

    def keys(self, index: Node, path: str) -> Keys | None:
        """The keys ``index`` (a subscript's index) may be, or ``None``."""
        return self._string(index, path, _DEPTH)

    # --- Strings -------------------------------------------------------------

    def _string(self, node: Node | None, path: str, depth: int) -> Keys | None:
        node = _strip(node)
        if node is None or depth <= 0:
            return None
        kind = node.type
        if kind == "string":
            if any(c.type == "escape_sequence" for c in _walk(node)):
                return None
            return Keys(frozenset({_text(node)[1:-1]}))
        if kind == "template_string":
            if any(c.type == "template_substitution" for c in node.named_children):
                return None
            return Keys(frozenset({_text(node)[1:-1]}))
        if kind == "number":
            return Keys(frozenset({_text(node)}))
        if kind == "identifier":
            return self._binding(node, path, "string", depth - 1)
        if kind == "member_expression":
            return _OUTSIDE if self._outside_member(node, path) else None
        if kind == "subscript_expression":
            obj = _strip(node.child_by_field_name("object"))
            return _OUTSIDE if obj is not None and _text(obj) == "process.env" and not self._shadowed(path, "process") else None
        if kind in ("binary_expression",) and any(c.type in ("||", "??") for c in node.children):
            return _union(
                self._string(node.child_by_field_name("left"), path, depth - 1),
                self._string(node.child_by_field_name("right"), path, depth - 1),
            )
        if kind == "ternary_expression":
            return _union(
                self._string(node.child_by_field_name("consequence"), path, depth - 1),
                self._string(node.child_by_field_name("alternative"), path, depth - 1),
            )
        if kind == "call_expression":
            return self._string_call(node, path, depth)
        return None

    def _string_call(self, call: Node, path: str, depth: int) -> Keys | None:
        callee = _strip(call.child_by_field_name("function"))
        if callee is None:
            return None
        if callee.type == "identifier" and _text(callee) in ("decodeURIComponent", "decodeURI", "String"):
            args = call.child_by_field_name("arguments")
            named = args.named_children if args is not None else []
            if len(named) == 1 and not self._shadowed(path, _text(callee)):
                return self._string(named[0], path, depth - 1)
            return None
        if callee.type != "member_expression":
            return None
        receiver = _strip(callee.child_by_field_name("object"))
        method = callee.child_by_field_name("property")
        if receiver is None or method is None:
            return None
        name = _text(method)
        if name in _PIECES:
            found = self._string(receiver, path, depth - 1)
            return None if found is None else Keys(found.literals, found.external, pieces=True)
        if name == "getItem" and self._storage(receiver, path):
            return _OUTSIDE
        if name == "get" and self._search_params(receiver, path, depth - 1):
            return _OUTSIDE
        if (_text(receiver).replace(" ", ""), name) in trusted_sources.declared() and self._imported(receiver, path):
            return _OUTSIDE
        return None

    def _imported(self, receiver: Node, path: str) -> bool:
        """Whether the first name of ``receiver`` is bound in the file by an
        import and by nothing else (no local, parameter or second binding)."""
        first = _text(receiver).replace(" ", "").split(".")[0]
        if not re.fullmatch(r"[A-Za-z_$][\w$]*", first):
            return False
        source = self._code.get(path)
        if source is None or first not in source:
            return False
        bound = [
            n for n in _walk(self._parse(path))
            if n.type in ("identifier", "shorthand_property_identifier_pattern") and _text(n) == first
            and (n.type != "identifier" or _declares(n))
        ]
        bound = [n for n in bound if not _aliased_away(n)]
        return bool(bound) and all(
            n.parent is not None and n.parent.type in ("import_clause", "import_specifier", "namespace_import")
            and _is_the_export(n)
            for n in bound
        )

    def _outside_member(self, node: Node, path: str) -> bool:
        """``window.location.search``, ``location.hash``, ``document.URL``,
        ``process.env.NAME``: text the program does not choose."""
        parts = _text(node).replace(" ", "").split(".")
        if any(not re.fullmatch(r"[A-Za-z_$][\w$]*", p) for p in parts):
            return False
        if self._shadowed(path, parts[0]):
            return False
        if parts[:2] == ["process", "env"] and len(parts) == 3:
            return True
        if parts[0] == "window":
            parts = parts[1:]
        if parts[:1] == ["document"] and parts[1:] in (["URL"], ["cookie"]):
            return True
        if parts[:1] == ["document"]:
            parts = parts[1:]
        return len(parts) == 2 and parts[0] == "location" and parts[1] in _LOCATION_PARTS

    def _storage(self, node: Node, path: str) -> bool:
        parts = _text(node).replace(" ", "").split(".")
        if parts[0] == "window":
            parts = parts[1:]
        return len(parts) == 1 and parts[0] in _STORAGES and not self._shadowed(path, _text(node).split(".")[0])

    def _search_params(self, node: Node | None, path: str, depth: int) -> bool:
        """Whether ``node`` is a ``URLSearchParams`` the file builds."""
        node = _strip(node)
        if node is None or depth <= 0:
            return False
        if node.type == "new_expression":
            constructor = node.child_by_field_name("constructor")
            return (
                constructor is not None and _text(constructor) == "URLSearchParams"
                and not self._shadowed(path, "URLSearchParams")
            )
        if node.type == "identifier":
            declaring = self._declaring(node, path)
            if declaring is None or declaring.parent is None or declaring.parent.type != "variable_declarator":
                return False
            return self._search_params(declaring.parent.child_by_field_name("value"), path, depth - 1)
        return False

    # --- Arrays (the keys are their elements) ----------------------------------

    def _array(self, node: Node | None, path: str, depth: int) -> Keys | None:
        node = _strip(node)
        if node is None or depth <= 0:
            return None
        if node.type == "array":
            found: list[Keys | None] = []
            for element in node.named_children:
                if element.type == "spread_element":
                    found.append(self._array(element.named_children[0] if element.named_children else None, path, depth - 1))
                else:
                    found.append(self._string(element, path, depth - 1))
            return _union(*found) if found else _NONE
        if node.type == "identifier":
            return self._binding(node, path, "array", depth - 1)
        if node.type == "binary_expression" and any(c.type in ("||", "??") for c in node.children):
            return _union(
                self._array(node.child_by_field_name("left"), path, depth - 1),
                self._array(node.child_by_field_name("right"), path, depth - 1),
            )
        if node.type == "call_expression":
            callee = _strip(node.child_by_field_name("function"))
            if callee is not None and callee.type == "member_expression":
                receiver = callee.child_by_field_name("object")
                method = callee.child_by_field_name("property")
                name = _text(method) if method is not None else ""
                if name == "split":
                    found_string = self._string(receiver, path, depth - 1)
                    return None if found_string is None else Keys(found_string.literals, found_string.external, True)
                if name in ("getAll", "keys", "values") and self._search_params(receiver, path, depth - 1):
                    return _OUTSIDE
        return None

    # --- Bindings --------------------------------------------------------------

    def _binding(self, identifier: Node, path: str, kind: str, depth: int) -> Keys | None:
        declaring = self._declaring(identifier, path)
        if declaring is None or depth <= 0:
            return None
        parent = declaring.parent
        if parent is None:
            return None
        if parent.type == "variable_declarator" and parent.child_by_field_name("name") == declaring:
            value = parent.child_by_field_name("value")
            return self._string(value, path, depth) if kind == "string" else self._array(value, path, depth)
        if parent.type == "array_pattern" and kind == "string":
            holder = parent.parent
            if holder is not None and holder.type == "variable_declarator" and holder.child_by_field_name("name") == parent:
                return self._array(holder.child_by_field_name("value"), path, depth)
            return None
        if parent.type == "for_in_statement" and parent.child_by_field_name("left") == declaring and kind == "string":
            if not any(c.type == "of" for c in parent.children):
                return None
            return self._array(parent.child_by_field_name("right"), path, depth)
        return self._parameter(declaring, path, kind, depth)

    def _declaring(self, identifier: Node, path: str) -> Node | None:
        """The one node declaring ``identifier`` where it is used, when it is
        a ``const``, or a ``let`` or parameter nothing assigns; else ``None``."""
        name = _text(identifier)
        root = self._root_of(identifier)
        best: tuple[int, Node, Node] | None = None
        tied = False
        for node in _walk(root):
            if node.type not in ("identifier", "shorthand_property_identifier_pattern") or _text(node) != name:
                continue
            if not _declares(node):
                continue
            scope = _scope_of(node)
            if scope is None or not _contains(scope, identifier):
                continue
            size = scope.end_byte - scope.start_byte
            if best is None or size < best[0]:
                best, tied = (size, node, scope), False
            elif size == best[0]:
                tied = True
        if best is None or tied:
            return None
        _size, declaring, scope = best
        parent = declaring.parent
        if parent is not None and parent.type in _NAMED_ELSEWHERE:
            return None
        declaration = _declaration_of(declaring)
        if declaration is not None and declaration.type == "variable_declaration":
            return None  # `var`: hoisted, and may be assigned anywhere in its function
        if declaration is None or not any(c.type == "const" for c in declaration.children):
            if _assigned(scope, name):
                return None
        return declaring

    def _root_of(self, node: Node) -> Node:
        while node.parent is not None:
            node = node.parent
        return node

    def _shadowed(self, path: str, name: str) -> bool:
        """Whether the file declares or imports ``name`` itself."""
        source = self._code.get(path)
        if source is None or name not in source:
            return False
        root = self._parse(path)
        return any(
            n.type in ("identifier", "type_identifier", "shorthand_property_identifier_pattern")
            and _text(n) == name and (_declares(n) or (n.parent is not None and n.parent.type in _NAMED_ELSEWHERE))
            for n in _walk(root)
        )

    # --- Parameters --------------------------------------------------------------

    def _parameter(self, declaring: Node, path: str, kind: str, depth: int) -> Keys | None:
        """A parameter, or a property destructured from one: what every call
        of its function passes there."""
        prop: str | None = None
        default: Node | None = None
        node = declaring
        if node.type == "shorthand_property_identifier_pattern":
            prop, node = _text(node), node.parent
        elif node.parent is not None and node.parent.type == "pair_pattern":
            key = node.parent.child_by_field_name("key")
            if key is None or key.type != "property_identifier":
                return None
            prop, node = _text(key), node.parent.parent
        if node is not None and node.type == "object_assignment_pattern":
            default = node.child_by_field_name("right")
            node = node.parent
        if prop is not None and (node is None or node.type != "object_pattern"):
            return None
        holder = node.parent if node is not None else None
        if holder is not None and holder.type in ("required_parameter", "optional_parameter"):
            node, holder = holder, holder.parent
        function = None
        position = 0
        if holder is not None and holder.type == "formal_parameters":
            position = [c.id for c in holder.named_children].index(node.id) if node.id in [c.id for c in holder.named_children] else -1
            function = holder.parent
        elif holder is not None and holder.type == "arrow_function" and holder.child_by_field_name("parameter") == node:
            function = holder
        if function is None or function.type not in _FUNCTIONS or position < 0:
            return None
        if any(c.type in ("rest_pattern",) for c in (holder.named_children if holder.type == "formal_parameters" else [])):
            return None
        own_default = _union(self._value(default, path, kind, depth - 1)) if default is not None else _NONE
        if own_default is None:
            return None

        # A callback: of a URLSearchParams' `forEach`, or an array's iterator.
        if function.parent is not None and function.parent.type == "arguments" and prop is None:
            call = function.parent.parent
            callee = _strip(call.child_by_field_name("function")) if call is not None else None
            if callee is not None and callee.type == "member_expression" and function.parent.named_children[:1] == [function]:
                receiver = callee.child_by_field_name("object")
                method = _text(callee.child_by_field_name("property") or callee)
                if method == "forEach" and position in (0, 1) and kind == "string" and self._search_params(receiver, path, depth - 1):
                    return _OUTSIDE
                if method in _ITERATORS and position == 0 and kind == "string":
                    return self._array_receiver(receiver, path, depth - 1)
            return None

        # A named test helper: what each of its calls passes.
        name = _function_name(function)
        if name is None:
            return None
        calls = self._calls(name, path)
        if calls is None:
            return None
        found: list[Keys | None] = [own_default]
        for caller_path, call in calls:
            args = call.child_by_field_name("arguments")
            named = args.named_children if args is not None else []
            if any(a.type == "spread_element" for a in named):
                return None
            if position >= len(named):
                continue
            argument = _strip(named[position])
            if prop is None:
                found.append(self._value(argument, caller_path, kind, depth - 1))
                continue
            if argument is None or argument.type != "object":
                return None
            value: Node | None = None
            for pair in argument.named_children:
                if pair.type == "pair":
                    key = pair.child_by_field_name("key")
                    if key is None or key.type not in ("property_identifier", "string"):
                        return None
                    if (_text(key) if key.type == "property_identifier" else _text(key)[1:-1]) == prop:
                        value = pair.child_by_field_name("value")
                elif pair.type == "shorthand_property_identifier":
                    if _text(pair) == prop:
                        return None
                else:
                    return None  # a spread or a method could hold the property
            if value is not None:
                found.append(self._value(value, caller_path, kind, depth - 1))
        return _union(*found)

    def _array_receiver(self, receiver: Node | None, path: str, depth: int) -> Keys | None:
        """The elements of an array an iterator runs over. A ``const`` array of
        the file must not be changed or handed anywhere else."""
        receiver = _strip(receiver)
        if receiver is not None and receiver.type == "identifier":
            declaring = self._declaring(receiver, path)
            if declaring is None or not self._kept_whole(declaring, path):
                return None
        return self._array(receiver, path, depth)

    def _kept_whole(self, declaring: Node, path: str) -> bool:
        """Whether every mention of an array binding only reads it."""
        name = _text(declaring)
        statement = _declaration_of(declaring)
        if statement is None or statement.parent is None or statement.parent.type == "export_statement":
            return False
        for node in _walk(self._root_of(declaring)):
            if node.type not in ("identifier", "shorthand_property_identifier") or _text(node) != name or node == declaring:
                continue
            parent = node.parent
            if parent is None or parent.type != "member_expression" or parent.child_by_field_name("object") != node:
                return False
            method = parent.child_by_field_name("property")
            if method is None or _text(method) in _MUTATORS:
                return False
        return True

    def _value(self, node: Node | None, path: str, kind: str, depth: int) -> Keys | None:
        return self._string(node, path, depth) if kind == "string" else self._array(node, path, depth)

    def _calls(self, name: str, path: str) -> list[tuple[str, Node]] | None:
        """Every call of the test helper ``name`` declared in ``path``, when
        every mention of the name in the checkout is accounted for."""
        if not is_test_support(path, self._repo_dir):
            return None
        key = f"{path}\0{name}"
        if key in self._callers:
            return self._callers[key]
        calls: list[tuple[str, Node]] | None = []
        declared = 0
        for other, source in self._code.items():
            if name not in source:
                continue
            for node in _walk(self._parse(other)):
                if node.type not in ("identifier", "property_identifier", "shorthand_property_identifier",
                                     "shorthand_property_identifier_pattern", "type_identifier") or _text(node) != name:
                    continue
                parent = node.parent
                if parent is None:
                    calls = None
                    break
                if parent.type in ("import_specifier", "export_specifier"):
                    if parent.child_by_field_name("alias") is not None:
                        calls = None
                        break
                    continue
                if parent.type == "call_expression" and parent.child_by_field_name("function") == node:
                    calls.append((other, parent))
                    continue
                if parent.type in ("variable_declarator", "function_declaration") and parent.child_by_field_name("name") == node:
                    declared += 1
                    if other != path:
                        calls = None
                        break
                    continue
                calls = None
                break
            if calls is None:
                break
        if declared != 1:
            calls = None
        self._callers[key] = calls
        return calls


def _aliased_away(node: Node) -> bool:
    """``store`` in ``import { store as s }``: the imported name, which binds nothing here."""
    spec = node.parent
    return (
        spec is not None and spec.type == "import_specifier"
        and spec.child_by_field_name("alias") is not None
        and spec.child_by_field_name("alias").id != node.id
    )


def _is_the_export(node: Node) -> bool:
    """A binding that IS the module's export of that name: not ``import { evil as store }``."""
    spec = node.parent
    if spec is None or spec.type != "import_specifier":
        return True
    name, alias = spec.child_by_field_name("name"), spec.child_by_field_name("alias")
    return alias is None or name is None or _text(name) == _text(node)


def _declares(node: Node) -> bool:
    parent = node.parent
    if parent is None:
        return False
    kind = parent.type
    if kind == "variable_declarator":
        return parent.child_by_field_name("name") == node
    if kind in ("array_pattern", "object_pattern", "formal_parameters", "rest_pattern"):
        return True
    if kind == "pair_pattern":
        return parent.child_by_field_name("value") == node
    if kind in ("assignment_pattern", "object_assignment_pattern"):
        return parent.child_by_field_name("left") == node
    if kind in ("required_parameter", "optional_parameter"):
        return parent.child_by_field_name("pattern") == node
    if kind == "arrow_function":
        return parent.child_by_field_name("parameter") == node
    if kind == "for_in_statement":
        return parent.child_by_field_name("left") == node
    if kind == "catch_clause":
        return parent.child_by_field_name("parameter") == node
    if kind in _NAMED_ELSEWHERE:
        return parent.child_by_field_name("name") == node or kind in ("import_specifier", "namespace_import", "import_clause")
    return False


def _scope_of(node: Node) -> Node | None:
    """The scope a declaring identifier's binding lives in."""
    ancestor = node.parent
    if ancestor is not None and ancestor.type in _NAMED_ELSEWHERE:
        ancestor = ancestor.parent
    while ancestor is not None and ancestor.type not in _SCOPES:
        ancestor = ancestor.parent
    return ancestor


def _declaration_of(node: Node) -> Node | None:
    """The ``lexical_declaration`` (``const``/``let``) or ``variable_declaration``
    (``var``) holding a declaring identifier, or the ``for`` header's kind."""
    ancestor = node.parent
    while ancestor is not None:
        if ancestor.type in ("lexical_declaration", "variable_declaration"):
            return ancestor
        if ancestor.type == "for_in_statement":
            return ancestor if any(c.type == "const" for c in ancestor.children) else None
        if ancestor.type in _SCOPES or ancestor.type in ("formal_parameters", "required_parameter", "optional_parameter"):
            return None
        ancestor = ancestor.parent
    return None


def _assigned(scope: Node, name: str) -> bool:
    for node in _walk(scope):
        if node.type in ("assignment_expression", "augmented_assignment_expression"):
            left = _strip(node.child_by_field_name("left"))
            if left is not None and (
                (left.type == "identifier" and _text(left) == name)
                or (left.type in ("array_pattern", "object_pattern") and any(_text(n) == name for n in _walk(left)))
            ):
                return True
        if node.type == "update_expression":
            argument = _strip(node.child_by_field_name("argument"))
            if argument is not None and argument.type == "identifier" and _text(argument) == name:
                return True
    return False


def _function_name(function: Node) -> str | None:
    if function.type in ("function_declaration", "generator_function_declaration"):
        name = function.child_by_field_name("name")
        return _text(name) if name is not None else None
    parent = function.parent
    if parent is not None and parent.type == "variable_declarator" and parent.child_by_field_name("value") == function:
        name = parent.child_by_field_name("name")
        declaration = _declaration_of(name) if name is not None else None
        if name is not None and name.type == "identifier" and declaration is not None and any(
            c.type == "const" for c in declaration.children
        ):
            return _text(name)
    return None
