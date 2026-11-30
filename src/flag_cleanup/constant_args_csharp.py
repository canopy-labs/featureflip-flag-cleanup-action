"""Remove a C# parameter, or a positional record property, that the fold left
passed the same literal everywhere.

A gate read handed down as an argument folds to a literal at the call::

    new SearchQuery(term, StrictOnly: !_gate.IsEnabled)   // before
    new SearchQuery(term, StrictOnly: false)              // after the fold

When every construction or call in the checkout now passes that literal, the
property or parameter carries no information, and the branch it chooses in
the callee is dead. This pass writes the literal at every read in the callee
(where the engine's cascade folds what it exposes, as a read written inline
would be), deletes the parameter from each declaration and the argument from
every call, and removes the ``<param>`` doc tag that described it.

What qualifies, each checked rather than assumed:

* **The run made it.** Summed over the files this run changed, the output
  passes the literal for that parameter more often than the customer's code
  did. A literal the customer already wrote everywhere is theirs, and stays.
* **The member.** A ``bool`` parameter, with no attribute, modifier, or
  default other than the literal itself, of one of:

  - a positional ``record`` (class) that is not ``partial``, generic or
    ``abstract``, declares no member of the property's name and from which
    nothing derives;
  - a method of a class, not ``virtual``/``abstract``/``override``/``new``/
    ``extern``/``partial``, the only member of its name in a class whose
    bases are interfaces that do not declare it;
  - an interface method, the only member of its name in a non-generic
    interface, together with the one method of that name in every type that
    lists the interface as a base, implicitly or explicitly implemented. No
    type may derive from an implementer, and no interface from the interface.

  The parameter has the same name in every declaration (a named argument
  binds by the declaration the receiver's type names). Nothing that declares
  it is a controller, carries an attribute, or is ``public`` in a project
  that may be packed: model binding, a framework or code outside the
  repository could pass the value.
* **Every spelling is accounted for**, in every C# file of the checkout:

  - the method's name only as the callee of a call whose receiver's static
    type is the interface, an implementer or the class (or a bare call inside
    one of them, or the class's own name for a static method), or as the
    member a Moq ``Setup``/``Verify`` lambda calls on a ``Mock<I>`` (or a
    call on such a mock's ``Object``); a call through a receiver of another
    type is another method; anything else (a method group, ``nameof``,
    ``dynamic``, a conditional access, a receiver of unknown type) refuses;
  - a record (with no members of its own) named only where it is constructed (every construction is
    found as :func:`flag_cleanup.ctor_param_csharp._references` finds a
    constructor's, target-typed ``new(…)`` included, though one in a file
    that never spells the record and hands it to nothing that takes the
    record cannot build it), declared, used as the
    type of a local or of a plain method's parameter, or as the type
    argument of an in-process handler's base type or of Moq's
    ``It.IsAny``/``It.Is``.
    Any other generic argument (a serializer's ``Deserialize<T>``), a
    property or field of the type, ``typeof``, ``nameof``, or a parameter of
    a lambda, a controller or an attributed method refuses: each is a way to
    build the record without the constructors this pass rewrites;
  - every value of the record (a construction, a parameter or local of its
    type, a Moq matcher's parameter) only read through one of its properties
    or passed where a method or constructor of the checkout takes the
    record, or to an in-process mediator's ``ISender``/``IMediator``
    ``Send``/``CreateStream`` (martinothamar Mediator or MediatR) when a
    checkout class implements the record's request handler. A deconstruction,
    a ``with``, a pattern, a comparison, ``ToString`` and the like read every
    property; a logger, a serializer, a response or a bus may write it out;
  - a parameter of the record's type only on a method that is not
    ``virtual``/``override``/``abstract``, of a type whose bases are the
    checkout's own or an in-process handler's (a message handler's base, such
    as ``IHandleMessages<T>``, is fed off the wire);
  - no construction of the record, and no call of the method, inside a
    lambda, an anonymous method or a query other than a Moq ``Setup``,
    ``Verify`` or ``It.Is`` one: a job scheduler, a serializer or a query
    provider may record it rather than run it;
  - the property's name only where a construction names its argument, or
    read as a member of a value whose static type is the record, or inside
    the record. A ``with`` expression or an object initializer setting it,
    and a property pattern reading it, refuse.
* **Nothing else can name it.** No C# string spells the method or the
  property (reflection), no file other than prose spells the property in
  any case (a JSON body, a snapshot, a client in another language), no doc
  ``cref`` gives the method's signature, and no file that does not parse
  whole spells either name.
* **Every argument is decided.** Outside tests, each call passes the kept
  literal, or omits the argument when the default is that literal. In a
  test, a call passing the removed literal deletes the test, as a pinned
  helper's does; a call that would reach the removed value only through a
  default refuses. A Moq setup or verification may also pass
  ``It.IsAny<bool>()``, and must not hand a lambda to ``Returns`` or
  ``Callback`` (its parameters would no longer match). An argument that is a
  ``bool`` parameter of a private helper around the call, read nowhere else
  there, is decided by that helper's own calls, and its parameter goes too.
* **Every read is decided.** In a declaration's body, the parameter is only
  read (never written, passed by reference, declared again or named by
  ``nameof``), and each read becomes the literal. A record's property read
  outside a test becomes the literal when its receiver cannot do work; a
  test that reads it is about that value, and is deleted.

The deletions and the literal are the engine's (``csharp_ctor_param.toml``'s
marked-deletion rules, and a seed rule in the boolean-literal group so the
cascade folds what the literal exposes); the doc tags and the deleted tests
are cut here. A postcondition re-reads every file: a sentinel left, a file
that parses worse, a parameter still declared or a different number of
arguments gone puts every byte back, and the parameter is reported as kept.
"""

from __future__ import annotations

import logging
import os
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path

from tree_sitter import Node

from flag_cleanup import ctor_param_csharp as cpc
from flag_cleanup import git_ops, source_index, syntax
from flag_cleanup.ctor_param_model import CSHARP_FORMS, choose_sentinel, render_rules, tidy, tidy_lines

logger = logging.getLogger(__name__)

#: ``bindings`` row kinds: a parameter or property this pass removed, and one
#: the fold made constant that it kept, with the reason.
REMOVED = "removed constant parameter"
KEPT = "kept constant parameter"

_BOOLEANS = ("true", "false")
_OPAQUE = frozenset({"virtual", "abstract", "override", "new", "extern", "partial", "static"})
_STRINGS = frozenset(
    {"string_literal", "verbatim_string_literal", "raw_string_literal", "interpolated_string_expression"}
)
#: Bases a declaring type may list besides the checkout's own interfaces.
_LIBRARY_BASES = frozenset({"IDisposable", "IAsyncDisposable"})
#: Files whose text is prose: naming the property there names nothing a
#: program reads. A snapshot (``X.verified.txt``) is data, and is not.
_PROSE = (".md", ".mdx", ".rst", ".txt", ".adoc")
_SNAPSHOT = re.compile(r"\.(?:verified|approved|received)\.|\.snap$")
#: Moq calls whose lambda argument is the mocked member's invocation.
_MOQ = frozenset({"Setup", "SetupSequence", "Verify"})
#: Calls that may follow a Moq setup and take a lambda or a method group.
_MOQ_CHAIN = frozenset(
    {"Returns", "ReturnsAsync", "Callback", "Throws", "ThrowsAsync", "CallBase", "Raises", "Verifiable"}
)
_CONTROLLER_BASES = frozenset({"Controller", "ControllerBase", "ApiController"})
_MAX_DEPTH = 3


def _walk(node: Node) -> Iterator[Node]:
    stack = [node]
    while stack:
        current = stack.pop()
        yield current
        stack.extend(reversed(current.children))


def _text(node: Node) -> str:
    return node.text.decode("utf-8", "replace")


def _name(node: Node | None) -> str | None:
    found = node.child_by_field_name("name") if node is not None else None
    return _text(found) if found is not None else None


class Refused(Exception):
    """Why a candidate is kept; ``label`` names the member once it is known."""

    def __init__(self, reason: str, label: str | None = None):
        super().__init__(reason)
        self.label = label


# --- what the run made constant ---------------------------------------------


@dataclass(frozen=True)
class Candidate:
    """A call or construction passing a literal the run wrote: the callee's
    simple name, the argument's slot (``#3`` or a parameter name) and the
    literal, with one place it is passed."""

    callee: str
    slot: str
    literal: str
    path: str
    start: int


def _callee(call: Node) -> str | None:
    """The simple name a call or construction names."""
    if call.type == "object_creation_expression":
        node = call.child_by_field_name("type")
        while node is not None and node.type == "qualified_name":
            node = node.child_by_field_name("name")
        return _text(node) if node is not None and node.type == "identifier" else None
    function = call.child_by_field_name("function")
    if function is not None and function.type == "member_access_expression":
        function = function.child_by_field_name("name")
    return _text(function) if function is not None and function.type == "identifier" else None


def _literal_arguments(text: str) -> list[tuple[str, str, str, int]]:
    """``(callee, slot, literal, start)`` for each ``true``/``false``
    argument of a call or construction in ``text``."""
    root = syntax._parse(text, "csharp")
    found: list[tuple[str, str, str, int]] = []
    for node in _walk(root):
        if node.type not in ("invocation_expression", "object_creation_expression"):
            continue
        arguments = node.child_by_field_name("arguments")
        callee = _callee(node)
        if arguments is None or callee is None:
            continue
        for position, item in enumerate(cpc._items(arguments)):
            value = cpc._expression(item)
            if value is None or value.type != "boolean_literal":
                continue
            label = item.child_by_field_name("name")
            slot = _text(label).removeprefix("@") if label is not None else f"#{position}"
            found.append((callee, slot, _text(value), value.start_byte))
    return found


def candidates(summaries) -> list[Candidate]:
    """Each literal argument the run wrote more often than the customer did."""
    counts: dict[tuple[str, str, str], int] = {}
    first: dict[tuple[str, str, str], tuple[str, int]] = {}
    for summary in summaries:
        if summary.original_content == summary.content or not str(summary.path).endswith(".cs"):
            continue
        content = summary.content.removeprefix("\ufeff")
        for callee, slot, literal, start in _literal_arguments(content):
            key = (callee, slot, literal)
            counts[key] = counts.get(key, 0) + 1
            first.setdefault(key, (summary.path, start))
        for callee, slot, literal, _ in _literal_arguments(summary.original_content.removeprefix("\ufeff")):
            key = (callee, slot, literal)
            counts[key] = counts.get(key, 0) - 1
    return [
        Candidate(callee, slot, literal, *first[(callee, slot, literal)])
        for (callee, slot, literal), count in sorted(counts.items())
        if count > 0
    ]


# --- the plan ------------------------------------------------------------------


@dataclass
class Plan:
    """What removing one member does, by absolute path: byte spans to mark
    (argument, parameter), reads to replace with the literal, and byte
    spans to cut outright (doc tags, deleted tests)."""

    label: str
    kept: str
    marks: dict[str, list[tuple[int, int, str]]] = field(default_factory=dict)
    reads: dict[str, list[tuple[int, int]]] = field(default_factory=dict)
    cuts: dict[str, list[tuple[int, int]]] = field(default_factory=dict)
    #: path -> names of the tests deleted.
    tests: dict[str, list[str]] = field(default_factory=dict)
    #: (path, owner, member, parameter name) of each declaration that loses
    #: it; a record's member is the record.
    declarations: list[tuple[str, str, str, str]] = field(default_factory=list)
    arguments: int = 0

    def merge(self, other: Plan) -> None:
        for mine, theirs in ((self.marks, other.marks), (self.reads, other.reads), (self.cuts, other.cuts)):
            for path, spans in theirs.items():
                mine.setdefault(path, []).extend(spans)
        for path, names in other.tests.items():
            self.tests.setdefault(path, []).extend(names)
        self.declarations += other.declarations
        self.arguments += other.arguments

    def paths(self) -> set[str]:
        return set(self.marks) | set(self.reads) | set(self.cuts)

    def spans(self, path: str) -> list[tuple[int, int]]:
        return (
            [(s, e) for s, e, _ in self.marks.get(path, ())]
            + list(self.reads.get(path, ()))
            + list(self.cuts.get(path, ()))
        )


@dataclass
class _File:
    path: str
    root: Node
    data: bytes


class _Checkout:
    """Parsed C# files and type lookups for one plan."""

    def __init__(self, repo_dir: str):
        from flag_cleanup import wrapper_csharp as wc

        self.repo_dir = repo_dir
        self.readers = wc._Readers(repo_dir)
        self._files: dict[str, _File | None] = {}
        self._listing: list | None = None
        #: :func:`_behaviors_reason`'s answer, once asked ("" for none).
        self._behaviors: str | None = None

    def file(self, path: str) -> _File:
        resolved = str(Path(path).resolve())
        if resolved not in self._files:
            reader = self.readers.get(resolved)
            if reader is None:
                self._files[resolved] = None
            else:
                try:
                    data = Path(resolved).read_bytes()
                except OSError:
                    data = b""
                # The reader keeps every line ending, and counts a byte-order
                # mark in its offsets, so they are the file's own.
                from flag_cleanup.forwarder_csharp import _aligned

                exact = _aligned(data, reader.root)
                self._files[resolved] = _File(resolved, reader.root, data) if exact else None
        found = self._files[resolved]
        if found is None:
            raise Refused(f"{self.rel(resolved)} cannot be read exactly")
        if found.root.has_error:
            raise Refused(f"{self.rel(resolved)} does not parse")
        return found

    def rel(self, path: str) -> str:
        return os.path.relpath(path, self.repo_dir)

    def listing(self):
        if self._listing is None:
            self._listing = list(source_index.files(self.repo_dir, with_ignored=True))
        return self._listing

    def spelling(self, word: str) -> Iterator[tuple[str, Node]]:
        """``(path, identifier)`` for every C# identifier spelling ``word``;
        refuses at a .NET guest file, an ignored file or a file that does
        not parse whole spelling it."""
        from flag_cleanup.cross_file_dotnet_guest import DOTNET_GUEST_EXTENSIONS

        needle = re.compile(rf"(?<![\w@]){re.escape(word)}(?!\w)".encode())
        guests = DOTNET_GUEST_EXTENSIONS["dotnet_guest"]
        for entry in self.listing():
            name = str(entry.path)
            is_cs = name.endswith(".cs")
            if not is_cs and not name.endswith(guests):
                continue
            try:
                data = entry.path.read_bytes()
            except OSError as exc:
                raise Refused(f"{self.rel(entry.resolved)} cannot be read") from exc
            if not needle.search(data):
                continue
            if not is_cs:
                raise Refused(f"{self.rel(entry.resolved)} mentions {word} (razor or another .NET guest file)")
            if entry.ignored:
                raise Refused(f"{self.rel(entry.resolved)} mentions {word} and is ignored")
            parsed = self.file(entry.resolved)
            for node in _walk(parsed.root):
                if node.type == "identifier" and _text(node).removeprefix("@") == word:
                    yield parsed.path, node


def _escaped(repo_dir: str, checkout: _Checkout) -> bool:
    """Whether some C# file spells an identifier with a Unicode escape."""
    for entry in checkout.listing():
        if str(entry.path).endswith(".cs"):
            try:
                data = entry.path.read_bytes()
            except OSError:
                return True
            if re.search(rb"\\[uU][0-9A-Fa-f]{4}", data):
                root = syntax._parse(data.decode("utf-8", "replace"), "csharp")
                if any(n.type == "identifier" and b"\\" in n.text for n in _walk(root)):
                    return True
    return False


# --- small syntax helpers ----------------------------------------------------------


def _modifiers(node: Node) -> set[str]:
    return {_text(c) for c in node.children if c.type == "modifier"}


def _attributed(node: Node) -> bool:
    return any(c.type == "attribute_list" for c in node.children)


def _enclosing(node: Node, types: frozenset[str] | tuple[str, ...]) -> Node | None:
    current = node.parent
    while current is not None and current.type not in types:
        current = current.parent
    return current


_TYPE_DECLS = ("class_declaration", "struct_declaration", "record_declaration", "interface_declaration")
_FUNCTIONS = (
    "method_declaration", "constructor_declaration", "local_function_statement", "lambda_expression",
    "anonymous_method_expression", "accessor_declaration", "operator_declaration",
    "conversion_operator_declaration", "property_declaration", "indexer_declaration",
)


def _members_named(declaration: Node, name: str) -> list[Node]:
    body = declaration.child_by_field_name("body")
    found = []
    for member in body.named_children if body is not None else ():
        if member.type == "field_declaration" or member.type == "event_field_declaration":
            names = [
                _name(d) for v in member.named_children if v.type == "variable_declaration"
                for d in v.named_children if d.type == "variable_declarator"
            ]
            if name in names:
                found.append(member)
        elif _name(member) == name:
            found.append(member)
    return found


def _parameter_nodes(declaration: Node) -> list[Node]:
    listed = declaration.child_by_field_name("parameters")
    if listed is None:
        listed = next((c for c in declaration.children if c.type == "parameter_list"), None)
    if listed is None:
        return []
    return [c for c in listed.named_children if c.type != "comment"]


def _bool_parameter(parameter: Node, kept: str) -> str | None:
    """Why ``parameter`` cannot go, or ``None``."""
    if parameter.type != "parameter":
        return "a params array"
    if _attributed(parameter) or any(c.type == "modifier" for c in parameter.children):
        return "the parameter has an attribute or a modifier"
    type_node = parameter.child_by_field_name("type")
    if type_node is None or _text(type_node) != "bool":
        return "the parameter is not a plain bool"
    fixed = {type_node, parameter.child_by_field_name("name")}
    extra = [c for c in parameter.named_children if c not in fixed]
    if extra and not (len(extra) == 1 and _text(extra[0]) == kept):
        return "the parameter's default is not the literal every call passes"
    return None


def _default(parameter: Node) -> str | None:
    fixed = {parameter.child_by_field_name("type"), parameter.child_by_field_name("name")}
    extra = [c for c in parameter.named_children if c not in fixed]
    return _text(extra[0]) if extra else None


def _top_level(declaration: Node) -> bool:
    parent = declaration.parent
    while parent is not None and parent.type == "declaration_list":
        parent = parent.parent
    return parent is not None and parent.type in (
        "compilation_unit", "namespace_declaration", "file_scoped_namespace_declaration"
    )


def _controller(declaration: Node) -> bool:
    """Whether a type may be an ASP.NET controller, whose action parameters
    are bound from the request."""
    from flag_cleanup import wrapper_csharp as wc

    name = _name(declaration) or ""
    if name.endswith("Controller") or _attributed(declaration):
        return True
    return any(_text(b).split("<")[0].split(".")[-1] in _CONTROLLER_BASES for b in wc._base_nodes(declaration))


def _published(path: str, declaration: Node, repo_dir: str) -> bool:
    from flag_cleanup import wrapper_csharp as wc

    return "public" in _modifiers(declaration) and wc.published(path, repo_dir)


def _test_method(node: Node, data: bytes) -> Node | None:
    """The test method around ``node``, if it is in one."""
    from flag_cleanup import mock_stubs

    method = _enclosing(node, ("method_declaration",))
    while method is not None:
        if mock_stubs._csharp_any_test(method, data):
            return method
        method = _enclosing(method, ("method_declaration",))
    return None


def _test_span(test: Node, data: bytes) -> tuple[int, int]:
    """The whole lines of ``test`` and the comments touching it, plus the
    blank line above it when it is its type's last member."""
    from flag_cleanup import mock_stubs, unused

    start, end = unused._expand_to_whole_lines(data, mock_stubs._with_leading_comments(test, data), test.end_byte)
    blank_above = data[:start].endswith((b"\n\n", b"\n\r\n"))
    newline = b"\r\n" if data[:start].endswith(b"\r\n") else b"\n"
    if blank_above and data[end:].lstrip(b" \t").startswith(b"}"):
        # The type's last member: the blank line above it goes too.
        start -= len(newline)
    elif blank_above and data[end:].startswith(newline):
        # Between two members: one of the blank lines around it goes.
        end += len(newline)
    elif data[:start].rstrip(b" \t\r\n").endswith(b"{") and data[end:].startswith(newline):
        # The type's first member: the blank line below it goes too.
        end += len(newline)
    return start, end


def _doc_lines(declaration: Node, data: bytes) -> list[Node]:
    """The ``///`` comments directly above ``declaration``."""
    lines: list[Node] = []
    previous = declaration.prev_sibling
    start = declaration.start_byte
    while previous is not None and previous.type == "comment" and _text(previous).startswith("///"):
        if data[previous.end_byte : start].strip() or data[previous.end_byte : start].count(b"\n") > 1:
            break
        lines.append(previous)
        start = previous.start_byte
        previous = previous.prev_sibling
    return list(reversed(lines))


def _param_tag(declaration: Node, data: bytes, name: str) -> list[tuple[int, int]]:
    """The whole lines of the ``<param name="name">`` element above
    ``declaration``, or nothing; refuses a ``paramref`` to it, or a tag that
    shares a line with other text."""
    lines = _doc_lines(declaration, data)
    wanted = re.compile(rf"""<param\s+name\s*=\s*["']{re.escape(name)}["']\s*>""")
    reference = re.compile(rf"""<(?:paramref|typeparamref)\s+name\s*=\s*["']{re.escape(name)}["']""")
    if any(reference.search(_text(c)) for c in lines):
        raise Refused(f"a doc comment refers to {name} (CS1734 once it goes)")
    for index, comment in enumerate(lines):
        if not wanted.search(_text(comment)):
            continue
        body = _text(comment).removeprefix("///").strip()
        if not body.startswith("<param"):
            raise Refused(f"the <param> tag for {name} shares its line")
        last = index
        while "</param>" not in _text(lines[last]):
            last += 1
            if last == len(lines):
                raise Refused(f"the <param> tag for {name} is not closed")
        if not _text(lines[last]).rstrip().endswith("</param>"):
            raise Refused(f"the <param> tag for {name} shares its line")
        start = data.rfind(b"\n", 0, comment.start_byte) + 1
        end = data.find(b"\n", lines[last].end_byte)
        end = len(data) if end < 0 else end + 1
        return [(start, end)]
    return []


def _shadowed(scope: Node, name: str, keep: Node) -> bool:
    """Whether anything in ``scope`` declares ``name`` again."""
    for node in _walk(scope):
        if node.id == keep.id or node.type != "identifier" or _text(node) != name:
            continue
        parent = node.parent
        if parent is None:
            continue
        if parent.type in ("variable_declarator", "parameter", "catch_declaration", "foreach_statement",
                           "local_function_statement", "declaration_expression", "single_variable_designation",
                           "implicit_parameter", "query_expression", "from_clause", "let_clause", "join_clause"):
            if parent.type == "foreach_statement" and parent.child_by_field_name("left") != node:
                continue
            if parent.type in ("from_clause", "let_clause", "join_clause") and parent.child_by_field_name("name") not in (node, None):
                continue
            return True
        if parent.type == "lambda_expression" and parent.child_by_field_name("parameters") == node:
            return True
    return False


#: Parents in which a bare name is written, or handed out to be written.
def _written(node: Node) -> bool:
    parent = node.parent
    if parent is None:
        return True
    if parent.type == "assignment_expression" and parent.child_by_field_name("left") == node:
        return True
    if parent.type in ("prefix_unary_expression", "postfix_unary_expression") and any(
        c.type in ("++", "--") for c in parent.children
    ):
        return True
    if parent.type == "argument" and any(c.type in ("ref", "out", "in") for c in parent.children):
        return True
    if parent.type == "argument":
        call = parent.parent.parent if parent.parent is not None else None
        function = call.child_by_field_name("function") if call is not None and call.type == "invocation_expression" else None
        if function is not None and _text(function) == "nameof":
            return True
    return False


# --- resolving a candidate to its declaration ----------------------------------------


@dataclass
class _Member:
    kind: str  # "record" or "method"
    #: (path, declaring type, member node) of each declaration; for a record,
    #: the member is the record itself.
    declarations: list[tuple[str, Node, Node]]
    index: int
    name: str  # the parameter's name
    callee: str  # the method's or record's name
    owners: frozenset[str]  # simple names of the declaring types

    @property
    def label(self) -> str:
        path, owner, member = self.declarations[0]
        return f"{_name(owner)}.{self.callee}(bool {self.name})" if self.kind == "method" else f"{self.callee}(bool {self.name})"


def _typed_declaration(checkout: _Checkout, expr: Node, path: str) -> tuple[str, Node] | None:
    """The checkout type declaration ``expr``'s static type names, and its
    file; ``None`` when it cannot be told. ``("", None)``-like misses are
    ``None`` too."""
    from flag_cleanup import wrapper_csharp as wc

    typed = wc._static_type(expr, checkout.readers, path)
    if typed is None and expr.type == "member_access_expression" and _name(expr) == "Object":
        # A Moq mock's `Object` is the mocked type.
        mock = wc._static_type(expr.child_by_field_name("expression"), checkout.readers, path)
        mocked = wc._moq_argument(mock.node, expr, mock.reader) if mock is not None and not mock.task else None
        typed = wc._Typed(mocked, mock.reader) if mocked is not None else None
    if typed is None and expr.type == "identifier":
        # `Owner.M(…)`: a type's name, when nothing in scope binds it as a value.
        reader = checkout.readers.get(path)
        bound = wc._binding(expr, _text(expr), checkout.readers, path) if reader is not None else "?"
        if bound is None or (bound == wc._STOP and _inherited_name_is_the_type(expr, reader)):
            typed = wc._Typed(expr, reader)
    if typed is None or typed.task:
        return None
    found = wc._checkout_type(typed, checkout.readers)
    if found is None:
        return None
    declaration, declaring = found
    return str(Path(declaring).resolve()), declaration


def _inherited_name_is_the_type(expr: Node, reader) -> bool:
    """Whether a simple name that a base of an enclosing type may declare
    still names the checkout type it spells. Assumed, as
    ``wrapper_csharp._library_base_assumed`` assumes it of a private helper:
    a library base declares no member named like a type of the checkout. A
    checkout base, or another part, is read: one declaring the name wins."""
    name = _text(expr)
    scope = expr.parent
    while scope is not None:
        if scope.type in _TYPE_DECLS:
            if "partial" in _modifiers(scope):
                return False
            from flag_cleanup import cross_file_csharp as xcs

            if name in reader.index.inherited_members(xcs._supertypes(scope)):
                return False
        scope = scope.parent
    return True


def _library_typed(checkout: _Checkout, expr: Node, path: str) -> bool:
    """Whether ``expr``'s static type is certainly not a checkout type."""
    from flag_cleanup import wrapper_csharp as wc

    typed = wc._static_type(expr, checkout.readers, path)
    if typed is None or typed.task:
        return False
    node = typed.node
    while node.type in ("nullable_type", "qualified_name") and node.named_children:
        node = node.child_by_field_name("name") if node.type == "qualified_name" else node.named_children[0]
    if _text(node) == "dynamic":
        return False  # bound at run time, to whatever the value holds
    if node.type == "predefined_type":
        return True
    if node.type == "generic_name" and node.named_children:
        node = node.named_children[0]
    if node.type != "identifier":
        return False
    return not typed.reader.index.may_declare_type(_text(node).removeprefix("@"))


def _find_declaration(checkout: _Checkout, path: str, name: str) -> Node:
    root = checkout.file(path).root
    found = [n for n in _walk(root) if n.type in _TYPE_DECLS and _name(n) == name]
    if len(found) != 1:
        raise Refused(f"{len(found)} types named {name} in {checkout.rel(path)}")
    return found[0]


def _resolve(checkout: _Checkout, candidate: Candidate) -> tuple[_Member, Node]:
    """The member ``candidate`` passes its literal to, and the argument
    node, or :class:`Refused`."""
    parsed = checkout.file(candidate.path)
    offset = 3 if parsed.data.startswith(b"\xef\xbb\xbf") else 0
    value = parsed.root.descendant_for_byte_range(candidate.start + offset, candidate.start + offset + 1)
    while value is not None and value.type != "boolean_literal":
        value = value.parent
    argument = value.parent if value is not None else None
    call = argument.parent.parent if argument is not None and argument.parent is not None else None
    if argument is None or argument.type != "argument" or call is None:
        raise Refused("the literal argument could not be found again")
    index_in_call = cpc._items(argument.parent).index(argument)
    if call.type == "object_creation_expression":
        type_node = call.child_by_field_name("type")
        from flag_cleanup import wrapper_csharp as wc

        reader = checkout.readers.get(parsed.path)
        found = wc._checkout_type(wc._Typed(type_node, reader), checkout.readers) if reader is not None else None
        if found is None:
            raise Refused(f"{candidate.callee} is not one type of the checkout")
        declaration, declaring = found
        if declaration.type != "record_declaration":
            raise Refused(f"{candidate.callee} is not a positional record")
        return _record_member(checkout, str(Path(declaring).resolve()), declaration, argument, index_in_call), argument
    function = call.child_by_field_name("function")
    if function is not None and function.type == "member_access_expression":
        receiver = function.child_by_field_name("expression")
        if receiver is None or receiver.type in ("this_expression", "base_expression") or _text(receiver) in ("this", "base"):
            declaration = _enclosing(call, _TYPE_DECLS)
            declaring = parsed.path
        else:
            typed = _typed_declaration(checkout, receiver, parsed.path)
            if typed is None:
                raise Refused(f"the type of the receiver of {candidate.callee} cannot be told")
            declaring, declaration = typed
    elif function is not None and function.type == "identifier":
        declaration = _enclosing(call, _TYPE_DECLS)
        declaring = parsed.path
    else:
        raise Refused(f"{candidate.callee} is not called by its simple name")
    if declaration is None:
        raise Refused(f"{candidate.callee} is not declared in a type")
    return _method_member(checkout, declaring, declaration, candidate.callee, argument), argument


def _slot(member: Node, argument: Node, names: tuple[str, ...]) -> int:
    items = cpc._items(argument.parent)
    label = argument.child_by_field_name("name")
    if label is not None:
        spelled = _text(label).removeprefix("@")
        if spelled not in names:
            raise Refused(f"a named argument for no parameter ({spelled})")
        return names.index(spelled)
    position = items.index(argument)
    for earlier in items[:position]:
        named = earlier.child_by_field_name("name")
        if named is not None and names.index(_text(named).removeprefix("@")) != items.index(earlier):
            raise Refused("a positional argument after an out-of-position named argument")
    return position


def _names_of(parameters: list[Node]) -> tuple[str, ...]:
    return tuple((_name(p) or "").removeprefix("@") for p in parameters)


def _record_member(checkout: _Checkout, path: str, declaration: Node, argument: Node, _position: int) -> _Member:
    name = _name(declaration) or ""
    parameters = _parameter_nodes(declaration)
    names = _names_of(parameters)
    index = _slot(declaration, argument, names)
    property_name = names[index]
    label = f"{name}(bool {property_name})"
    modifiers = _modifiers(declaration)
    if any(c.type == "type_parameter_list" for c in declaration.children) or modifiers & {"partial", "abstract"}:
        raise Refused(f"{name} is partial, generic or abstract", label)
    if any(c.type == "struct" or _text(c) == "struct" for c in declaration.children):
        raise Refused(f"{name} is a record struct", label)
    if _attributed(declaration):
        raise Refused(f"{name} carries an attribute", label)
    if not _top_level(declaration):
        raise Refused(f"{name} is a nested type", label)
    body = declaration.child_by_field_name("body")
    if body is not None and any(c.type != "comment" for c in body.named_children):
        # A member of its own may hand `this` anywhere.
        raise Refused(f"{name} declares members of its own", label)
    if _default(parameters[index]) is not None:
        # A construction leaving it out names no argument this can find.
        raise Refused(f"{name}'s {property_name} has a default value", label)
    return _Member("record", [(path, declaration, declaration)], index, property_name, name, frozenset({name}))


def _method_member(checkout: _Checkout, path: str, declaration: Node, method: str, argument: Node) -> _Member:
    """The method ``method`` of ``declaration`` and, for an interface's, of
    every implementer."""
    from flag_cleanup import wrapper_csharp as wc

    owner = _name(declaration) or ""
    named = _members_named(declaration, method)
    if len(named) != 1 or named[0].type != "method_declaration":
        raise Refused(f"{owner}.{method} is not the only member of its name")
    names = _names_of(_parameter_nodes(named[0]))
    index = _slot(named[0], argument, names)
    try:
        return _method_member_at(checkout, path, declaration, method, argument, named[0], names, index)
    except Refused as refusal:
        refusal.label = refusal.label or f"{owner}.{method}(bool {names[index]})"
        raise


def _method_member_at(
    checkout: _Checkout, path: str, declaration: Node, method: str, argument: Node, declared: Node,
    names: tuple[str, ...], index: int,
) -> _Member:
    from flag_cleanup import wrapper_csharp as wc

    owner = _name(declaration) or ""
    named = [declared]
    reader = checkout.readers.get(path)
    if reader is None:
        raise Refused(f"{checkout.rel(path)} cannot be read")
    if declaration.type != "interface_declaration":
        # A class's method that implements one of its interfaces is that
        # interface's member.
        for base in wc._base_nodes(declaration):
            found = wc._checkout_type(wc._Typed(base, reader), checkout.readers)
            if found is not None and found[0].type == "interface_declaration" and _members_named(found[0], method):
                return _method_member(checkout, str(Path(found[1]).resolve()), found[0], method, argument)
        _check_bases(checkout, path, declaration, method)
        if "partial" in _modifiers(declaration) or any(c.type == "type_parameter_list" for c in declaration.children):
            raise Refused(f"{owner} is generic or partial")
        if len(reader.index.by_last.get(owner, ())) != 1:
            raise Refused(f"more than one type is named {owner}")
        derived = [i for infos in reader.index.by_last.values() for i in infos if owner in i.supertypes]
        if derived:
            # A call through a derived type's receiver binds here too.
            raise Refused(f"{derived[0].chain} may derive from {owner}")
        if reader.index.spelled_where_unparsed(owner):
            raise Refused(f"a file this cannot parse whole may spell {owner} (and derive from it)")
        return _Member("method", [(path, declaration, named[0])], index, names[index], method, frozenset({owner}))
    if any(c.type == "type_parameter_list" for c in declaration.children) or "partial" in _modifiers(declaration):
        raise Refused(f"{owner} is generic or partial")
    _check_bases(checkout, path, declaration, method)
    index_info = reader.index
    if len(index_info.by_last.get(owner, ())) != 1:
        raise Refused(f"more than one type is named {owner}")
    declarations = [(path, declaration, named[0])]
    owners = {owner}
    implementers = [i for infos in index_info.by_last.values() for i in infos if owner in i.supertypes]
    for info in implementers:
        if info.partial or info.generic:
            raise Refused(f"{info.chain} implements {owner} and is partial or generic")
        implementer = _find_declaration(checkout, info.path, info.chain.split(".")[-1])
        if implementer.type == "interface_declaration":
            raise Refused(f"the interface {info.chain} extends {owner}")
        members = _members_named(implementer, method)
        if len(members) != 1 or members[0].type != "method_declaration":
            raise Refused(f"{info.chain} does not declare one {method}")
        _check_bases(checkout, str(Path(info.path).resolve()), implementer, method, owner)
        declarations.append((str(Path(info.path).resolve()), implementer, members[0]))
        owners.add(_name(implementer) or "")
    for _, _, member in declarations:
        if _names_of(_parameter_nodes(member)) != names:
            raise Refused(f"an implementation of {owner}.{method} names its parameters differently")
    derived = [i for infos in index_info.by_last.values() for i in infos if set(i.supertypes) & (owners - {owner})]
    if derived:
        raise Refused(f"{derived[0].chain} derives from an implementation of {owner}.{method}")
    return _Member("method", declarations, index, names[index], method, frozenset(owners))


def _check_bases(checkout: _Checkout, path: str, declaration: Node, method: str, implemented: str | None = None) -> None:
    """Refuses a base another overload of ``method`` could come from."""
    from flag_cleanup import wrapper_csharp as wc

    reader = checkout.readers.get(path)
    for base in wc._base_nodes(declaration):
        simple = _text(base).split("<")[0].split(".")[-1]
        if simple == implemented or simple in _LIBRARY_BASES:
            continue
        found = wc._checkout_type(wc._Typed(base, reader), checkout.readers) if reader is not None else None
        if found is None or found[0].type != "interface_declaration" or _members_named(found[0], method):
            raise Refused(f"{_name(declaration)} has a base ({_text(base)}) that may declare {method}")


# --- proving every spelling ----------------------------------------------------------


def _in_moq(node: Node, checkout: _Checkout, path: str, interface: Node | None) -> Node | None:
    """For the callee name of ``g.M(…)`` inside ``mock.Setup(g => …)`` (or
    ``Verify``) on a ``Mock<I>`` of the interface ``interface``: the Moq
    call. ``None`` otherwise."""
    from flag_cleanup import wrapper_csharp as wc

    if interface is None:
        return None
    access = node.parent
    receiver = access.child_by_field_name("expression") if access is not None else None
    if receiver is None or receiver.type != "identifier":
        return None
    found = wc._moq_mock(access, _text(receiver), checkout.readers, path)
    if found is None:
        return None
    reader = checkout.readers.get(path)
    mocked = wc._checkout_type(wc._Typed(found[1], reader), checkout.readers) if reader is not None else None
    if mocked is None or mocked[0].id != interface.id:
        return None
    lam = _enclosing(access, ("lambda_expression",))
    call = lam.parent.parent.parent if lam is not None and lam.parent is not None and lam.parent.parent is not None else None
    if call is None or call.type != "invocation_expression":
        return None
    function = call.child_by_field_name("function")
    method = function.child_by_field_name("name") if function is not None else None
    if method is None or _text(method) not in _MOQ:
        return None
    # The lambda's body must be the call itself: `g => g.M(…)`.
    body = lam.child_by_field_name("body")
    if body is None or body.type != "invocation_expression" or body.child_by_field_name("function") != access:
        return None
    return call


def _moq_chain_ok(setup: Node, checkout: _Checkout, path: str) -> bool:
    """Whether nothing chained on a Moq setup hands it a lambda or a method
    group, whose parameters would have to match the method's."""
    current = setup
    while current.parent is not None and current.parent.type == "member_access_expression":
        call = current.parent.parent
        if call is None or call.type != "invocation_expression":
            return False
        name = current.parent.child_by_field_name("name")
        if name is None or _text(name).split("<")[0] not in _MOQ_CHAIN:
            return False
        arguments = call.child_by_field_name("arguments")
        for item in cpc._items(arguments) if arguments is not None else ():
            value = cpc._expression(item)
            if value is None or value.type in ("lambda_expression", "anonymous_method_expression"):
                return False
            if value.type == "identifier":
                from flag_cleanup import wrapper_csharp as wc

                # A local, parameter or field is a value; anything else may
                # be a method group.
                name = _text(value)
                bound = wc._binding(value, name, checkout.readers, path)
                root = value
                while root.parent is not None:
                    root = root.parent
                if bound is None or bound == wc._STOP or any(
                    n.type in ("method_declaration", "local_function_statement") and _name(n) == name
                    for n in _walk(root)
                ):
                    return False
        current = call
    return True


@dataclass
class _Call:
    path: str
    call: Node
    argument_list: Node | None
    mock: bool = False


def _method_calls(checkout: _Checkout, member: _Member) -> list[_Call]:
    """Every call of the member, or :class:`Refused`."""
    declared = {m.id for _, _, m in member.declarations}
    owner_ids = {o.id for _, o, _ in member.declarations}
    interface = next((o for _, o, _ in member.declarations if o.type == "interface_declaration"), None)
    calls: list[_Call] = []
    for path, node in checkout.spelling(member.callee):
        parent = node.parent
        where = f"{checkout.rel(path)}:{node.start_point[0] + 1}"
        if parent is not None and parent.type == "method_declaration" and parent.child_by_field_name("name") == node:
            if parent.id in declared:
                continue
            owner = _enclosing(parent, _TYPE_DECLS)
            if owner is not None and owner.id in owner_ids:
                raise Refused(f"{where}: another {member.callee} in a declaring type")
            continue  # another type's method of the name
        if parent is not None and parent.type == "member_access_expression" and parent.child_by_field_name("name") == node:
            call = parent.parent
            if call is None or call.type != "invocation_expression" or call.child_by_field_name("function") != parent:
                raise Refused(f"{where}: {member.callee} is not called (a method group)")
            setup = _in_moq(node, checkout, path, interface)
            if setup is not None:
                if not _moq_chain_ok(setup, checkout, path):
                    raise Refused(f"{where}: a Moq setup of {member.callee} hands on a lambda or a method group")
                calls.append(_Call(path, call, call.child_by_field_name("arguments"), mock=True))
                continue
            if _lambda_outside_moq(call, checkout.readers, path):
                raise Refused(f"{where}: a call of {member.callee} inside a lambda (a scheduler or provider may record it)")
            receiver = parent.child_by_field_name("expression")
            if receiver is not None and (receiver.type in ("this_expression", "base_expression") or _text(receiver) in ("this", "base")):
                owner = _enclosing(call, _TYPE_DECLS)
                if owner is None or owner.id not in owner_ids:
                    raise Refused(f"{where}: a call of {member.callee} on this in another type")
                calls.append(_Call(path, call, call.child_by_field_name("arguments")))
                continue
            typed = _typed_declaration(checkout, receiver, path) if receiver is not None else None
            if typed is not None:
                if typed[1].id in owner_ids:
                    calls.append(_Call(path, call, call.child_by_field_name("arguments")))
                    continue
                if (_name(typed[1]) or "") in member.owners:
                    raise Refused(f"{where}: a type of the same name as a declaring one")
                continue  # another checkout type's method of the name
            if receiver is not None and _library_typed(checkout, receiver, path):
                continue
            raise Refused(f"{where}: the receiver of a call of {member.callee} has a type this cannot tell")
        if parent is not None and parent.type == "invocation_expression" and parent.child_by_field_name("function") == node:
            owner = _enclosing(parent, _TYPE_DECLS)
            if owner is None or owner.id not in owner_ids or owner.type == "interface_declaration":
                raise Refused(f"{where}: a bare call of {member.callee} outside its type")
            if _lambda_outside_moq(parent, checkout.readers, path):
                raise Refused(f"{where}: a call of {member.callee} inside a lambda (a scheduler or provider may record it)")
            local = any(
                n.type == "local_function_statement" and _name(n) == member.callee for n in _walk(owner)
            )
            if local:
                raise Refused(f"{where}: a local function of the same name")
            calls.append(_Call(path, parent, parent.child_by_field_name("arguments")))
            continue
        if parent is not None and parent.type not in ("nameof", "argument") and node.type == "identifier":
            raise Refused(f"{where}: {member.callee} is not called (a method group, or another name)")
        raise Refused(f"{where}: {member.callee} is used as {parent.type if parent is not None else 'nothing'}")
    return calls


_ESCAPES = " (a deconstruction, pattern, with or comparison may need the property)"
#: Bases of an in-process request handler (martinothamar Mediator, MediatR):
#: its ``Handle`` receives what a checkout ``Send`` constructed.
_HANDLER_BASES = frozenset(
    {
        "IRequestHandler", "IQueryHandler", "ICommandHandler", "IStreamRequestHandler", "IStreamQueryHandler",
        "IStreamCommandHandler",
    }
)
_MEDIATOR_NAMESPACES = ("Mediator", "MediatR")
#: In-process dispatch of a request to its handler.
_DISPATCHERS = frozenset({"ISender", "IMediator"})
_DISPATCHES = frozenset({"Send", "CreateStream"})


def _lambda_outside_moq(node: Node, readers, path: str) -> bool:
    """Whether ``node`` sits in a lambda, anonymous method or query that is
    not Moq's: the lambda of a ``Setup``/``Verify`` (or ``SetupGet``,
    ``VerifyGet``, ``SetupSequence``) on a value typed ``Mock<T>``, or of the
    static ``It.Is``. A job scheduler, a serializer or a query provider may
    record anything else rather than run it
    (``BackgroundJob.Enqueue(() => m.Send(x, false))``)."""
    current = node.parent
    while current is not None and current.type not in _TYPE_DECLS:
        if current.type == "query_expression":
            return True
        if current.type in ("lambda_expression", "anonymous_method_expression") and not _moq_lambda(current, readers, path):
            return True
        current = current.parent
    return False


def _moq_lambda(lam: Node, readers, path: str) -> bool:
    from flag_cleanup import wrapper_csharp as wc

    argument = lam.parent
    call = argument.parent.parent if argument is not None and argument.type == "argument" and argument.parent is not None else None
    function = call.child_by_field_name("function") if call is not None and call.type == "invocation_expression" else None
    if function is None or function.type != "member_access_expression":
        return False
    name = function.child_by_field_name("name")
    receiver = function.child_by_field_name("expression")
    spelled = (_text(name.named_children[0]) if name is not None and name.type == "generic_name" and name.named_children
               else (_text(name) if name is not None else ""))
    reader = readers.get(path)
    if receiver is None or reader is None:
        return False
    if spelled == "Is":
        return _text(receiver) == "It" and _moq_it(reader) and wc._namespace_in_scope(function, reader, "Moq")
    if spelled not in (_MOQ | {"SetupGet", "VerifyGet"}):
        return False
    typed = wc._static_type(receiver, readers, path)
    return typed is not None and not typed.task and wc._moq_argument(typed.node, function, typed.reader) is not None


def _target_type(creation: Node) -> Node | None:
    """The type a target-typed ``new(…)`` makes: the declared type of the
    local or field it initializes, or the return type of the method whose
    body returns it; ``None`` anywhere else."""
    current = creation
    while current.parent is not None and current.parent.type == "parenthesized_expression":
        current = current.parent
    parent = current.parent
    if parent is not None and parent.type == "variable_declarator":
        declaration = parent.parent
        typed = declaration.child_by_field_name("type") if declaration is not None and declaration.type == "variable_declaration" else None
        return typed if typed is not None and typed.type != "implicit_type" else None
    if parent is not None and parent.type in ("arrow_expression_clause", "return_statement"):
        function = parent.parent if parent.type == "arrow_expression_clause" else _enclosing(parent, ("method_declaration", "local_function_statement", "lambda_expression", "anonymous_method_expression", "accessor_declaration", "property_declaration"))
        if function is not None and function.type in ("method_declaration", "local_function_statement"):
            returns = function.child_by_field_name("returns") or function.child_by_field_name("type")
            if returns is not None and "async" not in _modifiers(function):
                return returns
    return None


class _RecordUses:
    """Where a value of the record may go: a member read of one of its
    properties, or an argument of a checkout method or constructor taking
    the record, or of an in-process mediator dispatch when the checkout
    handles the record."""

    def __init__(self, checkout: _Checkout, record: Node, properties: tuple[str, ...], handled: bool):
        self.checkout = checkout
        self.record = record
        self.properties = frozenset(properties)
        self.handled = handled

    def value(self, node: Node, path: str, depth: int = 0) -> str | None:
        current = node
        while current.parent is not None and current.parent.type == "parenthesized_expression":
            current = current.parent
        parent = current.parent
        if parent is None:
            return "an unexpected position"
        if parent.type == "member_access_expression" and parent.child_by_field_name("expression") == current:
            name = parent.child_by_field_name("name")
            if name is not None and _text(name) in self.properties:
                return None
            return f"used as .{_text(name) if name is not None else '?'} (ToString, Equals and the like read every property)"
        if parent.type == "argument" and not any(c.type in ("ref", "out", "in") for c in parent.children):
            return self.argument(parent, path)
        if parent.type == "variable_declarator" and depth == 0:
            statement = parent.parent.parent if parent.parent is not None else None
            name = _name(parent)
            if statement is None or statement.type != "local_declaration_statement" or name is None:
                return _ESCAPES
            block = statement.parent
            for later in _walk(block) if block is not None else ():
                if later.start_byte < statement.end_byte or later.type != "identifier" or _text(later) != name:
                    continue
                if later.parent is not None and later.parent.type == "member_access_expression" and (
                    later.parent.child_by_field_name("name") == later
                ):
                    continue
                reason = self.value(later, path, depth + 1)
                if reason is not None:
                    return reason
            return None
        return f"used as {parent.type}{_ESCAPES}"

    def argument(self, argument: Node, path: str) -> str | None:
        """Why the record passed as ``argument`` may leave the checkout's
        own code (a serializer, a logger, a bus, a response), or ``None``."""
        from flag_cleanup import wrapper_csharp as wc

        call = argument.parent.parent if argument.parent is not None else None
        if call is None:
            return "an argument of something unknown"
        items = cpc._items(argument.parent)
        label = argument.child_by_field_name("name")
        if call.type == "invocation_expression":
            function = call.child_by_field_name("function")
            receiver = function.child_by_field_name("expression") if function is not None and function.type == "member_access_expression" else None
            method = function.child_by_field_name("name") if receiver is not None else function
            if method is None or method.type != "identifier":
                return "an argument of a generic or computed call"
            if receiver is not None and _text(method) in _DISPATCHES and self._dispatcher(receiver, path):
                if not self.handled:
                    return "sent to a mediator, but no handler of the repository's takes it"
                return _behaviors_reason(self.checkout)
            if receiver is None or receiver.type in ("this_expression", "base_expression") or _text(receiver) in ("this", "base"):
                owner = _enclosing(call, _TYPE_DECLS)
                declaring = self.checkout.file(path).path
            else:
                typed = _typed_declaration(self.checkout, receiver, path)
                if typed is None:
                    return f"an argument of {_text(method)} on a value whose type is not the repository's"
                declaring, owner = typed
            members = _members_named(owner, _text(method)) if owner is not None else []
        elif call.type in ("object_creation_expression", "implicit_object_creation_expression"):
            from flag_cleanup import wrapper_csharp as wc2

            reader = self.checkout.readers.get(path)
            created = call.child_by_field_name("type") if call.type == "object_creation_expression" else _target_type(call)
            found = wc2._checkout_type(wc2._Typed(created, reader), self.checkout.readers) if reader is not None and created is not None else None
            if found is None:
                return "an argument of a construction of a type that is not the repository's"
            owner, declaring = found[0], str(Path(found[1]).resolve())
            body = owner.child_by_field_name("body")
            members = [m for m in (body.named_children if body is not None else ()) if m.type == "constructor_declaration"]
            if any(c.type == "parameter_list" for c in owner.children):
                members.append(owner)
        else:
            return f"an argument of {call.type}"
        if len(members) != 1:
            return "an argument of a member the repository does not declare once"
        parameters = _parameter_nodes(members[0])
        names = _names_of(parameters)
        slot = names.index(_text(label).removeprefix("@")) if label is not None and _text(label).removeprefix("@") in names else (
            items.index(argument) if label is None else None
        )
        if slot is None or slot >= len(parameters) or parameters[slot].type != "parameter":
            return "an argument the callee's parameters cannot be told for"
        type_node = parameters[slot].child_by_field_name("type")
        reader = self.checkout.readers.get(declaring)
        found_type = wc._checkout_type(wc._Typed(type_node, reader), self.checkout.readers) if reader is not None and type_node is not None else None
        if found_type is None or found_type[0].id != self.record.id:
            return f"passed where {_text(type_node) if type_node is not None else '?'} is taken, not the record (a logger, a serializer or a bus may read every property)"
        return None

    def _dispatcher(self, receiver: Node, path: str) -> bool:
        """Whether ``receiver`` is a mediator's ``ISender``/``IMediator``."""
        from flag_cleanup import wrapper_csharp as wc

        typed = wc._static_type(receiver, self.checkout.readers, path)
        if typed is None or typed.task:
            return False
        node = typed.node
        while node.type in ("qualified_name", "nullable_type") and node.named_children:
            node = node.child_by_field_name("name") if node.type == "qualified_name" else node.named_children[0]
        name = _text(node)
        reader = self.checkout.readers.get(path)
        return (
            name in _DISPATCHERS
            and reader is not None
            and not reader.index.may_declare_type(name)
            and any(wc._namespace_in_scope(receiver, reader, ns) for ns in _MEDIATOR_NAMESPACES)
        )

    def uses(self, scope: Node, name: str, declared: Node, path: str) -> str | None:
        """:meth:`value` for every read of ``name`` in ``scope``."""
        for node in _walk(scope):
            if node.id == declared.id or node.type != "identifier" or _text(node) != name:
                continue
            parent = node.parent
            if parent is not None and parent.type == "member_access_expression" and parent.child_by_field_name("name") == node:
                continue
            if parent is not None and parent.type == "argument" and parent.child_by_field_name("name") == node:
                continue
            reason = self.value(node, path)
            if reason is not None:
                return reason
        return None

    def matcher(self, access: Node, path: str) -> str | None:
        """:meth:`uses` for the parameter of the one lambda handed to
        ``It.Is<R>(…)``; a matcher that is not such a lambda refuses."""
        call = access.parent
        arguments = call.child_by_field_name("arguments") if call is not None and call.type == "invocation_expression" else None
        items = cpc._items(arguments) if arguments is not None else []
        value = cpc._expression(items[0]) if len(items) == 1 else None
        if value is None or value.type != "lambda_expression":
            return "not a lambda"
        parameters = value.child_by_field_name("parameters")
        body = value.child_by_field_name("body")
        if parameters is None or body is None:
            return "not a lambda"
        names = [parameters] if parameters.type == "implicit_parameter" else [
            n for n in _walk(parameters) if n.type == "identifier"
        ]
        if len(names) != 1:
            return "not a one-parameter lambda"
        return self.uses(body, _text(names[0]), names[0], path)


#: Mediator pipeline steps that see every request, whatever its type.
_PIPELINE_BASES = frozenset(
    {
        "IPipelineBehavior", "IStreamPipelineBehavior", "IRequestPreProcessor", "IRequestPostProcessor",
        "IRequestExceptionHandler", "IRequestExceptionAction", "MessagePreProcessor", "MessagePostProcessor",
        "IMessagePreProcessor", "IMessagePostProcessor", "MessageExceptionHandler", "IMessageExceptionHandler",
    }
)


def _behaviors_reason(checkout: _Checkout) -> str | None:
    """Why a request sent through the mediator may be written out by a
    pipeline step of the checkout, or ``None``: every step's message
    parameter is only handed to ``next(…)``, type-tested (``is``, ``as``,
    a ``switch`` on it) or asked its ``GetType()``. A step that logs it,
    serializes it or hands it anywhere else sees every request, this
    record among them, and would lose the property."""
    if checkout._behaviors is not None:
        return checkout._behaviors or None
    pattern = re.compile(rb"\b(?:" + b"|".join(n.encode() for n in sorted(_PIPELINE_BASES)) + rb")\b")
    reason = ""
    found_any = False
    for entry in checkout.listing():
        if not str(entry.path).endswith(".cs"):
            continue
        try:
            data = entry.path.read_bytes()
        except OSError:
            reason = f"{checkout.rel(entry.resolved)} cannot be read"
            break
        if not pattern.search(data):
            continue
        try:
            parsed = checkout.file(entry.resolved)
        except Refused as refusal:
            reason = str(refusal)
            break
        for step in _walk(parsed.root):
            if step.type not in ("class_declaration", "record_declaration", "struct_declaration"):
                continue
            bases = next((c for c in step.children if c.type == "base_list"), None)
            names = {
                _text(n.named_children[0]) for n in _walk(bases) if n.type == "generic_name" and n.named_children
            } if bases is not None else set()
            if not names & _PIPELINE_BASES:
                continue
            found_any = True
            from flag_cleanup import wrapper_csharp as wc

            if wc._test_project(parsed.path, checkout.repo_dir) is True and not _reached_from_production(
                parsed.path, checkout.repo_dir
            ):
                # A test's own step runs only under tests, and a test that
                # observed the property would spell it, which refuses the
                # record already (in code, a string, or a snapshot).
                continue
            found = _step_reason(step, parsed, checkout)
            if found is not None:
                reason = f"{checkout.rel(parsed.path)}:{found[0]}: a mediator pipeline step {found[1]}, and sees this request"
                break
        if reason:
            break
    if not reason and found_any:
        reason = _open_validators(checkout) or ""
    checkout._behaviors = reason
    return reason or None


def _step_reason(step: Node, parsed: _File, checkout: _Checkout) -> tuple[int, str] | None:
    """The first use of a pipeline step's message parameter, followed into
    the checkout's methods (:func:`_flow_reason`), that may write it out:
    ``(line, what)``."""
    type_parameters = {
        _text(n) for p in step.children if p.type == "type_parameter_list"
        for t in p.named_children if t.type == "type_parameter" for n in t.named_children if n.type == "identifier"
    }
    body = step.child_by_field_name("body")
    for method in body.named_children if body is not None else ():
        if method.type != "method_declaration":
            continue
        parameters = [p for p in _parameter_nodes(method) if p.type == "parameter"]
        for message in parameters:
            type_node = message.child_by_field_name("type")
            if type_node is None or _text(type_node).rstrip("?") not in type_parameters:
                continue
            found = _flow_reason(method, _name(message) or "", parsed, checkout, 0, set())
            if found is not None:
                return found
    return None


#: How many checkout methods a pipeline step's message is followed through.
_FLOW_DEPTH = 4
#: FluentValidation's entry points that take the message: a validator of
#: the record's own type must spell it, which the base-list rule refuses.
_VALIDATION_CALLS = frozenset({"Validate", "ValidateAsync", "ValidateAndThrow", "ValidateAndThrowAsync"})


def _flow_reason(
    method: Node, name: str, parsed: _File, checkout: _Checkout, depth: int, seen: set[tuple[str, int, str]]
) -> tuple[int, str] | None:
    """Where ``name``, a parameter of ``method`` holding the message, may be
    written out, or ``None``. Each use must hand it to ``next(…)``, type-test
    it (``is``, ``as``, a ``switch``), ask its ``GetType()``, give it to
    FluentValidation (an ``IValidator<T>``'s ``Validate``, a
    ``ValidationContext<T>``), or pass it to a checkout method (every
    implementation of an interface's), not virtual, whose own parameter is
    followed the same way, to :data:`_FLOW_DEPTH`."""
    key = (parsed.path, method.start_byte, name)
    if key in seen:
        return None
    seen.add(key)
    code = method.child_by_field_name("body") or next(
        (c for c in method.children if c.type == "arrow_expression_clause"), None
    )
    if code is None:
        return None
    # Only the framework's `next` of the step's own `Handle`/`Process` hands
    # the message on to the pipeline. Any other delegate (at a deeper hop
    # especially) runs whatever its caller supplied: not trusted.
    delegates = _framework_next(method, parsed, checkout) - {name} if depth == 0 else set()
    for node in _walk(code):
        if node.type != "identifier" or _text(node) != name:
            continue
        parent = node.parent
        if parent is not None and parent.type in ("variable_declarator", "parameter") and (
            parent.child_by_field_name("name") == node
        ):
            return node.start_point[0] + 1, f"declares another {name}"
        if parent is not None and parent.type == "implicit_parameter":
            return node.start_point[0] + 1, f"declares another {name}"
        if _passes_through(node, delegates):
            continue
        reason = _flows_on(node, parsed, checkout, depth, seen)
        if reason is not None:
            return reason
    return None


#: Mediator's and MediatR's delegate types for the rest of the pipeline.
_NEXT_DELEGATES = frozenset({"MessageHandlerDelegate", "RequestHandlerDelegate", "StreamHandlerDelegate"})


def _framework_next(method: Node, parsed: _File, checkout: _Checkout) -> set[str | None]:
    """The parameters of a pipeline step's own ``Handle``/``Process`` typed
    as the mediator package's handler delegate (no checkout type of that
    name)."""
    if _name(method) not in ("Handle", "Process"):
        return set()
    reader = checkout.readers.get(parsed.path)
    found: set[str | None] = set()
    for parameter in _parameter_nodes(method):
        type_node = parameter.child_by_field_name("type") if parameter.type == "parameter" else None
        while type_node is not None and type_node.type == "qualified_name":
            type_node = type_node.child_by_field_name("name")
        spelled = (
            _text(type_node.named_children[0]) if type_node is not None and type_node.type == "generic_name" and type_node.named_children
            else (_text(type_node) if type_node is not None else "")
        )
        if spelled in _NEXT_DELEGATES and reader is not None and not reader.index.may_declare_type(spelled):
            found.add(_name(parameter))
    return found


def _flows_on(node: Node, parsed: _File, checkout: _Checkout, depth: int, seen) -> tuple[int, str] | None:
    """For a use of the message that is an argument: ``None`` when it goes
    to FluentValidation or to a followed checkout method; else where and
    why not."""
    from flag_cleanup import wrapper_csharp as wc

    line = node.start_point[0] + 1
    current = node
    while current.parent is not None and current.parent.type in ("parenthesized_expression", "postfix_unary_expression"):
        current = current.parent
    argument = current.parent
    what = (
        f"uses its message as {argument.type if argument is not None else '?'} "
        f"({' '.join(_text(argument).split())[:60] if argument is not None else ''})"
    )
    if argument is None or argument.type != "argument" or argument.parent is None or argument.parent.parent is None:
        return line, what
    call = argument.parent.parent
    reader = checkout.readers.get(parsed.path)
    fluent = reader is not None and wc._namespace_in_scope(call, reader, "FluentValidation")
    if call.type == "object_creation_expression":
        simple = call.child_by_field_name("type")
        while simple is not None and simple.type == "qualified_name":
            simple = simple.child_by_field_name("name")
        spelled = (
            _text(simple.named_children[0]) if simple is not None and simple.type == "generic_name" and simple.named_children else ""
        )
        if fluent and spelled == "ValidationContext" and not reader.index.may_declare_type("ValidationContext"):
            return None
        return line, what
    if call.type != "invocation_expression":
        return line, what
    function = call.child_by_field_name("function")
    member_access = function is not None and function.type == "member_access_expression"
    callee = function.child_by_field_name("name") if member_access else function
    receiver = function.child_by_field_name("expression") if member_access else None
    if callee is None:
        return line, what
    if callee.type == "generic_name":
        callee = callee.named_children[0] if callee.named_children else callee
    if callee.type != "identifier":
        return line, what
    if fluent and receiver is not None and _text(callee) in _VALIDATION_CALLS:
        typed = wc._static_type(receiver, checkout.readers, parsed.path)
        node_type = typed.node if typed is not None and not typed.task else None
        while node_type is not None and node_type.type in ("nullable_type", "qualified_name"):
            node_type = node_type.child_by_field_name("name") if node_type.type == "qualified_name" else node_type.named_children[0]
        if (
            node_type is not None and node_type.type == "generic_name" and node_type.named_children
            and _text(node_type.named_children[0]) == "IValidator"
            and not reader.index.may_declare_type("IValidator")
        ):
            return None
    if depth >= _FLOW_DEPTH:
        return line, f"{what}, too deep to follow"
    # A checkout method: every declaration that may run, each followed.
    try:
        if receiver is None or receiver.type == "this_expression" or _text(receiver) == "this":
            owner = _enclosing(call, _TYPE_DECLS)
            declaring = parsed.path
        else:
            typed_owner = _typed_declaration(checkout, receiver, parsed.path)
            if typed_owner is None:
                return line, f"{what}: a callee this cannot follow"
            declaring, owner = typed_owner
        if owner is None:
            return line, what
        member = _method_member(checkout, declaring, owner, _text(callee), argument)
    except Refused as refusal:
        return line, f"{what}: {refusal}"
    for path, _owner, declared in member.declarations:
        if _modifiers(declared) & {"virtual", "abstract", "override", "extern"} or _attributed(declared):
            return line, f"{what}: {member.callee} may be overridden or bound elsewhere"
        found = _flow_reason(declared, member.name, checkout.file(path), checkout, depth + 1, seen)
        if found is not None:
            return found
    return None


def _reached_from_production(path: str, repo_dir: str) -> bool:
    """Whether a project that is not a test project (a load-test runner, a
    seeding tool) references the test project holding ``path``, so its
    steps may run outside tests. An unreadable project graph reaches it."""
    from flag_cleanup import csharp_family
    from flag_cleanup import cross_file_csharp as xcs
    from flag_cleanup import wrapper_csharp as wc

    projects = xcs._project_dirs(repo_dir)
    home = xcs._project_of(path, projects)
    for project in projects:
        if project == home or wc._project_is_test(project, repo_dir) is True:
            continue
        csproj = next(iter(sorted(project.glob("*.csproj"))), None)
        if csproj is None or csharp_family.sees(repo_dir, str(csproj), path):
            return True
    return False


def _open_validators(checkout: _Checkout) -> str | None:
    """A FluentValidation validator over a type parameter of its own
    (``class V<T> : AbstractValidator<T>``), which would see every request
    and may read its properties by reflection; ``None`` when there is none."""
    pattern = re.compile(rb"\b(?:AbstractValidator|IValidator|InlineValidator)\s*<")
    for entry in checkout.listing():
        if not str(entry.path).endswith(".cs"):
            continue
        try:
            data = entry.path.read_bytes()
        except OSError:
            return f"{checkout.rel(entry.resolved)} cannot be read"
        if not pattern.search(data):
            continue
        try:
            parsed = checkout.file(entry.resolved)
        except Refused as refusal:
            return str(refusal)
        for declaration in _walk(parsed.root):
            if declaration.type not in ("class_declaration", "record_declaration", "struct_declaration"):
                continue
            own = {
                _text(n) for p in declaration.children if p.type == "type_parameter_list"
                for t in p.named_children if t.type == "type_parameter" for n in t.named_children if n.type == "identifier"
            }
            bases = next((c for c in declaration.children if c.type == "base_list"), None)
            for generic in _walk(bases) if bases is not None and own else ():
                if generic.type != "generic_name" or not generic.named_children:
                    continue
                if _text(generic.named_children[0]) not in ("AbstractValidator", "IValidator", "InlineValidator"):
                    continue
                arguments = next((c for c in generic.named_children if c.type == "type_argument_list"), None)
                if arguments is not None and any(_text(a) in own for a in arguments.named_children):
                    return (
                        f"{checkout.rel(parsed.path)}:{declaration.start_point[0] + 1}: a validator over any type "
                        f"({_name(declaration)}) sees every request"
                    )
    return None


def _passes_through(node: Node, delegates: set[str | None]) -> bool:
    current = node
    while current.parent is not None and current.parent.type in ("parenthesized_expression", "postfix_unary_expression"):
        current = current.parent  # `message!`
    parent = current.parent
    if parent is None:
        return False
    if parent.type in ("is_pattern_expression", "is_expression") and parent.child_by_field_name("expression") == current:
        return True
    if parent.type == "as_expression" and parent.named_children and parent.named_children[0] == current:
        return True
    if parent.type == "switch_expression" and parent.named_children and parent.named_children[0] == current:
        return True
    if parent.type == "switch_statement" and parent.child_by_field_name("value") == current:
        return True
    if parent.type == "member_access_expression" and parent.child_by_field_name("expression") == current:
        name = parent.child_by_field_name("name")
        call = parent.parent
        return (
            name is not None and _text(name) == "GetType" and call is not None
            and call.type == "invocation_expression" and call.child_by_field_name("function") == parent
        )
    if parent.type == "argument" and parent.parent is not None and parent.parent.parent is not None:
        call = parent.parent.parent
        function = call.child_by_field_name("function") if call.type == "invocation_expression" else None
        return function is not None and function.type == "identifier" and _text(function) in delegates
    return False


def _handler_base(generic: Node, path: str, checkout: _Checkout) -> bool:
    """Whether ``generic`` (in a base list) is an in-process request
    handler's base of a mediator package the file imports."""
    from flag_cleanup import wrapper_csharp as wc

    name = _text(generic.named_children[0]) if generic.named_children else ""
    reader = checkout.readers.get(path)
    return (
        name in _HANDLER_BASES
        and reader is not None
        and not reader.index.may_declare_type(name)
        and any(wc._namespace_in_scope(generic, reader, ns) for ns in _MEDIATOR_NAMESPACES)
    )


def _record_spellings(checkout: _Checkout, member: _Member) -> tuple[frozenset[str], _RecordUses]:
    """Refuses any spelling of the record's name this pass does not account
    for (see the module docstring). Returns the names of the methods and
    constructors that take it as a parameter (the only places outside a file
    spelling it where a target-typed ``new(…)`` can mean it), and where its
    values may go."""
    from flag_cleanup import wrapper_csharp as wc

    _, record, _ = member.declarations[0]
    spellings = list(checkout.spelling(member.callee))
    # A handler of a mediator package: the dispatch that reaches it is in-process.
    handled = False
    for path, node in spellings:
        parent = node.parent
        generic = parent.parent if parent is not None and parent.type == "type_argument_list" else None
        if (
            generic is not None and generic.parent is not None and generic.parent.type == "base_list"
            and parent.named_children and parent.named_children[0] == node
            and _handler_base(generic, path, checkout)
        ):
            handled = True
    uses = _RecordUses(checkout, record, _names_of(_parameter_nodes(record)), handled)
    takers: set[str] = set()
    for path, node in spellings:
        where = f"{checkout.rel(path)}:{node.start_point[0] + 1}"
        current = node
        while current.parent is not None and current.parent.type in ("qualified_name", "alias_qualified_name"):
            if current.parent.child_by_field_name("name") != current:
                raise Refused(f"{where}: {member.callee} qualifies a name")
            current = current.parent
        parent = current.parent
        kind = parent.type if parent is not None else ""
        if kind == "record_declaration" and parent.child_by_field_name("name") == current:
            if parent.id == record.id:
                continue
            raise Refused(f"{where}: another type of the same name")
        if kind == "object_creation_expression" and parent.child_by_field_name("type") == current:
            if parent.child_by_field_name("initializer") is not None or any(
                c.type == "initializer_expression" for c in parent.children
            ):
                raise Refused(f"{where}: a construction with an object initializer")
            if _lambda_outside_moq(parent, checkout.readers, path):
                raise Refused(f"{where}: a construction inside a lambda (a scheduler or provider may record it)")
            reason = uses.value(parent, path)
            if reason is not None:
                raise Refused(f"{where}: a construction {reason}")
            continue
        if kind == "parameter" and parent.child_by_field_name("type") == current:
            function = parent.parent.parent if parent.parent is not None else None
            if function is None or function.type not in ("method_declaration", "constructor_declaration"):
                raise Refused(f"{where}: a parameter of a lambda or local function takes it")
            if _attributed(parent) or _attributed(function):
                raise Refused(f"{where}: an attributed parameter or method takes it (model binding)")
            if _modifiers(function) & {"override", "virtual", "abstract", "extern"}:
                raise Refused(f"{where}: an overridable method takes it (a framework may call it)")
            owner = _enclosing(function, _TYPE_DECLS)
            if owner is None or _controller(owner):
                raise Refused(f"{where}: a controller takes it (model binding)")
            reason = _in_process_owner(owner, path, checkout)
            if reason is not None:
                raise Refused(f"{where}: {reason}")
            takers.add(_name(function) or "")
            declared = parent.child_by_field_name("name")
            body = function.child_by_field_name("body") or next(
                (c for c in function.children if c.type == "arrow_expression_clause"), None
            )
            if declared is not None and body is not None:
                reason = uses.uses(body, _text(declared), declared, path)
                if reason is not None:
                    raise Refused(f"{where}: its parameter is {reason}")
            continue
        if kind == "variable_declaration" and parent.child_by_field_name("type") == current:
            if parent.parent is None or parent.parent.type != "local_declaration_statement":
                raise Refused(f"{where}: a field holds it")
            block = parent.parent.parent
            for declarator in parent.named_children:
                name = declarator.child_by_field_name("name") if declarator.type == "variable_declarator" else None
                if name is None or block is None:
                    continue
                reason = uses.uses(block, _text(name), name, path)
                if reason is not None:
                    raise Refused(f"{where}: a local of it is {reason}")
            continue
        if kind == "type_argument_list":
            generic = parent.parent
            holder = generic.parent if generic is not None else None
            if holder is not None and holder.type == "base_list":
                if _handler_base(generic, path, checkout):
                    continue
                raise Refused(f"{where}: a base type's argument (a message handler may be fed off the wire)")
            if holder is not None and holder.type == "member_access_expression" and holder.child_by_field_name("name") == generic:
                qualifier = holder.child_by_field_name("expression")
                callee = _text(generic.named_children[0]) if generic.named_children else ""
                reader = checkout.readers.get(path)
                if (
                    qualifier is not None
                    and _text(qualifier) == "It"
                    and callee in ("IsAny", "Is")
                    and reader is not None
                    and _moq_it(reader)
                    and wc._namespace_in_scope(holder, reader, "Moq")
                ):
                    reason = uses.matcher(holder, path) if callee == "Is" else None
                    if reason is not None:
                        raise Refused(f"{where}: a matcher's parameter is {reason}")
                    continue
            raise Refused(f"{where}: a type argument (a serializer or container may build it)")
        raise Refused(f"{where}: {member.callee} is used as {kind}")
    return frozenset(takers), uses


def _in_process_owner(owner: Node, path: str, checkout: _Checkout) -> str | None:
    """Why a method of ``owner`` taking the record may be called by
    something outside the repository (a framework, a bus), or ``None``: its
    bases are the repository's own, ``IDisposable``, or an in-process
    mediator handler's."""
    from flag_cleanup import wrapper_csharp as wc

    reader = checkout.readers.get(path)
    for base in wc._base_nodes(owner):
        node = base.child_by_field_name("name") if base.type == "qualified_name" else base
        if node is not None and node.type == "generic_name" and _handler_base(node, path, checkout):
            continue
        simple = _text(base).split("<")[0].split(".")[-1]
        if simple in _LIBRARY_BASES:
            continue
        if reader is None or wc._checkout_type(wc._Typed(base, reader), checkout.readers) is None:
            return f"{_name(owner)} has a base ({_text(base)}) through which a framework may call it"
    return None


def _moq_it(reader) -> bool:
    """Whether ``It`` can only be Moq's: no checkout type, and no member of
    one, has the name (a member would bind first)."""
    index = reader.index
    return not index.may_declare_type("It") and not any(
        "It" in info.members for infos in index.by_last.values() for info in infos
    )


def _it_is_record(node: Node, checkout: _Checkout, path: str, record: Node) -> bool:
    """Whether ``node`` is the parameter of the lambda handed to
    ``It.Is<R>(q => …)``, with ``R`` the record."""
    from flag_cleanup import wrapper_csharp as wc

    name = _text(node)
    lam = _enclosing(node, ("lambda_expression",))
    while lam is not None:
        parameters = lam.child_by_field_name("parameters")
        if parameters is not None and parameters.type == "implicit_parameter" and _text(parameters) == name:
            break
        if parameters is not None and parameters.type == "identifier" and _text(parameters) == name:
            break
        lam = _enclosing(lam, ("lambda_expression",))
    if lam is None:
        return False
    argument = lam.parent
    call = argument.parent.parent if argument is not None and argument.type == "argument" and argument.parent is not None else None
    if call is None or call.type != "invocation_expression":
        return False
    function = call.child_by_field_name("function")
    if function is None or function.type != "member_access_expression":
        return False
    generic = function.child_by_field_name("name")
    qualifier = function.child_by_field_name("expression")
    if (
        generic is None or generic.type != "generic_name" or qualifier is None or _text(qualifier) != "It"
        or _text(generic.named_children[0]) != "Is"
    ):
        return False
    reader = checkout.readers.get(path)
    if reader is None or not _moq_it(reader) or not wc._namespace_in_scope(function, reader, "Moq"):
        return False
    arguments = next((c for c in generic.named_children if c.type == "type_argument_list"), None)
    if arguments is None or len(arguments.named_children) != 1:
        return False
    found = wc._checkout_type(wc._Typed(arguments.named_children[0], reader), checkout.readers)
    return found is not None and found[0].id == record.id


def _record_reads(checkout: _Checkout, member: _Member, plan: Plan) -> None:
    """Each read of the record's property: the literal outside tests, the
    test deleted inside one."""
    _, record, _ = member.declarations[0]
    for path, node in checkout.spelling(member.name):
        parsed = checkout.file(path)
        where = f"{checkout.rel(path)}:{node.start_point[0] + 1}"
        parent = node.parent
        if parent is None:
            continue
        if parent.type == "parameter" and parent.child_by_field_name("name") == node:
            if parent.parent is not None and parent.parent.parent is not None and parent.parent.parent.id == record.id:
                continue
            continue  # another declaration's parameter
        if parent.type == "argument" and parent.child_by_field_name("name") == node:
            continue  # a named argument: the construction is judged with its call
        if parent.type in ("name_colon",) :
            continue
        if parent.type == "member_access_expression" and parent.child_by_field_name("name") == node:
            receiver = parent.child_by_field_name("expression")
            if receiver is None:
                raise Refused(f"{where}: a read of {member.name} with no receiver")
            ours = receiver.type == "identifier" and _it_is_record(receiver, checkout, path, record)
            if not ours:
                typed = _typed_declaration(checkout, receiver, path)
                if typed is not None:
                    if typed[1].id != record.id:
                        continue  # another type's member of the name
                    ours = True
                elif _library_typed(checkout, receiver, path):
                    continue
                else:
                    raise Refused(f"{where}: a read of {member.name} on a value whose type this cannot tell")
            if _written(parent):
                raise Refused(f"{where}: {member.name} is written")
            test = _test_method(parent, parsed.data)
            if test is not None:
                _delete_test(plan, parsed, test)
                continue
            if not cpc._inert(receiver):
                raise Refused(f"{where}: a read of {member.name} on a receiver that may do work")
            plan.reads.setdefault(path, []).append((parent.start_byte, parent.end_byte))
            continue
        if parent.type in ("subpattern", "with_initializer", "initializer_expression", "property_pattern_clause") or (
            parent.type == "assignment_expression" and parent.child_by_field_name("left") == node
        ):
            raise Refused(f"{where}: {member.name} is set or matched by name (with, initializer or pattern)")
        owner = _enclosing(node, _TYPE_DECLS)
        if owner is not None and owner.id == record.id:
            raise Refused(f"{where}: the record reads {member.name} itself")
        raise Refused(f"{where}: {member.name} is used as {parent.type}")


def _delete_test(plan: Plan, parsed: _File, test: Node) -> None:
    span = _test_span(test, parsed.data)
    spans = plan.cuts.setdefault(parsed.path, [])
    if span not in spans:
        spans.append(span)
        plan.tests.setdefault(parsed.path, []).append(_name(test) or "")


def _parameter_reads(checkout: _Checkout, member: _Member, plan: Plan) -> None:
    """Each read of the parameter in each declaration's body becomes the literal."""
    for path, _, method in member.declarations:
        body = method.child_by_field_name("body")
        if body is None:
            for child in method.children:
                if child.type == "arrow_expression_clause":
                    body = child
        if body is None:
            continue  # an interface member: nothing reads it
        parameter = _parameter_nodes(method)[member.index]
        if _shadowed(method, member.name, parameter.child_by_field_name("name")):
            raise Refused(f"{checkout.rel(path)}: {member.name} is declared again inside {member.callee}")
        for node in _walk(body):
            if node.type != "identifier" or _text(node).removeprefix("@") != member.name:
                continue
            parent = node.parent
            if parent is not None and parent.type == "member_access_expression" and parent.child_by_field_name("name") == node:
                continue
            if parent is not None and parent.type == "argument" and parent.child_by_field_name("name") == node:
                continue
            if parent is not None and parent.type == "name_colon":
                continue
            if _written(node):
                raise Refused(f"{checkout.rel(path)}:{node.start_point[0] + 1}: {member.name} is written or named")
            plan.reads.setdefault(path, []).append((node.start_byte, node.end_byte))


def _decide_argument(
    checkout: _Checkout, member: _Member, call: _Call, kept: str, plan: Plan, depth: int
) -> None:
    parsed = checkout.file(call.path)
    where = f"{checkout.rel(call.path)}:{call.call.start_point[0] + 1}"
    removed = "false" if kept == "true" else "true"
    if call.argument_list is None:
        raise Refused(f"{where}: a call with no argument list")
    names = _names_of(_parameter_nodes(member.declarations[0][2]))
    bound = cpc._bound(cpc._items(call.argument_list), member.index, names)
    if isinstance(bound, str):
        raise Refused(f"{where}: {bound}")
    test = _test_method(call.call, parsed.data)
    if bound is None:
        default = _default(_parameter_nodes(member.declarations[0][2])[member.index])
        if default != kept:
            raise Refused(f"{where}: a call relying on a default that is not {kept}")
        return
    value = cpc._expression(bound)
    if value is None:
        raise Refused(f"{where}: an argument with a modifier")
    text = _text(value)
    if value.type == "boolean_literal" and text == kept:
        plan.marks.setdefault(call.path, []).append((value.start_byte, value.end_byte, "argument"))
        plan.arguments += 1
        return
    if value.type == "boolean_literal" and text == removed:
        if test is None:
            raise Refused(f"{where}: a call outside any test passes {removed}")
        _delete_test(plan, parsed, test)
        return
    if call.mock and re.fullmatch(r"It\s*\.\s*IsAny\s*<\s*bool\s*>\s*\(\s*\)", text):
        plan.marks.setdefault(call.path, []).append((value.start_byte, value.end_byte, "argument"))
        plan.arguments += 1
        return
    if value.type == "identifier" and depth < _MAX_DEPTH:
        helper = _helper_parameter(checkout, call.path, value)
        if helper is not None:
            sub = _plan_member(checkout, helper, kept, depth + 1)
            # The helper's one read of its parameter is this argument, which
            # goes rather than becoming the literal.
            reads = sub.reads.get(call.path, [])
            if (value.start_byte, value.end_byte) in reads:
                reads.remove((value.start_byte, value.end_byte))
            plan.merge(sub)
            plan.marks.setdefault(call.path, []).append((value.start_byte, value.end_byte, "argument"))
            plan.arguments += 1
            return
    raise Refused(f"{where}: passes {' '.join(text.split())[:60]}, not {kept}")


def _helper_parameter(checkout: _Checkout, path: str, value: Node) -> _Member | None:
    """The private helper whose ``bool`` parameter ``value`` reads, when that
    read is its only use of it."""
    name = _text(value)
    method = _enclosing(value, _FUNCTIONS)
    if method is None or method.type != "method_declaration":
        return None
    parameters = _parameter_nodes(method)
    names = _names_of(parameters)
    if name not in names:
        return None
    if "private" not in _modifiers(method) or _modifiers(method) & (_OPAQUE - {"static"}) or _attributed(method):
        return None
    if any(c.type == "type_parameter_list" for c in method.children):
        return None
    owner = _enclosing(method, _TYPE_DECLS)
    if owner is None or "partial" in _modifiers(owner) or owner.type == "interface_declaration":
        return None
    reads = [
        n for n in _walk(method)
        if n.type == "identifier" and _text(n) == name and n.parent is not None
        and not (n.parent.type == "parameter" and n.parent.child_by_field_name("name") == n)
        and not (n.parent.type == "member_access_expression" and n.parent.child_by_field_name("name") == n)
        and not (n.parent.type == "argument" and n.parent.child_by_field_name("name") == n)
    ]
    if reads != [value]:
        return None
    method_name = _name(method) or ""
    if len(_members_named(owner, method_name)) != 1:
        return None
    index = names.index(name)
    return _Member("method", [(path, owner, method)], index, name, method_name, frozenset({_name(owner) or ""}))


def _plan_member(checkout: _Checkout, member: _Member, kept: str, depth: int = 0) -> Plan:
    plan = Plan(member.label, kept)
    for path, owner, declared in member.declarations:
        where = checkout.rel(path)
        if _published(path, owner, checkout.repo_dir) and (member.kind == "record" or "public" in _modifiers(declared) or owner.type == "interface_declaration"):
            raise Refused(f"{where}: public in a project that may be packed")
        if member.kind == "method":
            modifiers = _modifiers(declared)
            if modifiers & (_OPAQUE - {"static"}) or _attributed(declared):
                raise Refused(f"{where}: {member.callee} is virtual, abstract, override, new, extern, partial or attributed")
            if any(c.type == "type_parameter_list" for c in declared.children):
                raise Refused(f"{where}: {member.callee} is generic")
            if owner.type != "interface_declaration" and _controller(owner):
                raise Refused(f"{where}: {_name(owner)} may be a controller (model binding)")
        parameter = _parameter_nodes(declared)[member.index]
        reason = _bool_parameter(parameter, kept)
        if reason is not None:
            raise Refused(f"{where}: {reason}")
        parsed = checkout.file(path)
        plan.cuts.setdefault(path, []).extend(_param_tag(declared, parsed.data, member.name))
        plan.marks.setdefault(path, []).append((parameter.start_byte, parameter.end_byte, "parameter"))
        plan.declarations.append(
            (path, _name(owner) or "", _name(declared) or "", member.name)
        )
    if member.kind == "record":
        takers, uses = _record_spellings(checkout, member)
        _record_constructions(checkout, member, kept, plan, depth, takers, uses)
        _record_reads(checkout, member, plan)
        _string_free(checkout, member.name, any_case=True)
        _string_free(checkout, member.callee, any_case=False)
    else:
        for call in _method_calls(checkout, member):
            _decide_argument(checkout, member, call, kept, plan, depth)
        _parameter_reads(checkout, member, plan)
        _string_free(checkout, member.callee, any_case=False)
        _no_signature_cref(checkout, member.callee)
    index = checkout.readers.get(member.declarations[0][0])
    if index is not None:
        for word in (member.callee, member.name):
            if index.index.spelled_where_unparsed(word):
                raise Refused(f"a file this cannot parse whole may spell {word}")
    return plan


def _handed_to(creation: Node, takers: frozenset[str]) -> bool:
    """Whether a target-typed ``new(…)`` is, directly or as a branch of a
    conditional or switch expression, an argument of a call or construction
    named like one of ``takers``: the only way its expected type can be a
    parameter's of theirs."""
    current = creation
    while current.parent is not None and current.parent.type in (
        "parenthesized_expression", "conditional_expression", "switch_expression_arm", "switch_expression",
    ):
        current = current.parent
    argument = current.parent
    if argument is None or argument.type != "argument" or argument.parent is None:
        return False
    call = argument.parent.parent
    if call is None:
        return False
    if call.type == "invocation_expression":
        return (_callee(call) or "") in takers or _callee(call) is None
    if call.type == "object_creation_expression":
        return (_callee(call) or "") in takers or _callee(call) is None
    return True  # an initializer, an indexer, a base call: not told apart


def _record_constructions(
    checkout: _Checkout, member: _Member, kept: str, plan: Plan, depth: int, takers: frozenset[str],
    uses: _RecordUses,
) -> None:
    """Each construction's argument, found as a constructor parameter's are.

    A target-typed ``new(…)`` builds the record only where its expected type
    is the record, which a file that does not spell it can only get from a
    parameter of one of ``takers``: every property, field, return type and
    type argument of the record is refused, so no other member hands one
    out, and no value of it reaches such a file to fix a generic call's type
    argument. Every other file is said not to see it."""
    from flag_cleanup import csharp_family

    path, record, _ = member.declarations[0]
    word = re.compile(rf"(?<![\w@]){re.escape(member.callee)}(?!\w)".encode())
    calls = re.compile(
        rb"(?<![\w@])(?:" + b"|".join(re.escape(t.encode()) for t in sorted(takers)) + rb")\s*\("
    ) if takers else None

    def may_target(caller: str) -> bool:
        try:
            data = Path(caller).read_bytes()
        except OSError:
            return True
        # An identifier spelled with an escape refused the whole pass (`_escaped`).
        if word.search(data):
            return True
        if calls is None or not calls.search(data):
            return False
        root = syntax._parse(data.decode("utf-8", "replace").removeprefix("\ufeff"), "csharp")
        return root.has_error or any(
            n.type == "implicit_object_creation_expression" and _handed_to(n, takers) for n in _walk(root)
        )

    parameters = next(c for c in record.children if c.type == "parameter_list")
    names = _names_of(_parameter_nodes(record))
    sites, reason = cpc._references(
        member.callee,
        path,
        record.start_byte - (3 if checkout.file(path).data.startswith(b"\xef\xbb\xbf") else 0),
        member.index,
        names,
        cpc._arity(parameters),
        checkout.repo_dir,
        cpc._namespace_of(record),
        inert=lambda node: True,
        sees=lambda caller: csharp_family.sees(checkout.repo_dir, caller, path) and may_target(caller),
        interfaces={
            **cpc._interface_positions(parameters, checkout.file(path).root, path, checkout.repo_dir),
            **{
                position: cpc.BOOL
                for position, parameter in enumerate(_parameter_nodes(record))
                if parameter.child_by_field_name("type") is not None
                and _text(parameter.child_by_field_name("type")) == "bool"
            },
        },
        constructor_names=frozenset(names),
    )
    if reason is not None:
        raise Refused(reason)
    for site in sites:
        parsed = checkout.file(site.path)
        value = parsed.root.descendant_for_byte_range(site.start, site.end)
        while value is not None and (value.type != "argument" or (
            value.start_byte > site.start or value.end_byte < site.end
        )):
            value = value.parent
        if value is None:
            raise Refused(f"{checkout.rel(site.path)}: a construction's argument could not be found again")
        argument = value
        call = argument.parent.parent if argument.parent is not None else None
        if call is None:
            raise Refused(f"{checkout.rel(site.path)}: a construction's argument could not be found again")
        reason = "is inside a lambda (a scheduler or provider may record it)" if _lambda_outside_moq(
            call, checkout.readers, parsed.path
        ) else (
            uses.value(call, parsed.path)
        )
        if reason is not None:
            raise Refused(f"{checkout.rel(site.path)}:{call.start_point[0] + 1}: a construction {reason}")
        fake = _Call(parsed.path, call, argument.parent)
        _decide_argument(checkout, member, fake, kept, plan, depth)
    _absent_arguments_ok(checkout, member, kept)


def _absent_arguments_ok(checkout: _Checkout, member: _Member, kept: str) -> None:
    """A record parameter with no default is passed by every construction;
    one whose default is the kept literal may be left out."""
    parameter = _parameter_nodes(member.declarations[0][2])[member.index]
    default = _default(parameter)
    if default is not None and default != kept:
        raise Refused(f"{member.name}'s default is not {kept}")


def _string_free(checkout: _Checkout, word: str, any_case: bool) -> None:
    """Refuses when a C# string spells ``word``, or, with ``any_case``, when
    any file but prose spells it in any case."""
    from flag_cleanup.csharp_residue import _text_files

    flags = re.IGNORECASE if any_case else 0
    pattern = re.compile(rf"(?<![\w@]){re.escape(word)}(?!\w)", flags)
    raw = re.compile(rf"(?<![\w@]){re.escape(word)}(?!\w)".encode(), flags)
    paths = (
        [Path(p) for p in _text_files(checkout.repo_dir)]
        if any_case
        else [entry.path for entry in checkout.listing() if str(entry.path).endswith(".cs")]
    )
    for path in paths:
        name = str(path)
        try:
            data = path.read_bytes()
        except OSError as exc:
            raise Refused(f"{checkout.rel(str(path))} cannot be read") from exc
        if not raw.search(data):
            continue
        if name.endswith(".cs"):
            parsed = checkout.file(str(path))
            for node in _walk(parsed.root):
                if node.type in _STRINGS and pattern.search(_text(node)):
                    raise Refused(f"{checkout.rel(parsed.path)}:{node.start_point[0] + 1}: a string spells {word}")
            continue
        if b"\0" in data[:8192]:
            continue
        if name.lower().endswith(_PROSE) and not _SNAPSHOT.search(name):
            continue
        raise Refused(f"{checkout.rel(str(path))} spells {word} (a serialized body, a snapshot or a client)")


def _no_signature_cref(checkout: _Checkout, method: str) -> None:
    pattern = re.compile(rf"""cref\s*=\s*["'][^"']*\b{re.escape(method)}\s*\(""".encode())
    for entry in checkout.listing():
        if not str(entry.path).endswith(".cs"):
            continue
        try:
            data = entry.path.read_bytes()
        except OSError as exc:
            raise Refused(f"{checkout.rel(entry.resolved)} cannot be read") from exc
        if pattern.search(data):
            raise Refused(f"{checkout.rel(entry.resolved)}: a doc cref gives {method}'s signature (CS1574)")


# --- applying the plans --------------------------------------------------------------


def render_read_rules(sentinel: str) -> str:
    """Seed rules writing each marked read as its literal, in the group the
    flag fold's cascade starts from."""
    rules = []
    for literal in _BOOLEANS:
        rules.append(
            "\n".join(
                [
                    "[[rules]]",
                    f'name = "constant_argument_{literal}"',
                    'query = """(\n  (invocation_expression function: (identifier) @name arguments: (argument_list)) @call\n'
                    f'  (#eq? @name "{sentinel}_{literal}")\n)"""',
                    'replace_node = "call"',
                    f'replace = "{literal}"',
                    "is_seed_rule = true",
                    'groups = ["replace_expression_with_boolean_literal"]',
                ]
            )
            + "\n"
        )
    return "\n".join(rules)


def _clash(first: Plan, second: Plan, path: str) -> bool:
    """Whether an edit of ``first`` overlaps one of ``second`` in ``path``,
    other than by lying inside a span ``second`` cuts whole (a deleted test
    takes whatever else was to change inside it)."""
    cuts = second.cuts.get(path, [])
    for start, end in first.spans(path):
        for other_start, other_end in second.spans(path):
            if start < other_end and other_start < end:
                if (other_start, other_end) in cuts and other_start <= start and end <= other_end:
                    continue
                if (start, end) in first.cuts.get(path, []) and start <= other_start and other_end <= end:
                    continue
                return True
    return False


def _overlaps(spans: list[tuple[int, int]]) -> bool:
    ordered = sorted(spans)
    return any(b[0] < a[1] for a, b in zip(ordered, ordered[1:]))


def _inside(span: tuple[int, int], cuts: list[tuple[int, int]]) -> bool:
    return any(s <= span[0] and span[1] <= e for s, e in cuts)


def remove(
    summaries,
    repo_dir: str,
    rewrite: Callable,
    engine: Callable[[list[str], str], object],
) -> tuple[list, tuple[tuple[str, str, str], ...], tuple[tuple[str, str, str], ...]]:
    """Plan and apply every removal; returns the summaries, the ``bindings``
    rows and the test rows. Never refuses the flag: a failure is reported
    and leaves every file as it was."""
    found = candidates(summaries)
    if not found:
        return summaries, (), ()
    rows: list[tuple[str, str, str]] = []
    plans: list[Plan] = []
    checkout = _Checkout(repo_dir)
    seen: set[str] = set()
    try:
        if _escaped(repo_dir, checkout):
            raise Refused("a C# identifier is spelled with a Unicode escape")
    except Refused as refusal:
        for candidate in found:
            rows.append((os.path.relpath(candidate.path, repo_dir), KEPT, f"{candidate.callee}: {refusal}"))
        return summaries, tuple(rows), ()
    from flag_cleanup import cross_file_csharp as xcs

    index = xcs.csharp_index(repo_dir)
    for candidate in found:
        rel = os.path.relpath(candidate.path, repo_dir)
        label = f"{candidate.callee}({candidate.slot.lstrip('#')})"
        if not any(
            candidate.callee in info.members or info.last == candidate.callee
            for infos in index.by_last.values()
            for info in infos
        ) and not index.spelled_where_unparsed(candidate.callee):
            # No checkout type declares it: a library's method (a mock's
            # `Returns(false)`), not a parameter this run could remove.
            continue
        try:
            member, _ = _resolve(checkout, candidate)
            label = member.label
            if label in seen:
                continue
            seen.add(label)
            plan = _plan_member(checkout, member, candidate.literal)
        except Refused as refusal:
            label = refusal.label or label
            logger.info("keeping %s: %s", label, refusal)
            rows.append((rel, KEPT, f"{label}: {refusal}"))
            continue
        except Exception as exc:  # noqa: BLE001 - a surprise keeps the parameter
            logger.warning("keeping %s: %s: %s", label, type(exc).__name__, exc)
            rows.append((rel, KEPT, f"{label}: could not be checked ({type(exc).__name__})"))
            continue
        clash = any(_clash(other, plan, path) or _clash(plan, other, path) for other in plans for path in other.paths())
        if clash:
            rows.append((rel, KEPT, f"{label}: its edits overlap another removal's"))
            continue
        plans.append(plan)
    if not plans:
        return summaries, tuple(rows), ()
    applied, test_rows = _apply(plans, summaries, repo_dir, rewrite, engine)
    if applied is None:
        for plan in plans:
            path = plan.declarations[0][0]
            rows.append((os.path.relpath(path, repo_dir), KEPT, f"{plan.label}: the rewrite did not hold"))
        return summaries, tuple(rows), ()
    for plan in plans:
        path = plan.declarations[0][0]
        rows.append((os.path.relpath(path, repo_dir), REMOVED, f"{plan.label} = {plan.kept}"))
    return applied, tuple(rows), test_rows


def _apply(plans: list[Plan], summaries, repo_dir: str, rewrite, engine):
    from flag_cleanup import mock_stubs

    paths = sorted({p for plan in plans for p in (*plan.marks, *plan.cuts, *plan.reads)})
    before = {path: Path(path).read_bytes() for path in paths}
    sentinel = choose_sentinel(before.values())
    if sentinel is None:
        return None, ()
    marked: dict[str, bytes] = {}
    for path in paths:
        data = before[path]
        cuts = [c for plan in plans for c in plan.cuts.get(path, ())]
        cuts = sorted(set(cuts))
        if _overlaps(cuts):
            # A doc tag never sits in a test; two plans deleting one test
            # name it once.
            merged: list[tuple[int, int]] = []
            for start, end in cuts:
                if merged and start < merged[-1][1]:
                    merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
                else:
                    merged.append((start, end))
            cuts = merged
        edits: list[tuple[int, int, bytes]] = [(s, e, b"") for s, e in cuts]
        spans: list[tuple[int, int, str]] = []
        for plan in plans:
            for start, end, form in plan.marks.get(path, ()):
                if not _inside((start, end), cuts):
                    spans.append((start, end, form))
            for start, end in plan.reads.get(path, ()):
                if not _inside((start, end), cuts):
                    edits.append((start, end, f"{sentinel}_{plan.kept}()".encode()))
        spans = sorted(set(spans))
        try:
            # The marks and every other edit are one set of non-overlapping
            # replacements over the original bytes.
            replacements = [(s, e, CSHARP_FORMS[f].format(sentinel).encode("ascii")) for s, e, f in spans] + edits
            replacements = sorted(set(replacements))
            for (s1, e1, _), (s2, e2, _) in zip(replacements, replacements[1:]):
                if s2 < e1:
                    raise ValueError(f"overlapping edits in {path}: {s1}-{e1} and {s2}-{e2}")
            out = data
            for start, end, text in reversed(replacements):
                out = out[:start] + text + out[end:]
        except ValueError as exc:
            logger.warning("constant parameters kept: %s", exc)
            return None, ()
        marked[path] = out
    git_ops.before_writing(paths)
    rules = render_rules("csharp", [], sentinel) + "\n" + render_read_rules(sentinel)
    try:
        for path in paths:
            Path(path).write_bytes(marked[path])
        engine(paths, rules)
        results: dict[str, bytes] = {}
        for path in paths:
            out = tidy(marked[path], Path(path).read_bytes())
            if b"\r" in out:
                bom = out.startswith(b"\xef\xbb\xbf")
                fixed = syntax.collapse_introduced_carriage_returns(
                    marked[path].decode("utf-8").removeprefix("\ufeff"),
                    out.decode("utf-8").removeprefix("\ufeff"),
                    "csharp",
                ).encode("utf-8")
                out = (b"\xef\xbb\xbf" if bom else b"") + fixed
            out = tidy_lines(marked[path], out)
            results[path] = out
        failure = _postcondition(plans, before, results, sentinel)
    except Exception as exc:  # noqa: BLE001 - put every byte back
        failure = f"{type(exc).__name__}: {exc}"
    if failure is not None:
        logger.warning("constant parameters kept: %s", failure)
        for path in paths:
            Path(path).write_bytes(before[path])
        return None, ()
    for path in paths:
        Path(path).write_bytes(results[path])
    by_path = {str(Path(s.path).resolve()): i for i, s in enumerate(summaries)}
    summaries = list(summaries)
    for path in paths:
        text = results[path].decode("utf-8")
        if path in by_path:
            index = by_path[path]
            summaries[index] = rewrite(summaries[index].path, summaries[index].original_content, text)
        else:
            summaries.append(rewrite(path, before[path].decode("utf-8"), text))
    test_rows = tuple(
        (os.path.relpath(path, repo_dir), mock_stubs.TEST, name)
        for plan in plans
        for path, names in plan.tests.items()
        for name in names
    )
    return summaries, tuple(dict.fromkeys(test_rows))


def _errors(data: bytes) -> int:
    root = syntax._parse(data.decode("utf-8", "replace").removeprefix("\ufeff"), "csharp")
    return sum(1 for n in _walk(root) if n.type == "ERROR" or n.is_missing)


def _postcondition(plans, before, results, sentinel) -> str | None:
    for path, out in results.items():
        if sentinel.encode() in out:
            return f"{path}: a marked span survived"
        if _errors(out) > _errors(before[path]):
            return f"{path}: parses worse"
        # No argument count is compared: the cascade the literals start may
        # fold away calls of its own (`!false || x.M(y)`). Every marked
        # argument is deleted by its sentinel's identity, and none survived.
    for plan in plans:
        for path, owner, member, name in plan.declarations:
            root = syntax._parse(results[path].decode("utf-8").removeprefix("\ufeff"), "csharp")
            for node in _walk(root):
                if node.type not in _TYPE_DECLS or _name(node) != owner:
                    continue
                body = node.child_by_field_name("body")
                declared = [node] if member == owner else [
                    m for m in (body.named_children if body is not None else ()) if _name(m) == member
                ]
                if any(_name(p) == name for d in declared for p in _parameter_nodes(d)):
                    return f"{path}: {owner} still declares {name}"
    return None
