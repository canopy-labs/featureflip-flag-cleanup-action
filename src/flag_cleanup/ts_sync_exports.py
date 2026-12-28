"""Whether what a ``trusted-accessors`` entry names is one synchronous function.

The customer vouches that no *other* declaration matters, not that their own
is what it plainly is not. So the entry is followed to its one declaration: a
function, a method, a function-valued ``const``, or the signature a declared
type gives it. One that is ``async``, a generator or typed as a Promise, one
that is written again, or one nothing can be followed to is not trusted, and
the reason is reported.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import TYPE_CHECKING

from tree_sitter import Node

from flag_cleanup import source_index, ts_new, ts_scope
from flag_cleanup.ts_trusted_reads import (
    _CLASSES, _FUNCTIONS, _bare, _constant, _module_exports, _test_file, _text, _walk, _written,
)

if TYPE_CHECKING:
    from flag_cleanup.ts_trusted_reads import Resolver

_CASTS = frozenset({"as_expression", "satisfies_expression"})
_PLAIN_TYPES = re.compile(r"\A\s*(?:boolean|string|number|undefined|null|true|false|'[^']*'|\"[^\"]*\"|\d+|\s|\||\(|\))+\s*\Z")
_DEPTH = 10


class _Doubt(Exception):
    pass


def doubt(resolver: Resolver, module: str, path: tuple[str, ...]) -> str:
    """Why the declaration at ``path`` of ``module`` is no one synchronous
    function; empty when it is."""
    try:
        _Follow(resolver).entry(module, path)
    except _Doubt as why:
        return str(why)
    return ""


class _Follow:
    def __init__(self, resolver: Resolver) -> None:
        self.resolver, self.files = resolver, resolver.files

    def entry(self, module: str, path: tuple[str, ...]) -> None:
        node, file = self._export(module, path[0], 0)
        typed = False
        for index, step in enumerate(path[1:], 1):
            if typed:
                node, file = self._result(node, file) if step == "()" else self._type_member(node, step, file, 0)
            elif step == "()":
                node, file, typed = self._returned(node, file)
            elif node.type in _CLASSES:
                if index == len(path) - 1:
                    self._not_overridden(node, step, file)
                node = self._class_member(node, step)
            else:
                node, file = self._member(node, step, file, 0)
        (self._sync_type if typed else self._sync)(node, path[-1])

    # --- values ----------------------------------------------------------------------

    def _export(self, module: str, name: str, depth: int) -> tuple[Node, ts_scope.File]:
        """The value ``module`` exports as ``name``."""
        if depth > _DEPTH:
            raise _Doubt(f"`{name}` is re-exported through too many files")
        module, spelled = self.resolver.canonical((module, (name,)))
        name = spelled[0]
        file = self.files.file(module)
        if file is None or file.root.has_error:
            raise _Doubt(f"the file that declares `{name}` does not parse")
        found = _exported_values(file.root, name)
        if len(found) != 1:
            raise _Doubt(f"`{name}` is exported {'more than once' if found else 'in a way that cannot be followed'}")
        return self._value(found[0], file, depth + 1)

    def _value(self, node: Node | None, file: ts_scope.File, depth: int) -> tuple[Node, ts_scope.File]:
        """The function, class or object literal ``node`` is."""
        node = _bare(node)
        while node is not None and node.type in _CASTS:
            node = _bare(node.named_children[0])
        if node is None or depth > _DEPTH:
            raise _Doubt("it cannot be followed to a declaration")
        if node.type in _FUNCTIONS or node.type in _CLASSES or node.type == "object":
            if node.type.endswith("_declaration") and node.child_by_field_name("name") is not None:
                self._once(node.child_by_field_name("name"), file)
            return node, file
        if node.type == "variable_declarator":
            _not_promise(node, _text(node.child_by_field_name("name")))
            self._once(node.child_by_field_name("name"), file)
            return self._value(node.child_by_field_name("value"), file, depth + 1)
        if node.type == "member_expression":
            if _text(node.child_by_field_name("object")) in ("exports", "module.exports"):
                return self._export(file.path, _text(node.child_by_field_name("property")), depth + 1)
            held, home = self._value(node.child_by_field_name("object"), file, depth + 1)
            name = _text(node.child_by_field_name("property"))
            return (self._class_member(held, name), home) if held.type in _CLASSES else self._member(held, name, home, depth)
        if node.type in ("identifier", "shorthand_property_identifier"):
            bound = file.binding(_text(node))
            if bound is None:
                raise _Doubt(f"`{_text(node)}` is not declared once in its file")
            imported = file.import_of(_text(node))
            if imported is not None and imported.module is not None and imported.imported not in (None, "="):
                return self._export(str(Path(imported.module).resolve()), imported.imported, depth + 1)
            holder = bound.parent
            if holder is not None and holder.child_by_field_name("name") == bound and (
                holder.type in _FUNCTIONS or holder.type in _CLASSES or holder.type == "variable_declarator"
            ):
                self._once(bound, file)
                return self._value(holder, file, depth + 1)
        raise _Doubt(f"`{ts_new.plain(_text(node))[:60]}` is no function declaration, so it cannot be followed")

    @staticmethod
    def _once(bound: Node | None, file: ts_scope.File) -> None:
        name = _text(bound)
        for node in _walk(file.root):
            if node.type in ("identifier", "shorthand_property_identifier_pattern") and _text(node) == name and node != bound:
                if _written(node) and node.parent.type != "pair_pattern" or _pattern_write(node):
                    raise _Doubt(f"`{name}` is written again on line {node.start_point[0] + 1}")
        if len(ts_scope.bindings(file.root, name)) != 1:
            raise _Doubt(f"`{name}` is declared more than once in its file")

    def _member(self, node: Node, name: str, file: ts_scope.File, depth: int) -> tuple[Node, ts_scope.File]:
        if node.type != "object":
            raise _Doubt(f"`{name}` is a member of something other than an object literal or a class")
        found: list[Node] = []
        for part in node.named_children:
            if part.type == "comment":
                continue
            label = part.child_by_field_name("key") or part.child_by_field_name("name") or part
            if label.type not in ("property_identifier", "string", "number", "shorthand_property_identifier"):
                raise _Doubt(f"the object `{name}` is read from has a spread or a computed key")
            if _text(label).strip("'\"") == name:
                found.append(part)
        if len(found) != 1 or any(c.type in ("get", "set") for c in found[0].children):
            raise _Doubt(f"`{name}` is not declared once, as a function, in its object")
        for other in _walk(file.root):
            if other.type == "member_expression" and _text(other.child_by_field_name("property")) == name and _written(other):
                raise _Doubt(f"a `{name}` is written again on line {other.start_point[0] + 1} of its file")
        part = found[0]
        return self._value(part.child_by_field_name("value") if part.type == "pair" else part, file, depth + 1)

    # --- classes ---------------------------------------------------------------------

    @staticmethod
    def _class_member(holder: Node, name: str) -> Node:
        body = holder.child_by_field_name("body")
        found = [
            m for m in (body.named_children if body is not None else [])
            if _text(m.child_by_field_name("name") or m.child_by_field_name("property")) == name
        ]
        for member in found:
            _not_promise(member, name)
        real = [m for m in found if m.type != "method_signature"]
        if len(real) != 1 or any(c.type in ("get", "set", "decorator") for c in real[0].children):
            raise _Doubt(f"its class does not declare `{name}` once, as a method")
        value = _bare(real[0].child_by_field_name("value"))
        if real[0].type in _FUNCTIONS:
            return real[0]
        if value is None or value.type not in _FUNCTIONS:
            raise _Doubt(f"its class gives `{name}` no function that can be followed")
        return value

    def _not_overridden(self, holder: Node, member: str, home: ts_scope.File) -> None:
        """Refuse a member another class of the repository, below this one or
        that may be, declares as well: a receiver of the declared type can be
        any of them."""
        from flag_cleanup.ts_test_files import SUFFIXES, only_a_test

        name = _text(holder.child_by_field_name("name"))
        names, tests = {name}, {}
        while True:
            before = set(names)
            for source in source_index.files(self.resolver.root, SUFFIXES):
                if not str(source.path).endswith(ts_scope.FAMILY_EXTENSIONS):
                    continue
                try:
                    text = source.path.read_text(encoding="utf-8")
                except (OSError, UnicodeDecodeError):
                    continue
                if not re.search(r"\b(?:extends|implements)\b", text) or member not in text and not any(n in text for n in names):
                    continue
                file = self.files.file(source.resolved)
                if file is None:
                    continue
                aliases = names | {i.local for i in file.imports if i.imported in names or i.imported in ("default", "=", None)
                                   and i.module is not None and str(Path(i.module).resolve()) == home.path}
                for other in _walk(file.root):
                    if other.type not in _CLASSES or other == holder and file.path == home.path:
                        continue
                    heritage = [c for c in other.named_children if c.type == "class_heritage"]
                    if not heritage:
                        continue
                    spelled = {_text(n) for n in _walk(heritage[0]) if n.type.endswith("identifier")}
                    below = bool(spelled & aliases)
                    base = next((n for n in _walk(heritage[0]) if n.type == "identifier"), None)
                    mixin = base is not None and file.import_of(_text(base)) is None and _is_parameter(file, _text(base))
                    if not (below or mixin):
                        continue
                    body = other.child_by_field_name("body")
                    declares = any(
                        _text(m.child_by_field_name("name") or m.child_by_field_name("property")) == member
                        or (m.child_by_field_name("name") or m).type == "computed_property_name"
                        for m in (body.named_children if body is not None else [])
                    )
                    if declares and not only_a_test(source.resolved, self.resolver.root, tests):
                        raise _Doubt(f"another class that may stand for `{name}` declares `{member}` too ({source.path.name}:{other.start_point[0] + 1})")
                    if below:
                        own = other.child_by_field_name("name") or (
                            other.parent.child_by_field_name("name")
                            if other.parent is not None and other.parent.type == "variable_declarator" else None
                        )
                        if own is not None:
                            names.add(_text(own))
            if names == before:
                return

    # --- calls and types ---------------------------------------------------------------

    def _returned(self, function: Node, file: ts_scope.File) -> tuple[Node, ts_scope.File, bool]:
        """What calling ``function`` gives: a value, or (True) a type."""
        self._sync(function, "the function it is read from")
        rtype = function.child_by_field_name("return_type")
        if rtype is not None and rtype.named_children:
            return rtype.named_children[0], file, True
        body = function.child_by_field_name("body")
        returns = [body] if body is not None and body.type != "statement_block" else [
            next((c for c in r.named_children if c.type != "comment"), None) for r in _returns(body)
        ]
        if len(returns) != 1 or returns[0] is None:
            raise _Doubt("what the function it is read from returns cannot be told")
        value = _bare(returns[0])
        if value is not None and value.type in _CASTS and len(value.named_children) == 2:
            return value.named_children[1], file, True
        node, home = self._value(value, file, 0)
        return node, home, False

    def _type_member(self, node: Node, name: str, file: ts_scope.File, depth: int) -> tuple[Node, ts_scope.File]:
        found = self._type_members(node, name, file, depth)
        if len(found) != 1:
            raise _Doubt(f"its declared type does not give `{name}` once")
        return found[0]

    def _type_members(self, node: Node, name: str, file: ts_scope.File, depth: int) -> list[tuple[Node, ts_scope.File]]:
        """Every signature a type gives ``name``; refuses a type, or a part of
        an intersection, that cannot be read."""
        if depth > _DEPTH:
            raise _Doubt("its declared type cannot be followed")
        if node.type == "parenthesized_type":
            return self._type_members(node.named_children[0], name, file, depth + 1)
        if node.type == "intersection_type":
            return [f for part in node.named_children for f in self._type_members(part, name, file, depth + 1)]
        if node.type in ("object_type", "interface_body"):
            found: list[tuple[Node, ts_scope.File]] = []
            for part in node.named_children:
                if part.type == "comment":
                    continue
                label = part.child_by_field_name("name")
                if part.type not in ("property_signature", "method_signature") or label is None or (
                    label.type not in ("property_identifier", "string")
                ):
                    raise _Doubt("its declared type has a member this cannot read")
                if _text(label).strip("'\"") == name:
                    typed = part.child_by_field_name("type")
                    found.append((part if part.type == "method_signature" else typed.named_children[0] if typed is not None else part, file))
            return found
        if node.type == "type_query" or node.type == "type_identifier":
            named = next((n for n in _walk(node) if n.type in ("identifier", "type_identifier")), None)
            if named is not None and (node.type == "type_identifier" or _text(node).split() == ["typeof", _text(named)]):
                return self._declared(_text(named), name, file, depth, node.type == "type_query")
        raise _Doubt(f"its declared type `{ts_new.plain(_text(node))[:60]}` cannot be followed")

    def _declared(self, spelled: str, name: str, file: ts_scope.File, depth: int, value: bool) -> list[tuple[Node, ts_scope.File]]:
        hits = [i for i in file.imports if i.local == spelled]
        if hits:
            if len(hits) != 1 or hits[0].module is None or hits[0].imported in (None, "="):
                raise _Doubt(f"the type `{spelled}` cannot be followed")
            module, path = self.resolver.canonical((str(Path(hits[0].module).resolve()), (hits[0].imported,)))
            home = self.files.file(module)
            if home is None or home.path == file.path:
                raise _Doubt(f"the type `{spelled}` cannot be followed")
            return self._declared(path[0], name, home, depth + 1, value)
        kinds = ("enum_declaration",) if value else ("interface_declaration", "type_alias_declaration")
        declarations = [
            d for s in file.root.named_children for d in [s.child_by_field_name("declaration") or s]
            if d.type in kinds and _text(d.child_by_field_name("name")) == spelled
        ]
        if not declarations:
            raise _Doubt(f"the type `{spelled}` cannot be followed")
        found: list[tuple[Node, ts_scope.File]] = []
        for declaration in declarations:
            if declaration.type == "enum_declaration":
                body = declaration.child_by_field_name("body")
                if any(_text(m.child_by_field_name("name") or m).strip("'\"") == name for m in body.named_children):
                    raise _Doubt(f"the enum `{spelled}` has a `{name}` too")
                continue
            if any(c.type == "extends_type_clause" for c in declaration.named_children):
                raise _Doubt(f"the interface `{spelled}` extends another")
            inner = declaration.child_by_field_name("body") or declaration.child_by_field_name("value")
            found += self._type_members(inner, name, file, depth + 1)
        return found

    def _result(self, node: Node, file: ts_scope.File) -> tuple[Node, ts_scope.File]:
        rtype = node.child_by_field_name("return_type")
        if node.type not in ("function_type", "method_signature") or rtype is None:
            raise _Doubt("its declared type does not say what it returns")
        return (rtype.named_children[0] if rtype.type == "type_annotation" else rtype), file

    # --- the answer ----------------------------------------------------------------------

    @staticmethod
    def _sync(node: Node, name: str) -> None:
        if node.type not in _FUNCTIONS:
            raise _Doubt(f"`{name}` is not declared as a function")
        _not_promise(node, name)
        if _returns_promise(node):
            raise _Doubt(f"`{name}` returns a Promise")

    def _sync_type(self, node: Node, name: str) -> None:
        rtype, _file = self._result(node, None)
        if not _PLAIN_TYPES.match(_text(rtype)):
            raise _Doubt(f"the declared type of `{name}` returns `{ts_new.plain(_text(rtype))[:60]}`, not a plain value")


def _not_promise(node: Node, name: str) -> None:
    from flag_cleanup import ts_async_reads

    value = _bare(node.child_by_field_name("value")) if node.type != "assignment_expression" else None
    for part in (node, value):
        if part is None:
            continue
        if part.type.startswith("generator_") or any(c.type == "*" for c in part.children):
            raise _Doubt(f"`{name}` is a generator")
        if any(c.type == "async" for c in part.children) or ts_async_reads._declares_promise(part):
            raise _Doubt(f"`{name}` is declared async, or as returning a Promise")


#: Calls whose result is a Promise whatever they are handed.
_PROMISES = re.compile(r"\A(?:Promise\.\w+|fetch|import)\Z|\.(?:then|catch|finally)\Z")


def _returns_promise(function: Node) -> bool:
    """Whether a body plainly returns a Promise, which its type leaves out."""
    body = function.child_by_field_name("body")
    if body is None:
        return False
    for value in [body] if body.type != "statement_block" else [c for r in _returns(body) for c in r.named_children[:1]]:
        value = _bare(value)
        called = value.child_by_field_name("function") if value is not None and value.type == "call_expression" else None
        if called is not None and _PROMISES.search(_text(called)) or value is not None and value.type == "new_expression" and (
            _text(value.child_by_field_name("constructor")) == "Promise"
        ):
            return True
    return False


def _pattern_write(node: Node) -> bool:
    """Whether ``node`` is a target of a destructuring assignment."""
    current = node.parent
    while current is not None and current.type in (
        "object_pattern", "array_pattern", "pair_pattern", "assignment_pattern", "object_assignment_pattern", "rest_pattern"
    ):
        node, current = current, current.parent
    return current is not None and current.type == "assignment_expression" and current.child_by_field_name("left") == node


def _returns(body: Node | None) -> list[Node]:
    found: list[Node] = []
    pending = [body] if body is not None else []
    while pending:
        node = pending.pop()
        if node.type == "return_statement":
            found.append(node)
        pending += [c for c in node.named_children if c.type not in _FUNCTIONS and c.type not in _CLASSES]
    return found


def _is_parameter(file: ts_scope.File, name: str) -> bool:
    for bound in ts_scope.bindings(file.root, name):
        current = bound.parent
        while current is not None and current.type not in ("statement_block", "program"):
            if current.type == "formal_parameters" or current.type == "arrow_function" and current.child_by_field_name(
                "parameter"
            ) == bound:
                return True
            current = current.parent
    return False


def _exported_values(root: Node, name: str) -> list[Node]:
    """Each value the module itself exports as ``name``."""
    found: list[Node] = []
    for statement in root.named_children:
        if statement.type == "export_statement":
            default = any(c.type == "default" for c in statement.children)
            declaration = statement.child_by_field_name("declaration")
            value = statement.child_by_field_name("value")
            if default:
                if name == "default":
                    found += [n for n in (declaration, value) if n is not None]
            elif declaration is not None:
                if declaration.type in ("lexical_declaration", "variable_declaration"):
                    found += [d for d in declaration.named_children
                              if d.type == "variable_declarator" and _text(d.child_by_field_name("name")) == name]
                elif _text(declaration.child_by_field_name("name")) == name:
                    if declaration.type == "function_signature":
                        _not_promise(declaration, name)
                    elif declaration.type != "interface_declaration":
                        found.append(declaration)
            elif statement.child_by_field_name("source") is None:
                for part in _walk(statement):
                    if part.type == "export_specifier" and _text(
                        part.child_by_field_name("alias") or part.child_by_field_name("name")
                    ).strip("'\"") == name:
                        found.append(part.child_by_field_name("name"))
    whole = 0
    for node in _walk(root):
        if node.type != "assignment_expression":
            continue
        left, right = node.child_by_field_name("left"), node.child_by_field_name("right")
        if _module_exports(left):
            whole += 1
            if right.type != "object":
                continue
            for part in right.named_children:
                if part.type == "spread_element":
                    raise _Doubt("its module's exports are spread")
                label = part.child_by_field_name("key") or part.child_by_field_name("name") or part
                if part.type != "comment" and _text(label).strip("'\"") == name:
                    found.append(part.child_by_field_name("value") if part.type == "pair" else part)
        elif left is not None and left.type == "member_expression" and _text(left.child_by_field_name("property")) == name:
            if _text(left.child_by_field_name("object")) in ("exports", "module.exports"):
                found.append(right)
    if whole > 1:
        raise _Doubt("its module's exports are assigned more than once")
    return found
