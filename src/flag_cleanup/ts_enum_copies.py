"""What some file does to the copy of an enum that a typed read goes through.

``ax.features.FollowSort`` gives the enum's entry while ``features`` holds a
copy of the enum, or the enum itself, that nothing changes. :func:`changed`
looks through the whole checkout for what may put something else there:

- a copy made in any other way than ``features: { ...Features }``, with nothing
  after the spread that may supply the entry: one held in a variable, handed to
  a call, spread through one, or written name by name in a ``for (… in Features)``;
- a write the checkout shows, through any object: of the entry by its name, of
  the property that holds the copy, or, on what such a property gives, of a name
  this cannot read, also through a plain variable or parameter that holds it.
  ``Object.assign`` and its kin count, those of a test too (``jest.spyOn``,
  ``replaceProperty``, ``sandbox.replace``, ``sandbox.stub``), and so does a
  function the copy is handed to, when its body can be read and writes to its
  parameter;
- a type on the way that a ``declare module`` or ``declare global`` block adds to.

An enum's entries are taken never to change while the program runs, so only a
write that can be seen counts. One is not looked for through an array element,
another object, ``this``, ``arguments``, a rest or destructured parameter, a
comma expression, a tagged template or a class, nor where the name of the
property that holds the copy is itself worked out at run time, and a function
that cannot be read is taken to leave the copy alone.

The scripts of a component file are read like any module; its markup, and a
component whose scripts cannot be parsed, by what the text spells.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path

from tree_sitter import Node

from flag_cleanup import source_index, ts_barrels, ts_scope
from flag_cleanup.ts_sync_exports import _Doubt, _Follow, _returns
from flag_cleanup.ts_trusted_reads import _FUNCTIONS, _WRAPPERS, Resolver, _arguments, _text, _walk, _written

_SUFFIXES = frozenset("." + e.rsplit(".", 1)[-1] for e in ts_scope.FAMILY_EXTENSIONS)
#: Calls that write a property of their first argument, by their last name.
_WRITERS = frozenset({
    "assign", "defineProperty", "defineProperties", "deleteProperty", "extend", "merge", "replaceProperty", "set",
    "setProperty", "spyOn", "stub", "replace", "$set",
})
#: Those of a test, which replace the one property they name.
_REPLACERS = frozenset({"replaceProperty", "spyOn", "stub", "replace"})
#: Methods that write a property of the object they are called on.
_ACCESSORS = frozenset({"__defineGetter__", "__defineSetter__"})
#: What a writer whose name says little on its own is called on.
_LIBRARIES = re.compile(r"Reflect|_|lodash|sinon|\$|jQuery|Vue|(?:[\w$.]*[\w$.])?[sS]andbox")
#: Expressions that give what one of these fields gives.
_EITHER = {
    "ternary_expression": ("consequence", "alternative"), "binary_expression": ("left", "right"),
    "assignment_expression": ("right",),
}
_KEYS = frozenset({"property_identifier", "string", "shorthand_property_identifier"})
#: Where a node that gives a variable its value has the two.
_GIVEN = {"variable_declarator": ("name", "value"), "assignment_expression": ("left", "right")}
#: How many functions a copy is followed through.
_HOPS = 4
#: Between the steps of a path string: ``a.b``, ``a[b]``, ``a/b``.
_PATH = re.compile(r"[.\[\]/'\"`]+")
#: Declarations a ``declare module`` or ``declare global`` block can hold.
_DECLARES = frozenset({
    "interface_declaration", "enum_declaration", "class_declaration", "abstract_class_declaration",
    "type_alias_declaration", "internal_module", "module",
})
#: The name after ``...``, past parentheses, or after ``in``.
_SPREAD = re.compile(r"(?:\.\.\.[\s(]*|\bin\s+)([\w$]+)")
_FOR_IN = re.compile(r"\bfor\s*\([^;)]*\sin\s")
_CALLED = "|".join(map(re.escape, sorted(_WRITERS | _ACCESSORS)))
_ASSIGNED = r"\s*(?:[-+*/%&|^?]+)?=(?![=>])"
#: ``bag[name] = …``; an attribute (``:[name]="…"``) has no object.
_COMPUTED_WRITE = re.compile(r"[\w$)\]]\[[^\]\n]*\]" + _ASSIGNED)


def changed(
    files: ts_scope.Files, module: str, enum: str, entry: str, member: str, names: frozenset[str]
) -> bool:
    """Whether some file may give ``entry`` of the enum ``enum`` of ``module``
    another value where ``<any>.<member>.<entry>`` reads it. ``names`` are those
    the types on the way are declared, imported and exported under."""
    listed = source_index.files(files.repo_dir, _SUFFIXES | source_index.COMPONENT_SUFFIXES)
    memo = source_index.run_memo("ts_enum_copies.changed")
    if memo is None:
        return _changed(files, listed, module, enum, entry, member, names)
    try:
        stamps = [(s.resolved, (at := s.path.stat()).st_mtime_ns, at.st_size) for s in listed]
    except OSError:
        return True
    asked = (files.repo_dir, module, enum, entry, member, names)
    if asked not in memo or memo[asked][0] != stamps:
        memo[asked] = stamps, _changed(files, listed, module, enum, entry, member, names)
    return memo[asked][1]


def _changed(
    files: ts_scope.Files, listed: list[source_index.SourceFile], module: str, enum: str, entry: str, member: str,
    names: frozenset[str],
) -> bool:
    texts: list[tuple[str, str]] = []
    components: list[tuple[str, str]] = []
    for source in listed:
        text = _read(source.path)
        if text is None:
            return True
        if source.path.suffix in source_index.COMPONENT_SUFFIXES:
            components.append((source.resolved, text))
        else:
            texts.append((source.resolved, text))
    spelled = _renamed(texts + components, {enum})
    held = "|".join(map(re.escape, sorted(spelled)))
    by_default = re.compile(rf"\bexport\s+default\s+(?:{held})(?![\w$])|(?<![\w$])(?:{held})\s+as\s+default\b")
    scan = _Scan(
        files, module, enum, entry, member, spelled, _whole(spelled), _whole(_renamed(texts + components, names)),
        any(by_default.search(text) for _path, text in texts),
    )
    return any(scan.changes(path, text) for path, text in texts) or any(
        scan.component(path, text) for path, text in components
    )


def _read(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def _whole(names: set[str] | frozenset[str]) -> re.Pattern[str]:
    return re.compile(rf"(?<![\w$])(?:{'|'.join(map(re.escape, sorted(names)))})(?![\w$])")


def _renamed(texts: list[tuple[str, str]], names: set[str] | frozenset[str]) -> set[str]:
    """``names`` and every name an import, an export or a ``require`` gives them."""
    names = set(names)
    while True:
        spelled = rf"(?<![\w$])(?:{'|'.join(map(re.escape, sorted(names)))})"
        renamed = re.compile(rf"{spelled}\s+as\s+([\w$]+)")
        required = re.compile(rf"{spelled}\s*:\s*([\w$]+)[^{{}}]*\}}\s*=\s*(?:await\s+)?(?:require|import)\b")
        found = names | {
            m for _path, text in texts for pattern in (renamed, required) for m in pattern.findall(text)
        } - {"default"}
        if found == names:
            return names
        names = found


def _bare(node: Node | None) -> Node | None:
    """``node`` without parentheses, casts and ``!``."""
    while node is not None and node.type in _WRAPPERS:
        inner = [c for c in node.named_children if c.type != "comment"]
        node = (inner[-1] if node.type == "type_assertion" else inner[0]) if inner else None
    return node


def _step(node: Node) -> str | None:
    """The name a member access takes; ``None`` when it is worked out."""
    if node.type == "member_expression":
        name = _text(node.child_by_field_name("property"))
    else:
        index = _bare(node.child_by_field_name("index"))
        if index is None or index.type not in ("string", "template_string") or any(
            c.type == "template_substitution" for c in index.named_children
        ):
            return None
        name = _text(index).strip("'\"`")
    return None if "\\" in name else name


class _Scan:
    def __init__(
        self, files: ts_scope.Files, module: str, enum: str, entry: str, member: str, spelled: set[str],
        copies: re.Pattern[str], names: re.Pattern[str], by_default: bool,
    ) -> None:
        self.files, self.module, self.enum, self.entry, self.member = files, module, enum, entry, member
        self.spelled, self.copies, self.names, self.by_default = spelled, copies, names, by_default
        self.steps = _whole({entry, member})
        self.follow = _Follow(Resolver(files.repo_dir, files, ()))
        #: What a module exports under a name, as far as it was asked.
        self.ours: dict[tuple[str, str], bool] = {}

    def component(self, path: str, text: str) -> bool:
        """Whether a component file shows a change, in its scripts or its markup."""
        if not any(p.search(text) for p in (self.steps, self.copies, self.names)):
            return False
        from flag_cleanup.cross_file_ts import _script_regions

        regions = None if path.endswith(".mdx") else _script_regions(path, text)
        if regions is None:
            return self._spells_a_change(text)
        code = "\n;".join(text[start:end] for _tag, start, end in regions)
        for suffix in (".ts", ".tsx"):
            if not self.files.tree(path + suffix, code).has_error:
                break
        else:
            return self._spells_a_change(text)
        markup, at = [], 0
        for tag, _start, end in regions:
            markup.append(text[at:tag])
            at = end
        return self.changes(path + suffix, code) or self._marked("\n".join([*markup, text[at:]]), text)

    def _marked(self, markup: str, text: str) -> bool:
        """Whether the ``markup`` of the component ``text`` spells a write or a copy."""
        either = f"(?:{re.escape(self.entry)}|{re.escape(self.member)})"
        bound = r"(?:\bv-model[\w:.-]*|\bbind:[\w-]+)\s*=\s*[\"'{][^\"}\n]*\."
        return bool(
            re.search(rf"(?:\.|\[\s*['\"`]){either}(?:['\"`]\s*\])?{_ASSIGNED}", markup)
            or re.search(rf"\bdelete\b[^\n;]*(?<![\w$]){re.escape(self.entry)}(?![\w$])", markup)
            or re.search(rf"{bound}{either}(?![\w$])", markup)
            or self.steps.search(text) and _COMPUTED_WRITE.search(markup)
            or self.steps.search(markup) and re.search(rf"(?<![\w$])(?:{_CALLED})\s*\(", markup)
            or any(name in self.spelled for name in _SPREAD.findall(markup))
        )

    def _spells_a_change(self, text: str) -> bool:
        """:meth:`_marked` of a component whose scripts cannot be read, where
        any writer, spread or computed write may be of the copy."""
        return self._marked(text, text) or "..." in text or _FOR_IN.search(text) is not None or any(
            re.search(p, text) for p in (rf"(?<![\w$])(?:{_CALLED})\s*\(", r"\bdeclare\s+(?:module|global)\b", _COMPUTED_WRITE)
        )

    def changes(self, path: str, text: str) -> bool:
        adds = "declare" in text and ("module" in text or "global" in text) and self.names.search(text) is not None
        locals_ = self._locals(path, text) if "..." in text or _FOR_IN.search(text) else set()
        copies = bool(locals_)
        writes = self.steps.search(text) is not None
        if not (adds or copies or writes):
            return False
        root = self.files.tree(path, text)
        if root.has_error:
            return adds or copies or self.entry in text
        return (
            adds and self._adds(root)
            or copies and self._copied(root, locals_)
            or writes and self._writes(path, text, root)
        )

    # --- additions to a type -------------------------------------------------------------

    def _adds(self, root: Node) -> bool:
        for node in _walk(root):
            if node.type != "ambient_declaration":
                continue
            outside = [c for c in node.children if c.type == "global" or c.type == "module" and (
                (name := c.child_by_field_name("name")) is not None and name.type == "string"
            )]
            for inner in _walk(node) if outside else ():
                if inner.type in _DECLARES or inner.type == "export_specifier":
                    held = [inner.child_by_field_name("name"), inner.child_by_field_name("alias")]
                    if any(n is not None and self.names.fullmatch(_text(n)) for n in held):
                        return True
        return False

    # --- copies ------------------------------------------------------------------------

    def _locals(self, path: str, text: str) -> set[str]:
        """The names under which ``text`` may spell the enum, when it spells one."""
        found = self.spelled if self.copies.search(text) else set()
        if not self.by_default:
            return found
        # A default export is imported under any name.
        spread = set(_SPREAD.findall(text)) - self.spelled
        if not spread or "import" not in text and "require" not in text:
            return found
        for taken in self.files.file(path, text).imports:
            if taken.local in spread and taken.module is not None and taken.imported in (None, "default") and (
                self._ours(taken.module)
            ):
                found = found | {taken.local if taken.imported else "default"}
        return found

    def _ours(self, module: str) -> bool:
        key = (str(Path(module).resolve()), "default")
        if key not in self.ours:
            found = ts_barrels.provider_of(
                *key, lambda reader, spec: ts_scope.resolve(reader, spec, self.files.repo_dir)
            )
            held = self.files.file(key[0])
            exported = held is not None and any(
                s.type == "export_statement" and any(c.type == "default" for c in s.children)
                and any(c.type == "identifier" and _text(c) in self.spelled for c in s.named_children)
                or s.type == "export_statement" and re.search(r"\bas\s+default\b", _text(s)) is not None
                for s in held.root.named_children
            )
            self.ours[key] = exported or isinstance(found, tuple) and found[1] in self.spelled
        return self.ours[key]

    def _copied(self, root: Node, names: set[str]) -> bool:
        """Whether some object literal copies the enum and is not the value of
        the member, or may give the entry after the copy; or a loop over the
        enum's names writes under them."""
        for node in _walk(root):
            if node.type == "for_in_statement" and self._loops(node, names):
                return True
            if node.type != "spread_element" or node.parent.type != "object" or not node.named_children:
                continue
            whole = [n for n in _walk(node) if self._is_enum(n, names)]
            if not whole:
                continue
            value = _bare(next(c for c in node.named_children if c.type != "comment"))
            if value not in whole or not self._is_the_member(node.parent):
                return True
            for part in node.parent.named_children:
                if part.start_byte <= node.start_byte or part.type == "comment":
                    continue
                label = part.child_by_field_name("key") or part.child_by_field_name("name") or part
                if label.type not in _KEYS or "\\" in _text(label) or _text(label).strip("'\"") == self.entry:
                    return True
        return False

    def _loops(self, loop: Node, names: set[str]) -> bool:
        """Whether ``loop`` is ``for (const n in Features) bag[n] = …``."""
        over, name = _bare(loop.child_by_field_name("right")), _bare(loop.child_by_field_name("left"))
        if over is None or name is None or not any(c.type == "in" for c in loop.children):
            return False
        return self._is_enum(over, names) and any(
            n.type == "subscript_expression" and _written(n)
            and (index := _bare(n.child_by_field_name("index"))) is not None and _text(index) == _text(name)
            for n in _walk(loop.child_by_field_name("body"))
        )

    def _is_enum(self, node: Node, names: set[str]) -> bool:
        """Whether ``node`` is a value that may be the whole enum."""
        if node.type == "member_expression":
            if _step(node) not in names:
                return False
        elif node.type not in ("identifier", "shorthand_property_identifier") or _text(node) not in names:
            return False
        outer = node
        while outer.parent is not None and outer.parent.type in _WRAPPERS:
            outer = outer.parent
        above = outer.parent
        if above is None or above.type in ("type_query", "nested_identifier"):
            return False
        return not (
            above.type in ("member_expression", "subscript_expression") and above.child_by_field_name("object") == outer
        )

    def _is_the_member(self, literal: Node) -> bool:
        """Whether an object literal is written as the value of the member."""
        outer = literal
        while outer.parent is not None and outer.parent.type in _WRAPPERS:
            outer = outer.parent
        holder = outer.parent
        if holder is None or holder.type not in ("pair", "public_field_definition", "field_definition"):
            return False
        label = holder.child_by_field_name("key") or holder.child_by_field_name("name") or (
            holder.child_by_field_name("property")
        )
        return (
            holder.child_by_field_name("value") == outer and label is not None and label.type in _KEYS
            and _text(label).strip("'\"") == self.member
        )

    # --- writes ------------------------------------------------------------------------

    def _writes(self, path: str, text: str, root: Node) -> bool:
        held, spelling = self._held(root), self._spelling(root)

        def copy(node: Node | None) -> bool:
            return self._is_copy(node, held)

        for node in _walk(root):
            if node.type in ("member_expression", "subscript_expression"):
                if not _written(node):
                    continue
                step = _step(node)
                if step in (self.entry, self.member) or step is None and copy(node.child_by_field_name("object")):
                    return True
            elif node.type == "call_expression" and (
                self._writes_by_call(node, copy, spelling)
                or self._handed(node, lambda: self.files.file(path, text), copy, 0)
            ):
                return True
        return False

    def _held(self, root: Node) -> set[str]:
        """The variables of the file that hold what the member gives, and the
        functions that return it."""
        found: set[str] = set()
        given: list[tuple[str, Node | None]] = []
        for node in _walk(root):
            name = node.child_by_field_name("name")
            if node.type == "pair_pattern" and _text(node.child_by_field_name("key")).strip("'\"") == self.member:
                target = node.child_by_field_name("value")
                while target is not None and target.type in ("assignment_pattern", "object_assignment_pattern"):
                    target = target.child_by_field_name("left")
                if target is not None and target.type == "identifier":
                    found.add(_text(target))
            elif node.type in ("shorthand_property_identifier_pattern", "shorthand_property_identifier") or (
                node.type == "import_specifier" and node.child_by_field_name("alias") is None
            ):
                # `const { features } = ax`, `{ features }` as a value, `import { features }`.
                if _text(node) == self.member:
                    found.add(self.member)
            elif node.type in ("required_parameter", "optional_parameter"):
                pattern = node.child_by_field_name("pattern")
                if pattern is not None and pattern.type == "identifier":
                    given.append((_text(pattern), node.child_by_field_name("value")))
            elif node.type == "variable_declarator" and name is not None and name.type == "identifier":
                value = _bare(node.child_by_field_name("value"))
                gives = [value] if value is None or value.type not in _FUNCTIONS else _results(value)
                given += [(_text(name), v) for v in gives]
            elif node.type == "function_declaration" and name is not None:
                given += [(_text(name), v) for v in _results(node)]
            elif node.type == "assignment_expression":
                left = _bare(node.child_by_field_name("left"))
                if left is not None and left.type == "identifier":
                    given.append((_text(left), node.child_by_field_name("right")))
        return _closed(found, given, self._is_copy)

    def _spelling(self, root: Node) -> dict[str, set[str]]:
        """The entry and the member, by each variable whose object names one."""
        found: dict[str, set[str]] = {}
        for node in _walk(root):
            value = node.child_by_field_name("value") if node.type == "variable_declarator" else None
            if value is not None and (spelled := self._spelled(value)):
                found.setdefault(_text(node.child_by_field_name("name")), set()).update(spelled)
        return found

    def _spelled(self, value: Node) -> set[str]:
        """The entry and the member, as far as ``value`` spells them as a key,
        a string or the end of a path (``'features.FollowSort'``)."""
        if self.steps.search(_text(value)) is None:
            return set()
        found = set()
        for node in _walk(value):
            if node.type == "template_string" and not any(c.type == "template_substitution" for c in node.children) or (
                node.type in _KEYS and node.parent.type != "member_expression"
            ):
                found.update(_PATH.sub(" ", _text(node)).split()[-1:])
        return found & {self.entry, self.member}

    def _is_copy(self, node: Node | None, held: set[str]) -> bool:
        """Whether the value of ``node`` may be what some object's member gives."""
        node = _bare(node)
        if node is None:
            return False
        if node.type == "identifier":
            return _text(node) in held
        if node.type == "call_expression":
            called = _bare(node.child_by_field_name("function"))
            return called is not None and called.type == "identifier" and _text(called) in held
        if node.type in _EITHER:
            return any(self._is_copy(node.child_by_field_name(f), held) for f in _EITHER[node.type])
        return node.type in ("member_expression", "subscript_expression") and _step(node) == self.member

    def _writes_by_call(
        self, call: Node, copy: Callable[[Node | None], bool], spelling: dict[str, set[str]]
    ) -> bool:
        """Whether ``call`` is ``Object.assign`` or its kin, of the copy or
        naming the entry or the member."""
        function, arguments = _bare(call.child_by_field_name("function")), _arguments(call)
        if function is None or not arguments:
            return False
        if function.type in ("member_expression", "subscript_expression") and _step(function) in _ACCESSORS:
            return copy(function.child_by_field_name("object")) or bool(self._spelled(arguments[0]))
        writer = self._writer(function)
        if writer is None:
            # `Object.assign.call(Object, copy, …)`, `Reflect.apply(Object.assign, Object, [copy, …])`.
            if function.type != "member_expression" or _step(function) not in ("call", "apply") or not any(
                self._writer(_bare(n)) for n in (function.child_by_field_name("object"), arguments[0])
            ):
                return False
            handed = [e for a in map(_bare, arguments) for e in (a.named_children if a.type == "array" else [a])]
            return any(copy(a) or self._spelled(a) for a in handed)
        sets = writer not in ("set", "replace", "stub", "extend", "merge") or function.type == "identifier" or (
            _LIBRARIES.fullmatch(_text(_bare(function.child_by_field_name("object")))) is not None
        )
        others = set().union(*(
            spelling.get(_text(a), set()) if a.type == "identifier" else self._spelled(a) for a in arguments[1:]
        ))
        if self.entry in others or sets and self.member in others:
            return True
        named = arguments[1] if writer in _REPLACERS and len(arguments) > 1 else None
        if named is not None and named.type == "string" and "\\" not in _text(named):
            return False  # another property
        return sets and copy(arguments[0])

    @staticmethod
    def _writer(function: Node | None) -> str | None:
        """The name of a function that writes a property of its first argument."""
        if function is None:
            return None
        if function.type == "identifier":  # `const { assign } = Object`, `import { merge } from 'lodash'`
            holder = function.parent
            alone = holder.type == "call_expression" and len(_arguments(holder)) < 2
            name = None if alone else _text(function)
        else:
            name = _step(function) if function.type in ("member_expression", "subscript_expression") else None
        return name if name in _WRITERS else None

    def _handed(
        self, call: Node, file: Callable[[], ts_scope.File | None], copy: Callable[[Node | None], bool], depth: int
    ) -> bool:
        """Whether the function ``call`` hands the copy to can be read and
        writes to it, or hands it to one that does."""
        arguments, called = _arguments(call), _bare(call.child_by_field_name("function"))
        if called is not None and called.type == "member_expression" and _step(called) == "call":
            called, arguments = _bare(called.child_by_field_name("object")), arguments[1:]
        if called is None or depth > _HOPS or not any(map(copy, arguments)):
            return False
        home = file()
        if called.type in _FUNCTIONS:
            function = called
        else:
            try:
                function, home = self.follow._value(called, home, 0)
            except _Doubt:
                return False
        if function.type not in _FUNCTIONS:
            return False
        single = function.child_by_field_name("parameter")
        listed = function.child_by_field_name("parameters")
        parameters = [single] if single is not None else [
            c for c in (listed.named_children if listed is not None else []) if c.type != "comment"
        ]
        for argument, parameter in zip(arguments, parameters):
            name = parameter.child_by_field_name("pattern") or parameter
            if name.type == "identifier" and copy(argument) and self._writes_to(function, _text(name), home, depth):
                return True
        return False

    def _writes_to(self, function: Node, name: str, home: ts_scope.File, depth: int) -> bool:
        given = []
        for node in _walk(function):
            if node.type in _GIVEN:
                target, value = (_bare(node.child_by_field_name(f)) for f in _GIVEN[node.type])
                if target is not None and target.type == "identifier":
                    given.append((_text(target), value))
        held = _closed({name}, given, _one_of)

        def ours(node: Node | None) -> bool:
            return _one_of(node, held)

        return any(
            n.type in ("member_expression", "subscript_expression") and _written(n)
            and _step(n) in (None, self.entry) and ours(n.child_by_field_name("object"))
            or n.type == "call_expression"
            and (self._writes_by_call(n, ours, {}) or self._handed(n, lambda: home, ours, depth + 1))
            for n in _walk(function)
        )


def _one_of(node: Node | None, held: set[str]) -> bool:
    """Whether ``node`` may give what a variable of ``held`` holds."""
    node = _bare(node)
    if node is None:
        return False
    if node.type in _EITHER:
        return any(_one_of(node.child_by_field_name(f), held) for f in _EITHER[node.type])
    return node.type == "identifier" and _text(node) in held


def _closed(
    held: set[str], given: list[tuple[str, Node | None]], gives: Callable[[Node | None, set[str]], bool]
) -> set[str]:
    """``held`` and every name ``given`` a value that ``gives`` what one of them holds."""
    while more := {name for name, value in given if name not in held and gives(value, held)}:
        held = held | more
    return held


def _results(function: Node) -> list[Node]:
    """What ``function`` returns, as far as its own body says it."""
    body = function.child_by_field_name("body")
    if body is None:
        return []
    if body.type != "statement_block":
        return [body]
    return [c for r in _returns(body) for c in r.named_children[:1]]
