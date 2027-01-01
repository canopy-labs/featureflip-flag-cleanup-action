"""A flag enum's entry read off an object whose declared type is the enum.

``ax.features.FollowSort`` reads ``Features.FollowSort`` when the type of
``ax`` declares ``features`` as ``typeof Features & { enabled(...): ... }``.
The declared type is taken at its word: a cast that lies about it gives a wrong
answer here as it does to the compiler. Everything else is resolved, and what
cannot be is no answer:

- ``ax`` is a parameter or a ``const`` with a type annotation, or a ``const``
  holding a call of one function of the repository whose return type, or only
  ``return ... as T``, names the type. Every binding of the name in the file
  must say the same enum, since the read is rewritten by its text;
- a name means what is in scope where it is spelled, a value after ``typeof``
  and a type anywhere else (:class:`_Names`). Anything but one import, or the
  declarations at the top of the file, is no answer; an import is followed only
  to what the module exports under that name (:class:`_Exports`);
- each step from there is a member the type declares once. Every declaration of
  a type's name is read, and one that is no plain interface or alias is no
  answer;
- the last type is ``typeof E``, alone or in an intersection, whose other parts
  do not declare the entry. ``E`` is one enum with all its declarations in one
  module;
- no file adds to a type on the way from outside, and none shows a copy or a
  write that may give the entry another value (:mod:`flag_cleanup.ts_enum_copies`).
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

from tree_sitter import Node

from flag_cleanup import source_index, ts_enum_copies, ts_scope
from flag_cleanup.ts_sync_exports import _Doubt, _Follow
from flag_cleanup.ts_trusted_reads import Resolver, _bare, _constant, _text, _walk

_TYPE_ONLY = frozenset({
    "type_parameter", "type_alias_declaration", "interface_declaration", "infer_type", "mapped_type_clause",
})
_CLASSES = frozenset({"class_declaration", "abstract_class_declaration"})
_IMPORTS = frozenset({
    "import_specifier", "namespace_import", "import_clause", "import_require_clause", "import_alias",
})
#: What declares both a type and a value.
_BOTH = _CLASSES | _IMPORTS | {"class", "enum_declaration", "internal_module", "module"}
#: Declarations whose own name belongs to the scope around them.
_NAMED_OUTSIDE = _BOTH - {"class"} | {
    "type_alias_declaration", "interface_declaration", "function_declaration", "generator_function_declaration",
    "function_signature",
}
_FUNCTIONS = frozenset({
    "function_declaration", "generator_function_declaration", "function_signature", "function_expression",
    "generator_function", "function", "arrow_function", "method_definition", "method_signature",
    "abstract_method_signature", "function_type", "constructor_type", "call_signature", "construct_signature",
})
_SCOPES = _FUNCTIONS | _CLASSES | {
    "class", "statement_block", "class_static_block", "catch_clause", "for_statement", "for_in_statement",
    "switch_body", "interface_declaration", "type_alias_declaration", "conditional_type", "object_type", "program",
}
#: How many names, files and aliases a type is followed through.
_DEPTH = 12

Typed = tuple[Node, ts_scope.File]


def _parts(node: Node) -> list[Node]:
    return [c for c in node.named_children if c.type != "comment"]


def _label(node: Node | None) -> str:
    """The name a member or an entry is declared under, as written."""
    if node is None or node.type not in ("property_identifier", "string") or "\\" in _text(node):
        raise _Doubt("a type or an enum has a member this cannot read")
    return _text(node).strip("'\"")


class _Names:
    """What each name of one file means where it is used."""

    def __init__(self, file: ts_scope.File) -> None:
        self.file = file
        #: ``name -> (declaration, scope, is a value, is a type)``
        self._bound: dict[str, list[tuple[Node, Node, bool, bool]]] = {}
        #: ``name -> every node binding it as a value``, for the receivers.
        self.values = ts_scope._collected(file.root, None)
        nodes = {n.id: n for found in self.values.values() for n in found}
        for node in _walk(file.root):
            if node.type == "infer_type" or node.type == "mapped_type_clause":
                nodes.update({c.id: c for c in node.named_children[:1]})
        for node in nodes.values():
            holder = node.parent
            is_type, is_both = holder.type in _TYPE_ONLY, holder.type in _BOTH
            self._bound.setdefault(_text(node), []).append(
                (holder, self._scope(node, holder), not is_type, is_type or is_both)
            )

    @staticmethod
    def _scope(node: Node, holder: Node) -> Node:
        """The part of the file in which the name bound at ``node`` holds."""
        at: Node | None = holder.parent if holder.type in _NAMED_OUTSIDE else holder
        above = holder
        while above is not None and above.type not in ("variable_declaration", "lexical_declaration", *_SCOPES):
            above = above.parent
        if above is not None and above.type == "variable_declaration":  # `var` holds in the whole function
            while at.type != "program" and at.type not in _FUNCTIONS:
                at = at.parent
            return at
        while at.type not in _SCOPES:
            at = at.parent
        return at

    def at_top(self, name: str) -> list[Node]:
        """Every declaration of ``name`` at the top of the file, of any kind."""
        return [d for d, scope, _value, _type in self._bound.get(name, ()) if scope.type == "program"]

    def meant(self, use: Node, value: bool) -> tuple[str, Node | None]:
        """The name spelled at ``use`` and the import that binds it, or
        ``None`` for a name the top of this file declares."""
        name = _text(use)
        seen = [
            (declaration, scope) for declaration, scope, is_value, is_type in self._bound.get(name, ())
            if (is_value if value else is_type)
            and scope.start_byte <= use.start_byte and use.end_byte <= scope.end_byte
        ]
        if not seen or any(scope.type != "program" for _declaration, scope in seen):
            raise _Doubt(f"`{name}` is not declared at the top of its file, or is another one in a part of it")
        return name, self.imported(name)

    def imported(self, name: str) -> Node | None:
        """The import that binds ``name`` at the top; refuses it beside any
        other declaration of the name."""
        found = self.at_top(name)
        imports = [d for d in found if d.type in _IMPORTS]
        if imports and len(found) != 1:
            raise _Doubt(f"`{name}` is imported and declared")
        return imports[0] if imports else None


class _Exports:
    """Follows a name to the file that declares it, only by what each module
    exports, and keeps every name on the way."""

    def __init__(self, root: str, files: ts_scope.Files) -> None:
        self.root, self.files = root, files
        self.names: set[str] = set()
        self._names_of: dict[str, _Names] = {}

    def of(self, file: ts_scope.File) -> _Names:
        if file.path not in self._names_of:
            self._names_of[file.path] = _Names(file)
        return self._names_of[file.path]

    def declared(self, use: Node, file: ts_scope.File, value: bool) -> tuple[str, ts_scope.File]:
        """The name and the file that declare what ``use`` names."""
        name, bound = self.of(file).meant(use, value)
        self.names.add(name)
        return (name, file) if bound is None else self._import(name, file, 0)

    def _import(self, local: str, file: ts_scope.File, depth: int) -> tuple[str, ts_scope.File]:
        hits = [i for i in file.imports if i.local == local]
        if len(hits) != 1 or not hits[0].top or hits[0].module is None or hits[0].imported in (None, "="):
            raise _Doubt(f"the import of `{local}` cannot be followed")
        return self.exported(hits[0].module, hits[0].imported, depth + 1)

    def exported(self, module: str, name: str, depth: int) -> tuple[str, ts_scope.File]:
        """What ``module`` exports as ``name``: exactly one thing."""
        file = self.files.file(module)
        if depth > _DEPTH or file is None or file.root.has_error:
            raise _Doubt(f"`{name}` is exported by a file that cannot be read")
        self.names.add(name)
        found: set[tuple[str | None, str]] = set()  # (module it is taken from, name there)
        stars: list[Node] = []
        for statement in file.root.named_children:
            if statement.type != "export_statement":
                continue
            source = statement.child_by_field_name("source")
            kinds = {c.type for c in statement.children}
            if "=" in kinds:
                raise _Doubt("a module exports one thing whole")
            if "*" in kinds:
                stars.append(source)
                continue
            for part in _parts(statement):
                if part.type == "export_clause":
                    for spec in _parts(part):
                        taken = spec.child_by_field_name("name")
                        if _text(spec.child_by_field_name("alias") or taken).strip("'\"") == name:
                            found.add((self._module(file, source) if source is not None else None, _text(taken)))
                elif "default" in kinds:
                    held = part if part.type == "identifier" else part.child_by_field_name("name")
                    if name == "default":
                        found.add((None, _text(held)))
                elif part.type != "string" and name in self._declares(part):
                    found.add((None, name))
        if not found:
            if name == "default":
                raise _Doubt("a module has no default export")
            reached = {
                (home.path, taken): (taken, home)
                for star in stars if (hit := self._star(file, star, name, depth)) is not None for taken, home in [hit]
            }
            if len(reached) != 1:
                raise _Doubt(f"`{name}` is not exported once")
            return next(iter(reached.values()))
        if len(found) != 1:
            raise _Doubt(f"`{name}` is exported more than once")
        taken_from, taken = found.pop()
        self.names.add(taken)
        if taken_from is not None:
            return self.exported(taken_from, taken, depth + 1)
        names = self.of(file)
        if not names.at_top(taken):
            raise _Doubt(f"`{taken}` is exported and not declared")
        return (taken, file) if names.imported(taken) is None else self._import(taken, file, depth + 1)

    def _module(self, file: ts_scope.File, source: Node) -> str:
        found = ts_scope.resolve(file.path, _text(source).strip("'\""), self.root)
        if found is None:
            raise _Doubt("a re-export cannot be followed")
        return str(Path(found).resolve())

    def _star(self, file: ts_scope.File, source: Node, name: str, depth: int) -> tuple[str, ts_scope.File] | None:
        """What ``export * from`` hands on as ``name``; ``None`` when nothing."""
        module = self._module(file, source)
        star = self.files.file(module)
        if star is None or star.root.has_error:
            raise _Doubt("a re-export cannot be read")
        if name not in star.source and not any(
            s.type == "export_statement" and any(c.type == "*" for c in s.children) for s in star.root.named_children
        ):
            return None
        return self.exported(module, name, depth + 1)

    @staticmethod
    def _declares(part: Node) -> set[str]:
        """The names the declaration ``part`` of an ``export`` gives."""
        if part.type == "ambient_declaration":
            return {n for c in _parts(part) for n in _Exports._declares(c)}
        if part.type in ("lexical_declaration", "variable_declaration"):
            return {
                _text(n) for c in _parts(part) if (held := c.child_by_field_name("name")) is not None
                for n in _walk(held) if n.type in ("identifier", "shorthand_property_identifier_pattern")
            }
        if part.type == "import_alias":
            return {_text(_parts(part)[0])}
        return {_text(part.child_by_field_name("name"))}


class EnumTypes:
    """Answers for one file, as it is on disk."""

    def __init__(self, path: str, repo_dir: str) -> None:
        self.root = source_index.checkout_root(repo_dir)
        self.files = ts_scope.Files(self.root)
        self.file = self.files.file(str(Path(path).resolve()))
        self._exports = _Exports(self.root, self.files)
        self._follow = _Follow(Resolver(self.root, self.files, ()))
        self._answers: dict[tuple[str, ...], tuple[str, str] | None] = {}
        self._hooks: dict[str, Typed] = {}
        #: How many receivers' types were resolved.
        self.resolved = 0

    def enum_of(self, obj: Node, entry: str) -> tuple[str, str] | None:
        """``(module, enum)`` whose ``entry`` a plain ``<obj>.<entry>`` reads,
        by the declared type of ``obj``; ``None`` when that is not one enum."""
        steps: list[str] = []
        node: Node | None = obj
        while node is not None and node.type == "member_expression" and not any(
            c.type == "optional_chain" for c in node.children
        ):
            steps.insert(0, _text(node.child_by_field_name("property")))
            node = node.child_by_field_name("object")
        if self.file is None or self.file.root.has_error or node is None or node.type != "identifier" or not steps:
            return None
        # One answer for a name: every binding of it in the file has to agree.
        asked = (_text(node), *steps, entry)
        if asked not in self._answers:
            self._answers[asked] = self._answer(*asked[:1], steps, entry)
        return self._answers[asked]

    def _answer(self, receiver: str, steps: list[str], entry: str) -> tuple[str, str] | None:
        self._exports.names = set()
        found: set[tuple[str, str]] = set()
        try:
            for bound in self._exports.of(self.file).values.get(receiver, ()):
                self.resolved += 1
                typed = self._type_of(bound)
                for step in steps:
                    typed = self._member(typed, step)
                found.add(self._enum(typed, entry))
        except _Doubt:
            return None
        if len(found) != 1:
            return None
        module, enum = found.pop()
        changed = ts_enum_copies.changed(self.files, module, enum, entry, steps[-1], frozenset(self._exports.names))
        return None if changed else (module, enum)

    # --- the receiver ------------------------------------------------------------------

    def _type_of(self, bound: Node) -> Typed:
        file, holder = self.file, bound.parent
        if holder is not None and holder.type in ("variable_declarator", "required_parameter"):
            declared = holder.child_by_field_name("type")
            constant = holder.type == "variable_declarator" and _constant(holder)
            if declared is not None and (constant or holder.type == "required_parameter"):
                return _parts(declared)[0], file
            value = _bare(holder.child_by_field_name("value"))
            if constant and value is not None and value.type == "call_expression":
                called = value.child_by_field_name("function")
                if called is not None and called.type == "identifier":
                    return self._returned(called, file)
        raise _Doubt("its type is not declared")

    def _returned(self, called: Node, file: ts_scope.File) -> Typed:
        """The type the function ``called`` names is declared to return. A name
        bound more than once in the file is followed for none of its calls."""
        name = _text(called)
        if name not in self._hooks:
            function, home = self._follow._value(called, file, 0)
            node, home, is_type = self._follow._returned(function, home)
            if not is_type:
                raise _Doubt("what it is got from declares no type")
            self._hooks[name] = node, home
        return self._hooks[name]

    # --- types -------------------------------------------------------------------------

    def _member(self, typed: Typed, name: str) -> Typed:
        found = list(self._signatures(*typed, name, 0))
        if len(found) != 1:
            raise _Doubt("its type does not declare the member once")
        member, home = found[0]
        declared = member.child_by_field_name("type")
        if member.type != "property_signature" or declared is None or any(c.type == "?" for c in member.children):
            raise _Doubt("it is no property with a type, or may be missing")
        return _parts(declared)[0], home

    def _signatures(self, node: Node, file: ts_scope.File, name: str, depth: int) -> Iterator[Typed]:
        """Every signature a type gives ``name``; refuses a type, or a part of
        an intersection, that cannot be read."""
        for part, home in self._split(node, file, depth):
            if part.type == "type_query":
                if name in self._entries(*self._declared_enum(part, home)):
                    raise _Doubt("an enum has the entry too")
                continue
            for member in _parts(part):
                if member.type not in ("property_signature", "method_signature"):
                    raise _Doubt("a type has a member this cannot read")
                if _label(member.child_by_field_name("name")) == name:
                    yield member, home

    def _split(self, node: Node, file: ts_scope.File, depth: int) -> Iterator[Typed]:
        """The object types, interface bodies and ``typeof E`` a type is made
        of, each with the file that spells it."""
        if depth > _DEPTH:
            raise _Doubt("a type cannot be followed")
        if node.type in ("parenthesized_type", "intersection_type"):
            for part in _parts(node):
                yield from self._split(part, file, depth + 1)
        elif node.type in ("object_type", "interface_body", "type_query"):
            yield node, file
        elif node.type == "type_identifier":
            name, home = self._exports.declared(node, file, value=False)
            declarations = self._exports.of(home).at_top(name)
            kinds = {d.type for d in declarations}
            if not declarations or kinds != {"interface_declaration"} and (
                kinds != {"type_alias_declaration"} or len(declarations) != 1
            ):
                raise _Doubt(f"`{name}` is no plain interface or alias")
            for declaration in declarations:
                if declaration.child_by_field_name("type_parameters") is not None or any(
                    c.type == "extends_type_clause" for c in declaration.named_children
                ):
                    raise _Doubt(f"`{name}` is generic or extends another type")
                inner = declaration.child_by_field_name("body") or declaration.child_by_field_name("value")
                yield from self._split(inner, home, depth + 1)
        else:
            raise _Doubt("a type is of a form this cannot read")

    # --- the enum ----------------------------------------------------------------------

    def _enum(self, typed: Typed, entry: str) -> tuple[str, str]:
        enums: list[tuple[str, ts_scope.File]] = []
        for part, home in self._split(*typed, 0):
            if part.type == "type_query":
                enums.append(self._declared_enum(part, home))
            elif any(self._signatures(part, home, entry, 0)):
                raise _Doubt("another part of its type declares the entry")
        if len(enums) != 1 or self._entries(*enums[0]).count(entry) != 1:
            raise _Doubt("its type is not one enum that declares the entry once")
        name, home = enums[0]
        return str(Path(home.path).resolve()), name

    def _declared_enum(self, query: Node, file: ts_scope.File) -> tuple[str, ts_scope.File]:
        """The enum of ``typeof E``."""
        named = _parts(query)
        if len(named) != 1 or named[0].type != "identifier":
            raise _Doubt("`typeof` of something other than a name")
        name, home = self._exports.declared(named[0], file, value=True)
        declarations = self._exports.of(home).at_top(name)
        if not declarations or any(d.type != "enum_declaration" for d in declarations):
            raise _Doubt("it is no enum, or merged with something else")
        return name, home

    def _entries(self, name: str, home: ts_scope.File) -> list[str]:
        return [
            _label(m.child_by_field_name("name") or m)
            for d in self._exports.of(home).at_top(name) for m in _parts(d.child_by_field_name("body"))
        ]
