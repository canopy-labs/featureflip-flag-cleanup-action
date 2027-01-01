"""TypeScript and JavaScript accessors the customer declares trusted (the
``trusted-accessors`` input, in its ``path/to/module#export`` spelling).

An entry names a declared export of a module of the checkout, and optionally a
member path from it::

    src/lib/features#isOn                      an exported function
    src/lib/labs#isSet                         module.exports.isSet
    src/lib/client#FlagClient.isOn             a method of an exported class
    src/analytics/index#useAnalytics().features.enabled   a member of what a hook returns
    src/orders#Orders.#flags.isOn              a member of what a private field holds

It is the customer's word that the accessor returns the flag's value, and
returns it synchronously. Two judgements are skipped for a read that resolves
to it, and no other: whether some declaration of the accessor's name in the
repository is, or could be, async, and whether the accessor may be replaced on
its module. A read used as a Promise, a declaration of the trusted export that
itself says it is async, test doubles, driven clients, the key and every later
gate are judged as ever.

A read resolves to an entry only through what the file spells:

- the name it starts from is bound, once in its file, by an import or a
  ``require`` of the module (re-exports are followed), or by a ``const`` whose
  value resolves (``const ax = useAnalytics()``, ``const { isOn } = flags``);
- or its receiver's declared type is the exported class.

What a class's field holds is not followed: every construction of the class
would have to be known, and one that is loaded by a computed name is not. So
the customer names the field itself, and vouches for what it holds. Such an
entry is matched only by ``this.#field.member`` inside that class, and is not
trusted when the field is written anywhere but in the constructor.

The entry itself must be one synchronous function
(:mod:`flag_cleanup.ts_sync_exports`), and one that trusts nothing is reported.

A name that matches and resolves to nothing, or to something else, is judged
as any other read is.
"""

from __future__ import annotations

import contextlib
import logging
import re
from collections.abc import Iterable, Iterator
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path

from tree_sitter import Node

from flag_cleanup import source_index, ts_barrels, ts_new, ts_scope, ts_syntax

logger = logging.getLogger(__name__)

_NAME = r"[A-Za-z_$][\w$]*"
#: ``<module path>#<export>(.member | ())*``, ending in a name.
PATTERN = re.compile(
    rf"\A(?P<module>(?!/)(?:[\w@.()\[\]$+-]+/)*[\w@.()\[\]$+-]+)"
    rf"#(?P<path>{_NAME}(?:\.#{_NAME}(?:\.{_NAME})+|(?:\(\))?(?:\.{_NAME}(?:\(\))?)*))\Z"
)

_DECLARED: ContextVar[tuple[str, ...]] = ContextVar("trusted_ts_accessors", default=())
#: The declared entries some read resolved to, trusted or not.
_MATCHED: ContextVar[set[str]] = ContextVar("matched_ts_accessors")
#: The ones a read of the same name was judged against and did not resolve to.
_ASKED: ContextVar[set[str]] = ContextVar("asked_ts_accessors")

_FUNCTIONS = frozenset(
    {
        "function_declaration", "function_expression", "arrow_function", "method_definition",
        "generator_function", "generator_function_declaration", "function",
    }
)
_CLASSES = frozenset({"class_declaration", "class", "abstract_class_declaration"})
#: How many ``const`` hops a receiver is followed through.
_DEPTH = 8

#: Where a read leads: a file, and the member path from its exports.
Origin = tuple[str, tuple[str, ...]]


def is_entry(name: str) -> bool:
    """Whether ``name`` uses this module's spelling (Python's has no ``#``)."""
    return "#" in name


def segments(path: str) -> tuple[str, ...]:
    """``useAnalytics().features`` as ``("useAnalytics", "()", "features")``."""
    found: list[str] = []
    for part in path.split("."):
        name = part.removesuffix("()")
        found += [name] if name == part else [name, "()"]
    return tuple(found)


def accessor(entry: str) -> str | None:
    """The accessor name a valid entry ends in; ``None`` for an invalid one."""
    match = PATTERN.match(entry)
    if match is None or match["path"].endswith("()") or ".." in match["module"].split("/"):
        return None
    return segments(match["path"])[-1]


@contextlib.contextmanager
def declaring(entries: Iterable[str]) -> Iterator[None]:
    token, matched = _DECLARED.set(tuple(e for e in entries if is_entry(e))), _MATCHED.set(set())
    asked = _ASKED.set(set())
    try:
        yield
        for entry in _DECLARED.get():
            if entry not in _MATCHED.get():
                logger.warning("trusted-accessors entry %r matched no flag read in this run", entry)
    finally:
        _ASKED.reset(asked)
        _DECLARED.reset(token)
        _MATCHED.reset(matched)


def declared() -> tuple[str, ...]:
    return _DECLARED.get()


_TS = frozenset({"ts", "tsx", "js"})


def unresolved(
    directories: Iterable[str], languages: Iterable[str] = _TS, entries: Iterable[str] = ()
) -> list[tuple[str, str]]:
    """``(entry, why)`` for each declared entry that trusts nothing, whatever
    the flag: it names no declared function of any checkout ``directories``
    belong to, or it is spelled for a language this run does not read.
    ``entries`` are all of the input's, of both spellings. Trusting nothing
    silently would look like a tool that ignored the input, so the run and the
    pull request say so."""
    languages = frozenset(languages)
    named = tuple(dict.fromkeys((*entries, *declared())))
    memo = source_index.run_memo("ts_trusted_reads.unresolved")
    key = (tuple(directories), languages, named)
    if memo is not None and key in memo:
        return memo[key]
    found: list[tuple[str, str]] = []
    mine = tuple(e for e in named if is_entry(e))
    if mine and languages & _TS:
        roots = dict.fromkeys(source_index.checkout_root(d) for d in key[0])
        missing = [dict(Resolver(r, ts_scope.Files(r), mine).missing) for r in roots]
        found += [(e, missing[0][e]) for e in mine if missing and all(e in m for m in missing)]
    elif mine:
        found += [(e, "it is spelled for TypeScript or JavaScript, which this run does not read") for e in mine]
    if "python" not in languages:
        found += [
            (e, "it is spelled for Python, which this run does not read; a TypeScript or JavaScript accessor "
                "is spelled `path/to/module#export`")
            for e in named if not is_entry(e)
        ]
    if memo is not None:
        memo[key] = found
    return found


def notes(directories: Iterable[str], languages: Iterable[str], entries: Iterable[str]) -> tuple[tuple[str, str], ...]:
    """:func:`unresolved`, and each entry a read of its accessor's name was
    judged against while none has resolved to it, for the pull request."""
    if not entries:
        return ()
    found = unresolved(directories, languages, entries)
    unused = _ASKED.get(set()) - _MATCHED.get(set()) - {e for e, _why in found}
    return (*found, *((e, "no read resolved to it, though one has its accessor's name") for e in sorted(unused)))


def _walk(node: Node) -> Iterable[Node]:
    return ts_syntax._walk(node)


def _text(node: Node | None) -> str:
    return ts_scope.text(node) if node is not None else ""


def _bare(node: Node | None) -> Node | None:
    """``node`` without parentheses and ``!``."""
    while node is not None and node.type in ("parenthesized_expression", "non_null_expression"):
        inner = [c for c in node.named_children if c.type != "comment"]
        node = inner[0] if len(inner) == 1 else None
    return node


def _constant(declarator: Node) -> bool:
    return declarator.parent is not None and any(c.type == "const" for c in declarator.parent.children)


def _arguments(call: Node) -> list[Node]:
    held = call.child_by_field_name("arguments")
    return [] if held is None else [c for c in held.named_children if c.type != "comment"]


@dataclass(frozen=True)
class Entry:
    text: str
    origin: Origin
    #: The origin with its export followed to the module that declares it.
    canonical: Origin
    #: Why it is not trusted after all: it is no one synchronous function.
    doubt: str = ""


class Resolver:
    """Where the reads of one checkout lead, for the entries of a run."""

    def __init__(self, repo_dir: str, files: ts_scope.Files, entries: Iterable[str]) -> None:
        self.root = source_index.checkout_root(repo_dir)
        self.files = files
        self.entries: list[Entry] = []
        #: ``(entry, why)`` for each entry that names nothing.
        self.missing: list[tuple[str, str]] = []
        for entry in entries:
            self._read(entry)

    # --- entries -----------------------------------------------------------------

    def _module(self, spelled: str) -> tuple[str | None, str]:
        base = Path(self.root, spelled)
        exact = base.is_file() and str(base).endswith(ts_scope.FAMILY_EXTENSIONS)
        found = [base] if exact else [
            p
            for stem in (str(base), str(base / "index"))
            for ext in ts_scope.FAMILY_EXTENSIONS
            if (p := Path(stem + ext)).is_file()
        ]
        sources = [p for p in found if not re.search(r"\.d\.[cm]?ts\Z", p.name)] or found
        if not sources:
            return None, f"no TypeScript or JavaScript file is at {spelled}"
        if len({p.resolve() for p in sources}) > 1:
            return None, f"{spelled} may be {' or '.join(p.name for p in sources)}: write the extension"
        return str(sources[0].resolve()), ""

    def _read(self, entry: str) -> None:
        match = PATTERN.match(entry)
        if match is None:
            self.missing.append((entry, "it is not a module path and an export"))
            return
        module, why = self._module(match["module"])
        if module is None:
            self.missing.append((entry, why))
            return
        path = segments(match["path"])
        if len(path) > 2 and path[1].startswith("#"):
            doubt = self._field_doubt(module, path[0], path[1], path[2:])
            if doubt:
                self.missing.append((entry, doubt))
            self.entries.append(Entry(entry, (module, path), (module, path), doubt))
            return
        canonical = self.canonical((module, path))
        held = self.files.file(canonical[0])
        if held is None or not _exports(held.root, canonical[1][0]):
            self.missing.append((entry, f"{match['module']} exports no `{path[0]}`"))
            return
        if len(canonical[1]) == 2 and canonical[1][1] != "()":
            holder = _class(held.root, canonical[1][0])
            if holder is not None and not _members(holder, canonical[1][1]):
                self.missing.append((entry, f"the class `{path[0]}` declares no `{path[1]}`"))
                return
        from flag_cleanup import ts_sync_exports

        doubt = ts_sync_exports.doubt(self, module, path)
        if doubt:
            doubt = f"it is not followed to one synchronous function: {doubt}"
            self.missing.append((entry, doubt))
        self.entries.append(Entry(entry, (module, path), canonical, doubt))

    def _field_doubt(self, module: str, name: str, field: str, members: tuple[str, ...]) -> str:
        """Why ``field`` of the class ``name`` of ``module`` is not trusted:
        there is no one such field, something but the constructor writes it, or
        the class writes one of the ``members`` named from it."""
        file = self.files.file(module)
        if file is None or file.root.has_error:
            return "its file does not parse"
        held = [n for n in _walk(file.root) if n.type in _CLASSES and _class_name(n) == name]
        if len(held) != 1:
            return f"its file declares {'more than one' if held else 'no'} class `{name}`"
        declared = [
            m for n in _walk(held[0]) if n.type in _CLASSES and (body := n.child_by_field_name("body")) is not None
            for m in body.named_children
            if _text(m.child_by_field_name("name") or m.child_by_field_name("property")) == field
        ]
        if not declared:
            return f"the class `{name}` declares no `{field}`"
        if len(declared) > 1 or declared[0].type not in ("public_field_definition", "field_definition") or (
            declared[0].parent.parent != held[0] or any(c.type == "static" for c in declared[0].children)
        ):
            return f"`{field}` is not one plain field of the class `{name}`"
        before = declared[0].prev_named_sibling
        if any(c.type == "decorator" for c in (*declared[0].children, *([before] if before is not None else []))):
            return f"`{field}` of the class `{name}` is decorated"
        for node in _walk(held[0]):
            if node.type != "private_property_identifier" or _text(node) != field or node.parent == declared[0]:
                continue
            member = node.parent
            if member.type != "member_expression":
                continue  # `#field in x`
            if (_written(member) or _pattern_write(member)) and not _constructs(member, held[0]):
                return f"`{field}` is written outside the constructor on line {node.start_point[0] + 1}"
            if _member_write(member, members):
                return f"`{field}.{'.'.join(members)}` is written on line {node.start_point[0] + 1}"
        return ""

    def canonical(self, origin: Origin) -> Origin:
        """``origin`` with its first export followed through re-exports."""
        module, path = origin
        if not path or path[0] == "()":
            return origin
        found = ts_barrels.provider_of(
            module, path[0], lambda reader, spec: ts_scope.resolve(reader, spec, self.root)
        )
        if not isinstance(found, tuple):
            return origin
        return str(Path(found[0]).resolve()), (found[1], *path[1:])

    # --- reads -------------------------------------------------------------------

    def trusted(self, path: str, callee: Node, name: str) -> tuple[bool, str]:
        """``(trusted, why not)``: whether the read's callee resolves to an
        entry. The reason is empty when no entry ends in ``name``, the name
        the read is spelled by, or when nothing useful can be said."""
        entries = self.entries
        file = self.files.file(path) if entries else None
        if file is None:
            return False, ""
        named = {e.text for e in entries if name in (e.canonical[1][-1], e.origin[1][-1])}
        held = _field_read(callee)
        if held is not None:
            for entry in entries:
                if entry.origin == (file.path, held):
                    return self._answer(entry)
        origin, why = self._origin(callee, file, 0)
        if origin is not None:
            canonical = self.canonical(origin)
            for entry in entries:
                if entry.origin == origin or entry.canonical == canonical:
                    return self._answer(entry)
            _ASKED.get().update(named)
            return False, ""
        if callee.type == "member_expression":
            ref = self.files.static_type(callee.child_by_field_name("object"), file)
            if ref is not None and not ref.static:
                for entry in entries:
                    module, spelled = entry.canonical
                    if spelled == (ref.name, name) and module == str(Path(ref.path).resolve()):
                        return self._answer(entry)
        _ASKED.get().update(named)
        return False, why if named else ""

    @staticmethod
    def _answer(entry: Entry) -> tuple[bool, str]:
        _MATCHED.get().add(entry.text)
        return not entry.doubt, entry.doubt and f"trusted-accessors names {entry.text}, but {entry.doubt}"

    def _origin(self, node: Node | None, file: ts_scope.File, depth: int) -> tuple[Origin | None, str]:
        node = _bare(node)
        if node is None or depth > _DEPTH:
            return None, ""
        if node.type == "identifier":
            return self._named(node, file, depth)
        if node.type == "call_expression":
            found, why = self._origin(node.child_by_field_name("function"), file, depth + 1)
            return ((found[0], (*found[1], "()")), "") if found is not None and found[1] else (None, why)
        if node.type != "member_expression":
            return None, ""
        obj, prop = node.child_by_field_name("object"), node.child_by_field_name("property")
        if obj is None or prop is None:
            return None, ""
        if prop.type == "private_property_identifier":
            return None, f"`{ts_new.plain(_text(obj))[:40]}.{_text(prop)}` is a private field, and what it holds is not followed: " \
                "trusted-accessors can name it, as path/to/file#Class.#field.member"
        found, why = self._origin(obj, file, depth + 1)
        return ((found[0], (*found[1], _text(prop))), "") if found is not None else (None, why)

    def _named(self, node: Node, file: ts_scope.File, depth: int) -> tuple[Origin | None, str]:
        name = _text(node)
        bound = file.binding_of(node)
        if bound is None:
            return None, ""
        imported = file.import_of(name)
        if imported is not None:
            if imported.module is None or imported.type_only:
                return None, ""
            head = () if imported.imported in (None, "=") else (imported.imported,)
            return (str(Path(imported.module).resolve()), head), ""
        steps: list[str] = []
        current: Node | None = bound
        while current is not None and current.type != "variable_declarator":
            if current.type == "shorthand_property_identifier_pattern":
                steps.insert(0, _text(current))
            elif current.type == "pair_pattern":
                key = current.child_by_field_name("key")
                if key is None or key.type != "property_identifier":
                    return None, ""
                steps.insert(0, _text(key))
            elif current.type not in ("identifier", "object_pattern"):
                return None, ""  # a default, an array pattern, a parameter
            current = current.parent
        if current is None or not _constant(current):
            return None, ""
        found, why = self._origin(current.child_by_field_name("value"), file, depth + 1)
        return ((found[0], (*found[1], *steps)), "") if found is not None else (None, why)


def entry_for(files: ts_scope.Files, path: str, callee: Node, name: str) -> str | None:
    """The entry that would trust this read, for a refusal to name, or ``None``:
    where the read leads, spelled as the input takes it, and only when
    :class:`Resolver` accepts that spelling."""
    file = files.file(path)
    if file is None:
        return None
    resolver = Resolver(files.repo_dir, files, ())
    origin, _why = resolver._origin(callee, file, 0)
    if origin is None and callee.type == "member_expression":
        ref = files.static_type(callee.child_by_field_name("object"), file)
        if ref is not None and not ref.static:
            origin = str(Path(ref.path).resolve()), (ref.name, name)
    if origin is None or not origin[1] or origin[1][-1] != name:
        return None
    try:
        module = Path(origin[0]).relative_to(Path(resolver.root).resolve())
    except ValueError:
        return None
    spelled = ".".join(origin[1]).replace(".()", "()")
    for stem in (module.with_suffix(""), module):
        entry = f"{stem.as_posix()}#{spelled}"
        if accessor(entry) == name:
            tried = Resolver(files.repo_dir, files, (entry,))
            if tried.entries and not tried.missing and tried.entries[0].origin == origin:
                return entry
    return None


# --- syntax ----------------------------------------------------------------------


def _test_file(path: str, root: str) -> bool:
    from flag_cleanup import wrapper_ts

    try:
        path = "/" + Path(path).relative_to(Path(root).resolve()).as_posix()
    except ValueError:
        pass
    return wrapper_ts.is_test_path(path) or wrapper_ts._SUPPORT_PATH.search(path) is not None


_WRAPPERS = ("non_null_expression", "parenthesized_expression", "as_expression", "satisfies_expression", "type_assertion")


def _written(member: Node) -> bool:
    """Whether ``member`` is written, updated, deleted or a pattern's target."""
    parent = member.parent
    if parent is None:
        return False
    if parent.type in ("assignment_expression", "augmented_assignment_expression"):
        return parent.child_by_field_name("left") == member
    if parent.type in ("for_in_statement",):
        return parent.child_by_field_name("left") == member
    return parent.type in (
        "update_expression", "array_pattern", "object_pattern", "pair_pattern", "rest_pattern", "assignment_pattern",
        "object_assignment_pattern", *_WRAPPERS,
    ) and (parent.type not in _WRAPPERS or _written(parent)) or (
        parent.type == "unary_expression" and any(c.type == "delete" for c in parent.children)
    )


def _member_write(held: Node, members: tuple[str, ...]) -> bool:
    """Whether ``held.<members>``, or a member on the way to it, is written.
    A key that is not a plain string may be any of them."""
    for name in members:
        while held.parent is not None and held.parent.type in _WRAPPERS:
            held = held.parent
        parent = held.parent
        if parent is None or parent.type not in ("member_expression", "subscript_expression"):
            return False
        if parent.child_by_field_name("object") != held:
            return False
        if parent.type == "member_expression":
            if _text(parent.child_by_field_name("property")) != name:
                return False
        else:
            key = parent.child_by_field_name("index")
            if key is not None and key.type == "string" and "\\" not in _text(key) and _text(key)[1:-1] != name:
                return False
        if _written(parent) or _pattern_write(parent):
            return True
        held = parent
    return False


def _class_name(holder: Node) -> str:
    parent = holder.parent
    named = holder.child_by_field_name("name") or (
        parent.child_by_field_name("name") if parent is not None and parent.type == "variable_declarator" else None
    )
    return _text(named)


def _own(node: Node) -> Node | None:
    """The class whose instance ``this`` is in ``node``."""
    current = node.parent
    while current is not None:
        if current.type in _CLASSES:
            return current
        if current.type in _FUNCTIONS and current.type != "arrow_function":
            holder = current.parent.parent if current.parent is not None else None
            return holder if current.type == "method_definition" and holder is not None and holder.type in _CLASSES else None
        current = current.parent
    return None


def _field_read(callee: Node) -> tuple[str, ...] | None:
    """``("Orders", "#flags", "isOn")`` for ``this.#flags.isOn`` in a method of
    ``Orders``, the read spelled that way itself."""
    steps: list[str] = []
    node = _bare(callee)
    while node is not None and node.type == "member_expression":
        prop = node.child_by_field_name("property")
        steps.insert(0, _text(prop))
        inner = _bare(node.child_by_field_name("object"))
        if prop is not None and prop.type == "private_property_identifier":
            own = _own(node) if inner is not None and inner.type == "this" and len(steps) > 1 else None
            return (_class_name(own), *steps) if own is not None else None
        node = inner
    return None


def _constructs(member: Node, holder: Node) -> bool:
    """Whether ``this.#field`` in ``member`` is written as ``holder`` is
    constructed: by its constructor itself, not a function made there."""
    current = member.parent
    while current is not None and current.type not in _FUNCTIONS:
        current = current.parent
    return (
        current is not None and current.type == "method_definition" and _text(current.child_by_field_name("name")) == "constructor"
        and current.parent is not None and current.parent.parent == holder
        and _text(_bare(member.child_by_field_name("object"))) == "this"
    )


def _pattern_write(member: Node) -> bool:
    from flag_cleanup import ts_sync_exports

    return ts_sync_exports._pattern_write(member)


def _module_exports(node: Node | None) -> bool:
    return node is not None and node.type == "member_expression" and _text(node) == "module.exports"


def _in_type(node: Node) -> bool:
    current = node.parent
    while current is not None and current.type not in ("statement_block", "program", "class_body"):
        if current.type in ("type_annotation", "type_query", "type_arguments", "type_alias_declaration", "interface_declaration",
                            "nested_type_identifier"):
            return True
        current = current.parent
    return False


def _class(root: Node, name: str) -> Node | None:
    found = [n for n in root.named_children for n in [n, *n.named_children]
             if n.type in _CLASSES and _text(n.child_by_field_name("name")) == name]
    return found[0] if len(found) == 1 else None


def _members(holder: Node, name: str) -> list[Node]:
    body = holder.child_by_field_name("body")
    return [] if body is None else [
        m for m in body.named_children
        if m.type in ("method_definition", "public_field_definition", "field_definition", "method_signature",
                      "abstract_method_signature")
        and _text(m.child_by_field_name("name") or m.child_by_field_name("property")) == name
    ]


def _declarations(root: Node, name: str) -> list[Node]:
    """The module's own top-level declarations of the export ``name``."""
    found: list[Node] = []
    for statement in root.named_children:
        inner = statement.child_by_field_name("declaration") if statement.type == "export_statement" else statement
        if statement.type == "export_statement" and name == "default" and any(c.type == "default" for c in statement.children):
            found += [n for n in (inner, statement.child_by_field_name("value")) if n is not None]
        if inner is None:
            continue
        if inner.type in ("lexical_declaration", "variable_declaration"):
            found += [d for d in inner.named_children
                      if d.type == "variable_declarator" and _text(d.child_by_field_name("name")) == name]
        elif _text(inner.child_by_field_name("name")) == name:
            found.append(inner)
        elif inner.type == "expression_statement" and inner.named_children:
            assigned = inner.named_children[0]
            if assigned.type != "assignment_expression":
                continue
            left, right = assigned.child_by_field_name("left"), assigned.child_by_field_name("right")
            if (
                left is not None and right is not None and left.type == "member_expression"
                and _text(left.child_by_field_name("object")) in ("exports", "module.exports")
                and _text(left.child_by_field_name("property")) == name
            ):
                found.append(right)
            elif _module_exports(left) and right is not None and right.type == "object":
                for part in right.named_children:
                    label = part.child_by_field_name("key") or part.child_by_field_name("name")
                    if label is not None and _text(label).strip("'\"") == name:
                        found.append(part)
    return found


def _exports(root: Node, name: str) -> bool:
    """Whether the module itself exports ``name``, by any spelling read here."""
    for statement in root.named_children:
        if statement.type != "export_statement":
            continue
        if name == "default" and any(c.type == "default" for c in statement.children):
            return True
        declaration = statement.child_by_field_name("declaration")
        if declaration is not None:
            try:
                if name in ts_barrels._bound_names(declaration):
                    return True
            except ts_barrels._Unknown:
                pass  # a destructured export: read as naming nothing
        if statement.child_by_field_name("source") is None and any(
            n.type == "export_specifier" and _text(n.child_by_field_name("alias") or n.child_by_field_name("name")) == name
            for n in _walk(statement)
        ):
            return True
    if any(n.type == "assignment_expression" for s in root.named_children for n in s.named_children):
        for node in _declarations(root, name):
            if node.parent is not None and node.parent.type in ("assignment_expression", "object"):
                return True
        for node in _walk(root):
            if node.type == "shorthand_property_identifier" and _text(node) == name:
                holder = node.parent.parent if node.parent is not None else None
                if holder is not None and holder.type == "assignment_expression" and _module_exports(
                    holder.child_by_field_name("left")
                ):
                    return True
    return False
