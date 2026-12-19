"""Delete the Kotlin enum entry of a flag nothing reads, and its ``when`` arms.

A flag whose key sits in an enum entry that no reader ever names has nothing to
fold. Every other pass leaves such an entry in place, because removing an enum
entry can change stored values, lookups by name and iteration over the enum.
Here the entry goes, but only when every one of those routes is closed and
every mention of the entry in the repository is one of two shapes:

* the entry's own declaration, and
* an arm of a ``when (subject)`` that is exactly ``Owner.ENTRY -> <literal>``
  (a provider's ``hasFeature`` selector), which stops compiling without it.

A mention is judged by its owner, never by its name alone: a constant of the
same name on another object (``Routes.ENTRY``) is not the entry. A file that
never spells the enum's name cannot reach its entries, so such a file is left
alone whatever it spells; a file that spells both is judged mention by mention
and every shape but the two above keeps the entry.

Everything is refused toward keeping the entry:

* the enum is used dynamically (``values()``, ``entries``, ``valueOf``, a class
  literal: :attr:`Resolution.notes`, a method reference or a Java class literal of
  it), or any file spells ``EnumSet``, ``EnumMap`` or ``.ordinal``;
* a Java file spells both the enum and the entry, or a type alias or an import
  alias names the enum;
* a comment sits beside the entry or the arm (it may be about the flag), the
  arm lists several conditions or its body is not a literal, the ``when`` would
  be left without an arm, or the entry is the enum's only one;
* the edited file does not parse as cleanly as it did.

Any library that stores, sends or decodes an enum by name can reach it through another type this
pass cannot follow, and a list of them always misses one. That does not keep the entry: it is
deleted, and every deletion gets an :data:`ENUM_DATA_PATH` row, so the pull request always warns,
naming the known libraries found in the checkout when there are any.
"""

from __future__ import annotations

import logging
import os
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from pathlib import Path

import tree_sitter_kotlin
from tree_sitter import Language, Node, Parser

from flag_cleanup import source_index
from flag_cleanup.cross_file_keys import ENUM_ENTRY, NOT_A_READ, KeyDeclaration, Resolution
from flag_cleanup.tree_walk import preorder

logger = logging.getLogger(__name__)

_PARSER = Parser(Language(tree_sitter_kotlin.language()))

#: ``bindings`` kinds: the entry that was deleted and each ``when`` arm of it.
REMOVED_ENUM_ENTRY = "removed enum entry"
REMOVED_ENUM_BRANCH = "removed enum branch"
#: One row per deleted entry, always: a framework this pass does not know can carry the enum by
#: name through another type. ``(declaring file, kind, "<entry>: <libraries found, or empty>")``.
ENUM_DATA_PATH = "enum data path"

_SUFFIXES = (".kt", ".kts", ".java")
_LITERAL_BODIES = frozenset({"number_literal", "string_literal"})
_BOOLEANS = frozenset({"true", "false"})


@dataclass(frozen=True)
class Outcome:
    #: ``path -> new text`` for each file edited.
    texts: dict[str, str]
    #: Whether a path may still be written (re-asked right before the write).
    writable: Callable[[str], bool]
    #: ``(path, kind, text)`` rows, paths relative to the checkout.
    rows: tuple[tuple[str, str, str], ...]
    resolution: Resolution


def remove(
    resolution: Resolution,
    repo_dir: str,
    current: Callable[[str], str],
) -> Outcome | None:
    """The edits that delete each never-read enum entry, or None for none.

    ``current`` gives a file's text as it stands now. Entries are judged one
    at a time against that text, each edit seeing the earlier ones.
    """
    if resolution.notes:
        return None
    candidates = [
        d for d in resolution.entries if d.kind == ENUM_ENTRY and d.path.endswith(".kt") and d.owner
    ]
    folded = {
        ref.declaration
        for refs in resolution.readers.values()
        for ref in refs
        if ref.declaration is not None
    }
    candidates = [d for d in candidates if d not in folded and _only_unread(resolution, d)]
    if not candidates:
        return None
    listing = _Listing(repo_dir, current)
    if listing.failed:
        return None
    sources = listing.texts
    texts: dict[str, str] = {}
    rows: list[tuple[str, str, str]] = []
    gone: list[KeyDeclaration] = []
    for decl in candidates:
        found = _plan(decl, listing)
        if found is None:
            continue
        edits, branch_rows = found
        for path, text in edits.items():
            texts[path] = text
            sources[path] = text
        rows.append((os.path.relpath(decl.path, repo_dir), REMOVED_ENUM_ENTRY, decl.entry))
        libraries = data_paths([*listing.texts.values(), *listing.links.values()])
        rows.append((os.path.relpath(decl.path, repo_dir), ENUM_DATA_PATH, f"{decl.entry}: {', '.join(libraries)}"))
        rows.extend((os.path.relpath(p, repo_dir), REMOVED_ENUM_BRANCH, t) for p, t in branch_rows)
        gone.append(decl)
    if not gone:
        return None
    entries = {d.entry for d in gone}
    return Outcome(
        texts,
        listing.writable,
        tuple(rows),
        replace(
            resolution,
            refusals=tuple(r for r in resolution.refusals if r.entry not in entries),
            entries=tuple(d for d in resolution.entries if d not in gone),
        ),
    )


def _only_unread(resolution: Resolution, decl: KeyDeclaration) -> bool:
    """Every refusal about the entry is a mention no reader rule claims."""
    return all(r.reason == NOT_A_READ for r in resolution.refusals if r.entry == decl.entry)


class _Listing:
    """The checkout's Kotlin and Java files from the run's shared listing, by
    the path they are spelled under the checkout (never the resolved target,
    which is where a symlink would send a write)."""

    def __init__(self, repo_dir: str, current: Callable[[str], str]) -> None:
        self.root = Path(source_index.checkout_root(repo_dir)).resolve()
        self.texts: dict[str, str] = {}
        #: Spelled paths that are symlinks or resolve outside the checkout.
        self.unsafe: set[str] = set()
        #: Resolved path -> the spelled paths that reach it.
        self.reached: dict[str, list[str]] = {}
        self.failed = False
        #: Text of each source symlink the listing leaves out (one that points
        #: outside the checkout is not listed at all).
        self.links: dict[str, str] = {}
        for link in source_index.symlinks(repo_dir):
            if link.suffix in _SUFFIXES and not link.is_dir():
                try:
                    self.links[str(link)] = link.read_text(encoding="utf-8")
                except (OSError, UnicodeDecodeError):
                    self.links[str(link)] = ""
        for suffix in _SUFFIXES:
            try:
                listed = source_index.files(repo_dir, (suffix,), with_ignored=True)
            except ValueError:
                continue
            for item in listed:
                key = str(item.path)
                try:
                    self.texts[key] = current(key)
                except (OSError, UnicodeDecodeError):
                    self.failed = True
                    return
                self.reached.setdefault(item.resolved, []).append(key)
                if not self.writable(key):
                    self.unsafe.add(key)

    def writable(self, path: str) -> bool:
        """Whether ``path`` is a plain file below the resolved checkout root."""
        try:
            if Path(path).is_symlink():
                return False
            return Path(path).resolve().is_relative_to(self.root)
        except OSError:
            return False


def _bare(name: str, text: str) -> bool:
    """Whether ``text`` spells ``name`` other than as ``Type.NAME`` of some type."""
    return re.search(rf"(?<![\w$.]){re.escape(name)}(?![\w$])", text) is not None


#: Lookups of an enum by name or in bulk, whose type may be a type parameter. A captured name
#: starts only where its run of name characters starts: a start inside the run rescans the rest
#: of it, which is quadratic on a long dotted run.
_GENERIC = re.compile(
    r"\b(?:enumValues|enumValueOf|enumEntries)\s*<\s*([\w.?]*)"
    r"|(?<![\w.])([\w.]+)::class(?:\.java|\.javaObjectType)?\s*\.(?:enumConstants|java\.enumConstants)"
    r"|\bEnumSet\s*\.\s*(?:allOf|complementOf|noneOf)\s*\(\s*([\w.]*)"
    r"|\.\s*(?:enumConstants|getEnumConstants|declaringJavaClass|declaringClass)\b()"
    r"|\b(?:EnumMap|Enum\.valueOf)\b()"
)
_ENUM_CLASS = re.compile(r"\benum\s+class\s+(\w+)")
_ENUM_JAVA = re.compile(r"\benum\s+(\w+)")
_MEMBERS = re.compile(r"\b(?:EnumSet|EnumMap|enumValues|enumValueOf|enumEntries|enumConstants|getEnumConstants|declaringJavaClass|javaClass)\b")
_CLASS_LITERAL = re.compile(r"(?<![\w$])([\w$]+)\s*::\s*class\b|(?<![\w$)\]])::\s*class\b")


#: Libraries that store, send or decode an enum by the entry's name, and a reified lookup: any of
#: them anywhere in the checkout may carry the entry through a type this pass cannot follow, so
#: the entry still goes and the pull request says so. ``(label, pattern)``.
_DATA_PATHS: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (label, re.compile(pattern))
    for label, pattern in (
        ("Gson", r"\bcom\.google\.gson\b"),
        ("Jackson", r"\b(?:com\.fasterxml\.jackson|tools\.jackson)\b"),
        ("Moshi", r"\bcom\.squareup\.moshi\b"),
        ("kotlinx.serialization", r"\bkotlinx\.serialization\b"),
        ("Room", r"\bandroidx\.room\b"),
        ("JPA", r"\b(?:javax|jakarta)\.persistence\b"),
        ("Hibernate", r"\borg\.hibernate\b"),
        ("Realm", r"\bio\.realm\b"),
        ("Protocol Buffers", r"\bcom\.google\.protobuf\b"),
        ("Parcelable", r"\b(?:android\.os\.Parcelable|kotlinx\.parcelize)\b"),
        ("Java serialization", r"\b(?:java\.io\.Serializable|ObjectInputStream|ObjectOutputStream)\b"),
        ("reflection", r"\b(?:kotlin\.reflect|java\.lang\.reflect)\b|\bClass\.forName\b"),
        ("DataStore", r"\bandroidx\.datastore\b"),
        ("SharedPreferences", r"\bSharedPreferences\b"),
        ("Spring", r"\borg\.springframework\b"),
        ("Retrofit", r"\bretrofit2\b"),
        ("Ktor", r"\bio\.ktor\b"),
        ("reified generics", r"\breified\b"),
    )
)

#: Spelled anywhere in the checkout, these can reach the enum through another type's values.
_ANYWHERE = re.compile(r"\bEnumSet\b|\bEnumMap\b|(?:\.|::)\s*ordinal\b")


def data_paths(texts: "Iterable[str]") -> list[str]:
    """The labels of :data:`_DATA_PATHS` that any of ``texts`` spells, in the list's order."""
    joined = list(texts)
    return [label for label, pattern in _DATA_PATHS if any(pattern.search(t) for t in joined)]


def _reflected(text: str, owner: str) -> re.Match[str] | None:
    """A class literal of the enum or of a value (a lower-case name): not one of another type."""
    for found in _CLASS_LITERAL.finditer(text):
        target = found.group(1)
        if target is None or target == owner or not target[0].isupper():
            return found
    return re.search(rf"(?<![\w$]){re.escape(owner)}\s*\.\s*class\b", text)


def _enumerable(owner: str, listing: _Listing) -> bool:
    """Whether any JVM file of the checkout can list or look the enum up by name.

    Closed: a file naming the enum beside a bulk or by-name lookup, a static import of its
    members, or any generic lookup whose type is not a different enum declared in the checkout.
    """
    other_enums: set[str] = set()
    named_texts = {**listing.texts, **listing.links}
    texts = list(named_texts.values())
    for text in texts:
        other_enums.update(_ENUM_CLASS.findall(text))
        other_enums.update(_ENUM_JAVA.findall(text))
    other_enums.discard(owner)
    named = _word(owner)
    qualified = re.compile(rf"\b{re.escape(owner)}\s*(?:\.\s*|::\s*)(?:values|entries|valueOf)\b|\bcompareTo\b")
    own = re.compile(rf"\benum\s+class\s+{re.escape(owner)}\b")
    # Inside the enum's own file a bare `values()`, `valueOf(` or `entries` is the enum's.
    bare = re.compile(r"(?<![\w$.])(?:values|valueOf)\s*\(|(?<![\w$])entries\b")
    static = re.compile(rf"\bimport\s+(?:static\s+)?[\w.]*\b{re.escape(owner)}\s*\.\s*[\w*]+")
    for path, text in named_texts.items():
        anywhere = _ANYWHERE.search(text)
        if anywhere:
            logger.warning("keeping enum %s entries: %s spells %s", owner, path, anywhere.group(0).strip())
            return True
        for found in _GENERIC.finditer(text):
            kind = next((g for g in found.groups() if g is not None), "")
            concrete = kind.split(".")[-1].rstrip("?")
            if not concrete or concrete == owner or concrete not in other_enums:
                logger.warning("keeping enum %s entries: %s can look the enum up (%s)", owner, path, found.group(0).strip())
                return True
        if named.search(text):
            hit = _MEMBERS.search(text) or qualified.search(text) or (
                own.search(text) and bare.search(text)
            ) or static.search(text) or _reflected(text, owner)
            if hit:
                logger.warning("keeping enum %s entries: %s names it beside %s", owner, path, hit.group(0).strip())
                return True
    return False


def _alias(owner: str) -> re.Pattern[str]:
    """A ``typealias`` naming the enum. A type parameter list holds no ``<``, ``>`` or ``=``, so an
    unclosed one stops at the next of them instead of scanning to the end of the file once per
    occurrence."""
    return re.compile(rf"\btypealias\s+\w+\s*(?:<[^<>=]*>)?\s*=\s*[\w.]*\b{re.escape(owner)}\b")


_DECLARING_PARENTS = frozenset(
    {"variable_declaration", "parameter", "class_parameter", "object_declaration", "class_declaration",
     "function_declaration", "enum_entry", "type_alias", "type_parameter"}
)


def _declares(scope: Node, name: str, before: int | None, use: Node | None = None) -> bool:
    """Whether ``scope`` itself declares ``name`` for the ``use``: a property, object or class among
    its members or statements (a local only once declared), or a parameter. A primary-constructor
    parameter without ``val``/``var`` is in scope only in initializers, ``init`` blocks and property
    initializers, never inside a member function, accessor or secondary constructor."""
    def named(node: Node) -> bool:
        return any(c.type == "identifier" and c.text.decode("utf-8") == name for c in node.children)

    def inside_member(node: Node | None) -> bool:
        while node is not None and node.id != scope.id:
            if node.type in ("function_declaration", "secondary_constructor", "getter", "setter"):
                return True
            node = node.parent
        return False

    for child in scope.children:
        if child.type in ("property_declaration",):
            if any(v.type == "variable_declaration" and named(v) for v in child.children):
                if before is None or child.end_byte <= before:
                    return True
        elif child.type in ("object_declaration", "class_declaration") and named(child):
            return True
        elif child.type == "class_parameters":
            for p in child.children:
                if p.type == "class_parameter" and named(p):
                    if any(c.type in ("val", "var") for c in p.children) or not inside_member(use):
                        return True
        elif child.type in ("function_value_parameters", "lambda_parameters"):
            if any(named(p) or (p.type == "identifier" and p.text.decode("utf-8") == name) for p in child.children):
                return True
        elif child.type == "primary_constructor":
            if _declares(child, name, None, use):
                return True
    return False


def _unbound_use(name: str, text: str) -> bool:
    """Whether the Kotlin ``text`` spells ``name`` bare somewhere ordinary resolution does not bind to
    a declaration of the same file that encloses the use (a top-level or member declaration, a local
    declared earlier, a parameter). Context-sensitive resolution of an enum entry applies only when
    that fails, so a use that is bound there is not the entry. Unparseable text is unbound."""
    root = _PARSER.parse(text.encode("utf-8")).root_node
    if root.has_error:
        return True
    for node in preorder(root):
        if node.type != "identifier" or node.text.decode("utf-8") != name:
            continue
        parent = node.parent
        if parent is None or parent.type in _DECLARING_PARENTS and any(
            c.id == node.id for c in parent.children[:3] if c.type == "identifier"
        ):
            continue  # a declaration, not a use
        if parent.type in ("import_header", "package_header", "qualified_identifier", "user_type"):
            if parent.type != "user_type":
                continue
            continue
        if parent.type == "navigation_expression" and parent.children and parent.children[0].id != node.id:
            continue  # `Type.NAME`: a member selection, never a bare name
        if parent.type == "navigation_suffix":
            continue
        scope = parent
        bound = False
        while scope is not None:
            if _declares(scope, name, node.start_byte if scope.type in ("block", "lambda_literal", "statements") else None, node):
                bound = True
                break
            scope = scope.parent
        if not bound:
            return True
    return False


def _word(name: str) -> re.Pattern[str]:
    return re.compile(rf"(?<![A-Za-z0-9_$]){re.escape(name)}(?![A-Za-z0-9_$])")


def _plan(
    decl: KeyDeclaration, listing: _Listing
) -> tuple[dict[str, str], list[tuple[str, str]]] | None:
    """The edits for one entry, or None when any mention is not provably
    the entry's declaration or a deletable arm."""
    owner, name = decl.owner or "", decl.name
    has_owner, has_name = _word(owner), _word(name)
    sources = listing.texts
    reaching = listing.reached.get(str(Path(decl.path).resolve()), [])
    if len(reaching) != 1:
        return None
    declaring = reaching[0]
    spelled = [link for link, text in listing.links.items() if _word(name).search(text) and _word(owner).search(text)]
    if spelled:
        logger.warning("keeping enum entry %s: %s is a symlink that spells it", decl.entry, spelled[0])
        return None
    if _enumerable(owner, listing):
        return None
    arms: dict[str, list[Node]] = {}
    trees: dict[str, Node] = {}
    entry_node: Node | None = None
    alias = _alias(owner)
    for path, text in sources.items():
        if alias.search(text):
            return None
        if not has_name.search(text) or not has_owner.search(text):
            # A file that never names the enum can still reach the entry through a
            # context-sensitive bare name (`when (x) { OLD -> ... }`, a static import):
            # only a `Type.NAME` of another type is not it.
            if _bare(name, text) and (not path.endswith(".kt") or _unbound_use(name, text)):
                logger.warning("keeping enum entry %s: %s spells the bare name", decl.entry, path)
                return None
            continue
        if path in listing.unsafe:
            # Never written through, and never trusted: a symlink, or a file
            # outside the checkout, that spells the entry.
            logger.warning(
                "keeping enum entry %s: %s spells it and is a symlink or lies outside the checkout",
                decl.entry,
                path,
            )
            return None
        if not path.endswith((".kt", ".kts")):
            return None
        tree = _PARSER.parse(text.encode("utf-8")).root_node
        trees[path] = tree
        for node in preorder(tree):
            if node.type == "import_header" and re.search(r"\bas\b", node.text.decode("utf-8")):
                if has_owner.search(node.text.decode("utf-8")):
                    return None
            elif node.type == "string_content" and has_name.search(node.text.decode("utf-8")):
                return None
            elif node.type == "identifier" and node.text.decode("utf-8") == name:
                kind = _classify(node, owner, path == declaring)
                if kind == "entry":
                    if entry_node is not None:
                        return None
                    entry_node = node.parent
                elif isinstance(kind, Node):
                    arms.setdefault(path, []).append(kind)
                else:
                    return None
    if entry_node is None or declaring not in trees:
        return None
    body = entry_node.parent
    siblings = [c for c in body.children if c.type == "enum_entry"] if body is not None else []
    if len(siblings) < 2:
        return None

    edits: dict[str, str] = {}
    rows: list[tuple[str, str]] = []
    for path, nodes in arms.items():
        ranges = [_arm_range(arm, sources[path].encode("utf-8")) for arm in nodes]
        if any(r is None for r in ranges):
            return None
        spans = sorted(r for r in ranges if r is not None)
        edit = _apply(sources[path], spans)
        if edit is None:
            return None
        edit = _drop_stranded_import(edit, owner)
        if _errors(edit) and not trees[path].has_error:
            return None
        edits[path] = edit
        rows.extend((path, _one_line(arm.text.decode("utf-8"))) for arm in nodes)
    span = _entry_range(entry_node, sources[declaring])
    if span is None:
        return None
    text = edits.get(declaring, sources[declaring])
    if declaring in edits:
        # The arm edit moved bytes in the declaring file: re-find the entry.
        tree = _PARSER.parse(text.encode("utf-8")).root_node
        again = _find_entry(tree, owner, name)
        span = _entry_range(again, text) if again is not None else None
        if span is None:
            return None
    edit = _apply(text, [span])
    if edit is None or (_errors(edit) and not trees[declaring].has_error):
        return None
    if _entry_names(edit, owner) != _entry_names(text, owner, without=name):
        return None
    edits[declaring] = edit
    return edits, rows


def _classify(node: Node, owner: str, in_declaring_file: bool) -> str | Node | None:
    """``"entry"`` for the declaration, the ``when`` arm for ``Owner.NAME ->
    <literal>`` that may go, None for every other mention."""
    parent = node.parent
    if parent is None:
        return None
    if parent.type == "enum_entry":
        cls = parent.parent.parent if parent.parent is not None else None
        if (
            in_declaring_file
            and parent.named_children
            and parent.named_children[0].id == node.id
            and cls is not None
            and cls.type == "class_declaration"
            and _class_name(cls) == owner
        ):
            return "entry"
        return None
    if parent.type != "navigation_expression" or len(parent.named_children) != 2:
        return None
    receiver, selector = parent.named_children
    if selector.id != node.id or receiver.type != "identifier" or receiver.text.decode("utf-8") != owner:
        return None
    arm = parent.parent
    if arm is None or arm.type != "when_entry":
        return None
    conditions = [c for i, c in enumerate(arm.children) if arm.field_name_for_child(i) == "condition"]
    if len(conditions) != 1 or conditions[0].id != parent.id:
        return None
    body = arm.named_children[-1] if arm.named_children else None
    if body is None or body.id == parent.id:
        return None
    if not _literal(body):
        return None
    return arm


def _literal(body: Node) -> bool:
    if body.type == "identifier":
        return body.text.decode("utf-8") in _BOOLEANS
    if body.type == "number_literal":
        return True
    return body.type == "string_literal" and not any(
        n.type in ("interpolation", "string_interpolation") or "interpolation" in n.type for n in preorder(body)
    )


def _class_name(cls: Node) -> str:
    named = cls.child_by_field_name("name")
    return named.text.decode("utf-8") if named is not None else ""


def _find_entry(tree: Node, owner: str, name: str) -> Node | None:
    for node in preorder(tree):
        if node.type == "enum_entry" and node.named_children and node.named_children[0].text.decode("utf-8") == name:
            cls = node.parent.parent if node.parent is not None else None
            if cls is not None and cls.type == "class_declaration" and _class_name(cls) == owner:
                return node
    return None


def _entry_names(text: str, owner: str, without: str = "") -> list[str]:
    tree = _PARSER.parse(text.encode("utf-8")).root_node
    names: list[str] = []
    for node in preorder(tree):
        if node.type == "class_declaration" and _class_name(node) == owner:
            for child in node.children:
                if child.type == "enum_class_body":
                    names = [
                        e.named_children[0].text.decode("utf-8")
                        for e in child.children
                        if e.type == "enum_entry" and e.named_children
                    ]
    return [n for n in names if n != without]


def _errors(text: str) -> bool:
    return _PARSER.parse(text.encode("utf-8")).root_node.has_error


def _one_line(text: str) -> str:
    return " ".join(text.split())


def _line_bounds(data: bytes, start: int, end: int) -> tuple[int, int]:
    """The start of ``start``'s line and the end of ``end``'s (after its newline)."""
    begin = data.rfind(b"\n", 0, start) + 1
    stop = data.find(b"\n", end)
    return begin, len(data) if stop < 0 else stop + 1


def _commented(node: Node) -> bool:
    """A comment sits directly before ``node`` or on the line it ends."""
    before, after = node.prev_sibling, node.next_sibling
    if before is not None and "comment" in before.type:
        return True
    return after is not None and "comment" in after.type


def _arm_range(arm: Node, data: bytes) -> tuple[int, int] | None:
    when = arm.parent
    if when is None or when.type != "when_expression":
        return None
    if not any(c.type == "when_subject" for c in when.children):
        return None
    if sum(1 for c in when.children if c.type == "when_entry") < 2 or _commented(arm):
        return None
    return _whole_lines(data, arm.start_byte, arm.end_byte)


def _whole_lines(data: bytes, start: int, end: int) -> tuple[int, int] | None:
    begin, stop = _line_bounds(data, start, end)
    if data[begin:start].strip() or data[end:stop].strip():
        return None
    return begin, stop


def _entry_range(entry: Node | None, text: str) -> tuple[int, int] | None:
    if entry is None or _commented(entry) and (entry.next_sibling is None or "comment" in entry.next_sibling.type):
        return None
    before = entry.prev_sibling
    if before is not None and "comment" in before.type:
        return None
    data = text.encode("utf-8")
    after = entry.next_sibling
    if after is not None and after.type == ",":
        whole = _whole_lines(data, entry.start_byte, after.end_byte)
        if whole is not None:
            return whole
        start, end = entry.start_byte, after.end_byte
        stop = data.find(b"\n", end)
        rest = data[end : len(data) if stop < 0 else stop]
        if rest.strip():
            end += len(rest) - len(rest.lstrip(b" \t"))
        else:
            while start > 0 and data[start - 1 : start] in (b" ", b"\t"):
                start -= 1
        return start, end
    # The last entry with no comma after it: the comma before it goes too.
    previous = before
    if previous is None or previous.type != "," or previous.prev_sibling is None:
        return None
    if previous.prev_sibling.type != "enum_entry":
        return None
    if after is not None and "comment" in after.type:
        return None
    return previous.start_byte, entry.end_byte


def _apply(text: str, spans: list[tuple[int, int]]) -> str | None:
    data = text.encode("utf-8")
    last = len(data) + 1
    for start, end in sorted(spans, reverse=True):
        if end > last or start >= end:
            return None
        data = data[:start] + data[end:]
        last = start
    return data.decode("utf-8")


def _drop_stranded_import(text: str, owner: str) -> str:
    """The plain import of ``owner``, once nothing else in the file spells it."""
    data = text.encode("utf-8")
    tree = _PARSER.parse(data).root_node
    word = _word(owner)
    for node in tree.children:
        if node.type != "import_list":
            continue
        for header in node.children:
            if header.type != "import_header":
                continue
            spelled = header.text.decode("utf-8")
            if not re.fullmatch(rf"import\s+[\w.]*\.{re.escape(owner)}", spelled.strip()):
                continue
            rest = (data[: header.start_byte] + data[header.end_byte :]).decode("utf-8")
            if word.search(rest):
                continue
            span = _whole_lines(data, header.start_byte, header.end_byte)
            if span is not None:
                return (data[: span[0]] + data[span[1] :]).decode("utf-8")
    return text
