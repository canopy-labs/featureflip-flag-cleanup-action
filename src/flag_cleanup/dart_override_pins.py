"""Drop the Riverpod overrides that give a removed flag its kept value.

``isEnabledProvider(Flag.x).overrideWithValue(true)`` in a test gives the flag
a value. Once the run folded every read, the override answers nobody. This
module drops the ones that set the kept value. Everything else is left as
written, for :mod:`flag_cleanup.dart_provider_overrides` to name.

**Nothing reads the entry through the provider any more** (:class:`_Census`).
Only then does an override change nothing. In the application's code, in the
test helpers and in the file edited, every spelling of the provider must be
its declaration, an override, or a call on ANOTHER declared entry. A call on a
variable may be handed the entry, so it counts as a read, unless it sits in a
class or function that nothing there names.

**All of a file's overrides of the entry, or none.** Riverpod does not allow
the number of overrides of a scope to change between two pumps, so a file
keeping one of them keeps them all. An override in a file with no ``main``, or
that another file imports, is a shared helper's, which other files combine
with their own: it is kept, and so is every other one.

**Only a list that Riverpod alone sees.** It is written as the ``overrides:``
of a ``ProviderScope`` or ``ProviderContainer`` of Riverpod's own, or handed
to a function of the same file that does nothing with it but pass it, or its
elements, to one. Any other code may count, index or compare its elements.

**A test of the removed value stays**, even beside a test that does the same
with the kept value and asserts the opposite: tests share the application's
state (a cache at the top level, a dialog shown once), so their order may
decide what each one sees.
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote

from tree_sitter import Node

from flag_cleanup import cross_file_keys as xk
from flag_cleanup import cross_file_dart, dart_entry_accessors, dart_namespace, source_index

_COMMENTS = dart_entry_accessors._COMMENTS
_text = dart_entry_accessors._text
_named = dart_entry_accessors._named
_BOOLEANS = {"true": True, "false": False}
#: The declarations of a program whose every use must spell their name.
_NAMED_WHOLE = frozenset({"class_definition", "function_signature"})
#: What declares a provider: any other parent is taken for a use of it.
_DECLARING = frozenset({"static_final_declaration", "initialized_identifier", "initialized_variable_definition"})
#: Riverpod's own that take ``overrides:``, with their constructors.
_SCOPES = {"ProviderScope": (None,), "ProviderContainer": (None, "test")}
_FILE_END = re.compile(rb"""\.dart['"]""")
#: A directive whose URI is not one plain string: adjacent strings, an escape.
#: One pattern each, so that the search can look for the word.
_ODD_URIS = tuple(
    re.compile(word + rb"""\s+r?['"][^;'"\n]*(?:\\|['"]\s*r?['"])""") for word in (b"import", b"export", b"part")
)
_MAIN = re.compile(rb"^(?:[\w<>]+\s+)?main\s*\(", re.M)


@dataclass(frozen=True)
class Edit:
    path: str
    before: str
    after: str


@dataclass(frozen=True)
class _Override:
    """One ``provider(entry).override…(value)``, by its sibling nodes."""

    nodes: tuple[Node, ...]
    #: The boolean literal it sets, or None.
    value: bool | None

    @property
    def start(self) -> int:
        return self.nodes[0].start_byte

    @property
    def end(self) -> int:
        return self.nodes[-1].end_byte


def settle(
    repo_dir: str,
    paths: Iterable[str],
    accessors: tuple[str, ...],
    negated: frozenset[str],
    resolution: xk.Resolution,
    kept: bool,
) -> list[Edit]:
    """The edits to the run's test files among ``paths``, judged on what is on
    disk after the fold to ``kept``. ``negated`` accessors, held by
    ``accessors`` too, answer the opposite."""
    entries = _entries(resolution)
    if not entries or not accessors:
        return []
    names = {e.rpartition(".")[2].encode() for e in entries}
    wanted = []
    providers: set[str] = set()
    for path in sorted(set(paths)):
        data = _read(path)
        if data is not None and b".override" in data and any(n in data for n in names):
            overridden = {_text(o.nodes[0]) for o in _overrides_in(dart_namespace.parse(data), accessors, entries)}
            if overridden:
                providers |= overridden
                wanted.append(path)
    if not wanted:
        return []
    # An override answers reads through its own provider and no other accessor.
    accessors = tuple(sorted(providers))
    census = _Census(repo_dir, accessors, entries)
    edits = []
    for path in wanted:
        data = _read(path)
        if data is None or not census.unread_in(path):
            continue
        after = _settle_file(path, repo_dir, data, accessors, entries, kept, negated)
        if after != data:
            edits.append(Edit(path, data.decode("utf-8"), after.decode("utf-8")))
    return edits


def overrides(
    source: str, accessors: tuple[str, ...], resolution: xk.Resolution
) -> tuple[tuple[int, int, str], ...]:
    """``(line, the line naming the entry, "call\\nvalue")`` of each override
    of an entry in ``source``."""
    return tuple(
        (
            o.nodes[0].start_point[0] + 1,
            # The argument ends with the entry's name.
            _sole_argument(o.nodes[1]).end_point[0] + 1,
            f"{''.join(''.join(_text(n) for n in o.nodes[:2]).split())}\n{str(o.value).lower()}",
        )
        for o in _overrides_in(dart_namespace.parse(source.encode("utf-8")), accessors, _entries(resolution))
    )


def _entries(resolution: xk.Resolution) -> frozenset[str]:
    return frozenset(
        f"{ref.declaration.owner}.{ref.declaration.name}"
        for refs in resolution.readers.values()
        for ref in refs
        if ref.declaration is not None and ref.declaration.entry
    )


def _read(path: str) -> bytes | None:
    try:
        data = Path(path).read_bytes()
        data.decode("utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    return data


def _odd_uri(data: bytes) -> bool:
    for pattern in _ODD_URIS:
        for match in pattern.finditer(data):
            line = data[data.rfind(b"\n", 0, match.start()) + 1 : match.start()]
            if not line.rpartition(b";")[2].strip():
                return True
    return False


def _files_named(data: bytes, folder: str) -> Iterator[str]:
    """The file each string ending in ``.dart`` names from ``folder``: the URI
    of every directive, a conditional one included, and some texts. A
    ``package:`` URI is under a ``lib``, so it never names a test file."""
    for match in _FILE_END.finditer(data):
        start = max(data.rfind(quote, 0, match.start()) for quote in (b"'", b'"')) + 1
        uri = unquote(data[start : match.end() - 1].decode("utf-8", "replace"))
        if not uri.startswith(("package:", "dart:")):
            yield os.path.normpath(os.path.join(folder, uri.removeprefix("file://")))


# -- does anything still read the entry through the provider? ----------------


class _Census:
    """What the checkout, as the fold left it, still does with the providers.

    ``shared`` files are the application's code and the test files without a
    ``main``, or that another file names: any test may run them. Any other
    test file with a ``main`` runs on its own.
    """

    def __init__(self, repo_dir: str, accessors: tuple[str, ...], entries: frozenset[str]):
        self.accessors, self.entries = accessors, entries
        ctx = dart_entry_accessors._context(repo_dir)
        self.others = _other_entries(ctx, entries)
        #: What may read an entry: the providers, and the classes Riverpod
        #: generates for them, which its version 2 lets anyone construct.
        self.words = (*accessors, *(w for a in accessors for w in _generated(a)))
        self.shared: list[tuple[str, bytes]] = []
        self.tests: dict[str, bytes] = {}
        self.trees: dict[str, Node] = {}
        #: Classes and functions that may read the entry and nothing shared runs.
        self.unnamed: set[str] = set()
        self.open = False
        spelled = [a.encode() for a in accessors]
        in_tests: dict[str, bool] = {}
        files: list[tuple[str, bytes]] = []
        named: set[str] = set()
        homes: dict[str, str] = {}
        for listed in source_index.files(repo_dir, {".dart"}, with_ignored=True):
            path = str(listed.path)
            folder = os.path.dirname(path)
            if folder not in in_tests:
                in_tests[folder] = dart_entry_accessors._is_test_file(ctx, path)
                homes[folder] = os.path.realpath(folder)
            try:
                data = listed.path.read_bytes()
            except OSError:
                self.open = True
                return
            if _odd_uri(data):
                self.open = True
                return
            files.append((path, data))
            here = os.path.join(homes[folder], os.path.basename(path))
            named.update(name for name in _files_named(data, homes[folder]) if name != here)
        for path, data in files:
            folder, name = os.path.split(path)
            if in_tests[folder]:
                # Parsed only where it matters: `main` may be a word of a text.
                alone = named.isdisjoint((os.path.join(homes[folder], name), os.path.realpath(path)))
                if alone and _MAIN.search(data) and (
                    not any(a in data for a in spelled) or self._declares_main(path, data)
                ):
                    self.tests[path] = data
                    continue
                # A helper's own override of the entry is combined with the
                # lists of the files that import it.
                if self._overrides_entry(path, data):
                    self.open = True
                    return
            self.shared.append((path, data))
        self.open = not self._shared_unread()

    def _declares_main(self, path: str, data: bytes) -> bool:
        return any(
            n.type == "function_signature" and dart_entry_accessors._name_of(n) == "main"
            for n in self._tree(path, data).children
        )

    def _overrides_entry(self, path: str, data: bytes) -> bool:
        if b".override" not in data or not any(a.encode() in data for a in self.accessors):
            return False
        return any(True for _ in _overrides_in(self._tree(path, data), self.accessors, self.entries))

    def _tree(self, path: str, data: bytes) -> Node:
        if path not in self.trees:
            self.trees[path] = dart_namespace.parse(data)
        return self.trees[path]

    def unread_in(self, path: str) -> bool:
        """Whether no test of ``path`` can read an entry through a provider."""
        if self.open or os.path.realpath(path) not in {os.path.realpath(p) for p in self.tests}:
            return False
        data = _read(path)
        if data is None:
            return False
        program = self._tree(path, data)
        if program.has_error:
            return False
        return all(
            self._use_of(node) == "free" for w in self.words for node in self._spelled(path, data, w)
        ) and not any(True for name in self.unnamed for _ in self._spelled(path, data, name))

    def _shared_unread(self) -> bool:
        """No spelling of a provider in a shared file may read an entry."""
        for path, data in self.shared:
            for word in self.words:
                if word not in self.accessors and _generated_in(path, data, word):
                    continue
                for node in self._spelled(path, data, word):
                    use = "read" if node is None else self._use_of(node)
                    if use == "read" or (use == "dynamic" and not self._unnamed(path, node)):
                        return False
        return True

    def _use_of(self, node: Node) -> str:
        use = _use(node, self.entries, self.others)
        # An override through the generated class is not one this drops.
        return "read" if use == "free" and _text(node) not in self.accessors and _overridden(node) else use

    def _spelled(self, path: str, data: bytes, word: str) -> Iterator[Node | None]:
        """Each identifier spelling ``word`` outside comments; None when the
        file does not parse."""
        raw = word.encode()
        if raw not in data:
            return
        offsets = [m.start() for m in re.finditer(rb"(?<![\w$])" + re.escape(raw) + rb"(?![\w$])", data)]
        if not offsets:
            return
        program = self._tree(path, data)
        if program.has_error:
            yield None
            return
        for offset in offsets:
            node = program.descendant_for_byte_range(offset, offset + len(raw))
            if node is not None and node.type in ("identifier", "type_identifier"):
                if not any(a.type in _COMMENTS for a in dart_entry_accessors._ancestors(node)):
                    yield node

    def _unnamed(self, path: str, node: Node) -> bool:
        """Whether the class or function holding ``node`` is named only by
        itself and by others of which the same holds, so no shared file runs
        it. Their names go to :attr:`unnamed`, for each test file to be asked."""
        first = _top_level(node)
        if first is None:
            return False
        pending, dead = [first[1]], {(path, first[0].start_byte)}
        while pending:
            name = pending.pop()
            if any(name.encode() in d and not self._declares_main(p, d) for p, d in self.tests.items()):
                return False
            self.unnamed.add(name)
            for where, data in self.shared:
                for spelled in self._spelled(where, data, name):
                    holder = None if spelled is None else _top_level(spelled)
                    if holder is None:
                        return False
                    if (where, holder[0].start_byte) not in dead:
                        dead.add((where, holder[0].start_byte))
                        pending.append(holder[1])
        return True


def _top_level(node: Node) -> tuple[Node, str] | None:
    """The class or function of the program ``node`` is in, with its name, or
    None for any other declaration, and for one the toolchain or a generator
    may run."""
    child = node
    while child.parent is not None and child.parent.type != "program":
        child = child.parent
    if child.parent is None:
        return None
    if child.type == "function_body":
        child = _before(child) or child
    if child.type not in _NAMED_WHOLE:
        return None
    above = _before(child)
    if above is not None and above.type == "annotation":
        return None
    name = dart_entry_accessors._name_of(child)
    if name is None or name == "main":
        return None
    return child, name


def _before(node: Node) -> Node | None:
    previous = node.prev_named_sibling
    while previous is not None and previous.type in _COMMENTS:
        previous = previous.prev_named_sibling
    return previous


def _other_entries(ctx, entries: frozenset[str]) -> frozenset[str]:
    """``Owner.name`` of every name proven to be another entry of its enum."""
    found: set[str] = set()
    for owner in {e.rpartition(".")[0] for e in entries}:
        ours = [e.rpartition(".")[2] for e in entries if e.rpartition(".")[0] == owner]
        others = [dart_entry_accessors._other_entries(ctx, dart_entry_accessors.Entry(owner, n)) for n in ours]
        found.update(f"{owner}.{name}" for name in set.intersection(*others))
    return frozenset(found)


def _generated(accessor: str) -> tuple[str, ...]:
    """The classes Riverpod generates for ``flagProvider``."""
    bare = accessor.lstrip("_")
    if not bare.endswith("Provider"):
        return ()
    name = accessor[: len(accessor) - len(bare)] + bare[:1].upper() + bare[1:]
    return tuple(w for w in (name, name.removesuffix("Provider") + "Family") if w != accessor)


def _generated_in(path: str, data: bytes, word: str) -> bool:
    """Whether ``path`` is the generator's own file declaring class ``word``."""
    return path.endswith(".g.dart") and re.search(rb"\bclass " + re.escape(word.encode()) + rb"\b", data) is not None


def _overridden(node: Node) -> bool:
    called = node.next_named_sibling
    after = called.next_named_sibling if called is not None else None
    return any(n is not None and (_member(n) or "").startswith("override") for n in (called, after))


def _use(node: Node, entries: frozenset[str], others: frozenset[str]) -> str:
    """What a spelling of the provider does: ``free`` of the entries, a
    ``read`` of one, or ``dynamic``, a call that may be handed one."""
    parent = node.parent
    if parent is not None and (
        parent.type == "combinator" or parent.type in _DECLARING and dart_entry_accessors._declares(node)
    ):
        return "free"
    following = node.next_named_sibling
    if node.type != "identifier" or following is None or following.type != "selector":
        return "read"
    if _member(following) in ("overrideWith", "overrideWithValue"):
        return "free"  # the whole family's override
    argument = _sole_argument(following)
    if argument is None:
        return "read"
    spelled = _entry_text(argument)
    if spelled is not None and _is_entry(spelled, entries):
        after = following.next_named_sibling
        return "free" if after is not None and (_member(after) or "").startswith("override") else "read"
    if spelled is not None and _is_entry(spelled, others):
        return "free"
    return "dynamic"


def _is_entry(spelled: str, entries: frozenset[str]) -> bool:
    return ".".join(spelled.split(".")[-2:]) in entries


def _entry_text(argument: Node) -> str | None:
    """``Owner.name`` or ``prefix.Owner.name`` as the argument spells it."""
    parts = _named(argument)
    if not parts or parts[0].type != "identifier" or any(_member(p) is None for p in parts[1:]):
        return None
    return ".".join([_text(parts[0]), *(_member(p) or "" for p in parts[1:])])


def _member(selector: Node) -> str | None:
    """``name`` of a ``.name`` selector."""
    inner = _named(selector) if selector.type == "selector" else []
    if len(inner) != 1 or inner[0].type != "unconditional_assignable_selector":
        return None
    name = _named(inner[0])
    return _text(name[0]) if len(name) == 1 and name[0].type == "identifier" else None


def _arguments(selector: Node) -> Node | None:
    inner = _named(selector) if selector.type == "selector" else []
    if len(inner) != 1 or inner[0].type != "argument_part":
        return None
    found = _named(inner[0])
    return found[0] if len(found) == 1 and found[0].type == "arguments" else None


def _sole_argument(selector: Node) -> Node | None:
    arguments = _arguments(selector)
    given = _named(arguments) if arguments is not None else []
    return given[0] if len(given) == 1 and given[0].type == "argument" else None


# -- one test file -----------------------------------------------------------


def _overrides_in(root: Node, accessors, entries: frozenset[str]) -> Iterator[_Override]:
    """Each override of an entry under ``root``, whatever it sets."""
    for node in xk.walk(root):
        if node.type != "identifier" or _text(node) not in accessors:
            continue
        nodes = [node]
        while len(nodes) < 4 and (following := nodes[-1].next_named_sibling) is not None and following.type == "selector":
            nodes.append(following)
        if len(nodes) < 3 or not (_member(nodes[2]) or "").startswith("override"):
            continue
        argument = _sole_argument(nodes[1])
        spelled = _entry_text(argument) if argument is not None else None
        if spelled is not None and _is_entry(spelled, entries):
            yield _Override(tuple(nodes), _literal(nodes))


def _literal(nodes: list[Node]) -> bool | None:
    given = _sole_argument(nodes[3]) if len(nodes) == 4 else None
    parts = _named(given) if given is not None else []
    after = nodes[-1].next_named_sibling
    if len(parts) != 1 or (after is not None and after.type == "selector"):
        return None
    if _member(nodes[2]) == "overrideWithValue":
        return _BOOLEANS.get(_text(parts[0]))
    if _member(nodes[2]) != "overrideWith" or parts[0].type != "function_expression":
        return None
    body = _named(parts[0])[-1]
    held = _named(body)
    if body.type != "function_expression_body" or len(held) != 1 or [c.type for c in body.children][:1] != ["=>"]:
        return None
    return _BOOLEANS.get(_text(held[0]))


def _settle_file(
    path: str, repo_dir: str, data: bytes, accessors, entries: frozenset[str], kept: bool, negated: frozenset[str]
) -> bytes:
    program = dart_namespace.parse(data)
    found = list(_overrides_in(program, accessors, entries))
    if any(o.value is None or o.value == (kept == (_text(o.nodes[0]) in negated)) for o in found):
        return data
    return _drop(data, found, _File(path, repo_dir, program)) or data


# -- dropping an override ----------------------------------------------------


def _drop(data: bytes, found: list[_Override], file: _File) -> bytes | None:
    """``data`` without the overrides, or None when one of them is not a plain
    element of a list only Riverpod sees, or a comment stands where it may be
    about it."""
    # `ProviderScope.overrides` read back, by name or by an object pattern.
    if re.search(rb"(?<!\.)\.overrides\b", data) or any(
        n.type.endswith("_pattern") and b"overrides" in n.text for n in xk.walk(file.program)
    ):
        return None
    by_list: dict[int, tuple[Node, list[_Override]]] = {}
    for override in found:
        listing = override.nodes[0].parent
        if listing is None or listing.type != "list_literal" or not _alone(override):
            return None
        by_list.setdefault(listing.start_byte, (listing, []))[1].append(override)
    spans: list[tuple[int, int]] = []
    for listing, overrides in by_list.values():
        dropped = {n.id for o in overrides for n in o.nodes}
        others = [n for n in listing.named_children if n.id not in dropped and n.type != "type_arguments"]
        if not file.reaches_riverpod(listing):
            return None
        if others:
            spans.extend(_element_span(data, o) for o in overrides)
        else:
            opening = next(c for c in listing.children if c.type == "[")
            spans.append((opening.end_byte, listing.end_byte - 1))
    for start, end in sorted(spans, reverse=True):
        data = data[:start] + data[end:]
    return None if dart_namespace.parse(data).has_error else data


def _alone(override: _Override) -> bool:
    """A whole element of its list, with no comment in it, on the line above
    or on its own line."""
    if any(n.type in _COMMENTS for node in override.nodes for n in xk.walk(node)):
        return False
    before, after = override.nodes[0].prev_sibling, override.nodes[-1].next_sibling
    if before is None or before.type not in ("[", ",") or after is None or after.type not in (",", "]"):
        return False
    beyond = after.next_sibling if after.type == "," else None
    return beyond is None or beyond.type not in _COMMENTS or beyond.start_point[0] > after.end_point[0]


def _element_span(data: bytes, override: _Override) -> tuple[int, int]:
    """The element with its comma: whole lines when it stands on its own."""
    start, comma = override.start, override.nodes[-1].next_sibling
    if comma is None or comma.type != ",":
        before = override.nodes[0].prev_sibling
        return (before.start_byte if before is not None and before.type == "," else start), override.end
    end = comma.end_byte
    line, newline = data.rfind(b"\n", 0, start) + 1, data.find(b"\n", end)
    if not data[line:start].strip() and newline >= 0 and not data[end:newline].strip():
        return line, newline + 1
    while data[end : end + 1] in (b" ", b"\t"):
        end += 1
    return start, end


# -- where the list goes -------------------------------------------------------


@dataclass(frozen=True)
class _Call:
    """``name(...)`` or ``name.member(...)`` and one argument of it."""

    node: Node
    name: str
    member: str | None
    label: str | None
    #: Among the arguments without a label.
    position: int


@dataclass(frozen=True)
class _File:
    """The test file edited, for judging where its override lists go."""

    path: str
    repo_dir: str
    program: Node

    def reaches_riverpod(self, listing: Node) -> bool:
        """The list is, as written, the ``overrides:`` of a scope or container
        of Riverpod's own, or an argument of a function of this file that does
        nothing with the parameter but hand it, or its elements, to one."""
        if self._riverpod_list(listing):
            return True
        call = _argument_of(listing)
        function = self._function(call) if call is not None and call.member is None else None
        name = _parameter(function[0], call) if function is not None and call is not None else None
        return function is not None and name is not None and self._hands_on(function, name)

    def _riverpod_list(self, value: Node) -> bool:
        call = _argument_of(value)
        return (
            call is not None
            and call.label == "overrides"
            and call.member in _SCOPES.get(call.name, ())
            and not self._declared(call.name)
            and cross_file_dart.riverpod_type_imported(self.path, call.name, self.repo_dir)
        )

    def _declared(self, name: str) -> list[Node]:
        return [
            n for n in xk.walk(self.program)
            if n.type == "identifier" and _text(n) == name and dart_entry_accessors._declares(n)
        ]

    def _function(self, call: _Call) -> tuple[Node, Node] | None:
        """``(signature, body)`` of the one thing the file declares by the
        call's name, a function in scope at the call."""
        declared = self._declared(call.name)
        signature = declared[0].parent if len(declared) == 1 else None
        if signature is None or signature.type != "function_signature" or signature.parent is None:
            return None
        body = signature.next_named_sibling
        while body is not None and body.type in _COMMENTS:
            body = body.next_named_sibling
        if body is None or body.type != "function_body":
            return None
        holder = signature.parent
        if holder.type != "program":
            local = holder.parent if holder.type == "lambda_expression" else None
            if local is None or local.type != "local_function_declaration" or local.parent is None:
                return None
            scope = local.parent.id
            if all(a.id != scope for a in dart_entry_accessors._ancestors(call.node)):
                return None
        return signature, body

    def _hands_on(self, function: tuple[Node, Node], name: str) -> bool:
        """Every mention of parameter ``name`` in the function hands it on."""
        word = re.compile(rb"(?<!\w)" + re.escape(name.encode()) + rb"(?!\w)")
        handed = 0
        for part in function:
            for node in xk.walk(part):
                if node.children or not word.search(node.text) or _in_comment(node):
                    continue
                parent = node.parent
                if node.type != "identifier" or parent is None:
                    return False
                if parent.type == "label" and not dart_entry_accessors._declares(node):
                    continue
                if parent.type == "formal_parameter" and part.id == function[0].id:
                    continue
                value = node
                if parent.type == "spread_element":
                    if [c.type for c in parent.children] != ["...", "identifier"] or parent.parent is None:
                        return False
                    value = parent.parent
                if not self._riverpod_list(value):
                    return False
                handed += 1
        return handed > 0


def _argument_of(value: Node) -> _Call | None:
    """The call ``value`` is a whole argument of."""
    holder = value.parent
    if holder is None or holder.type not in ("named_argument", "argument"):
        return None
    given = _named(holder)
    label = None
    if holder.type == "named_argument":
        label, given = _text(given[0]).rstrip(": "), given[1:]
    arguments = holder.parent
    if len(given) != 1 or given[0].id != value.id or arguments is None or arguments.type != "arguments":
        return None
    part = arguments.parent
    selector = part.parent if part is not None and part.type == "argument_part" else None
    if selector is None or _arguments(selector) is None:
        return None
    callee, member = selector.prev_named_sibling, None
    if callee is not None and callee.type == "selector":
        member = _member(callee)
        if member is None:
            return None
        callee = callee.prev_named_sibling
    if callee is None or callee.type != "identifier":
        return None
    positional = [n.id for n in _named(arguments) if n.type == "argument"]
    position = positional.index(holder.id) if holder.type == "argument" else -1
    return _Call(callee, _text(callee), member, label, position)


def _parameter(signature: Node, call: _Call) -> str | None:
    """The name of the parameter the call's argument goes to, when it is
    declared a list of overrides."""
    listed = next((n for n in _named(signature) if n.type == "formal_parameter_list"), None)
    positional: list[Node] = []
    labelled: list[Node] = []
    for node in _named(listed) if listed is not None else []:
        if node.type == "formal_parameter":
            positional.append(node)
        elif node.type == "optional_formal_parameters":
            into = labelled if node.children[0].type == "{" else positional
            into.extend(n for n in _named(node) if n.type == "formal_parameter")
    if call.label is not None:
        chosen = [n for n in labelled if _named(n) and _text(_named(n)[-1]) == call.label]
    else:
        chosen = positional[call.position : call.position + 1]
    if len(chosen) != 1:
        return None
    typed = re.fullmatch(r"(?:required\s+)?(?:final\s+)?(?:List|Iterable)<Override>\s+(\w+)", _text(chosen[0]))
    return typed[1] if typed else None


def _in_comment(node: Node) -> bool:
    return node.type in _COMMENTS or any(a.type in _COMMENTS for a in dart_entry_accessors._ancestors(node))
