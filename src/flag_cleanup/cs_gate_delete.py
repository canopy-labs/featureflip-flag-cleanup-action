"""A C# attribute gate on a flag that stays off: the gated code is deleted.

::

    [RequireFeature(FeatureFlagKeys.Checkout)]
    [HttpGet("checkout/redirect")]
    public async Task<R> RedirectAsync(Guid id) { ... }

Served ``false``, the gate never opens, so the action (or, with the attribute
on the class, the whole controller) can never run. :mod:`csharp_gates` keeps
the attribute when the flag stays on; here it is the code under it that goes.

The proof is closed: a whitelist of shapes, and the first thing outside it
refuses the flag by name. Nothing is deleted on a guess.

**Where the attribute may stand.** On a method of a plain class (an action),
or on a plain controller class. A class must not be ``partial``, ``abstract``,
``static`` or generic, must derive from nothing but ``Controller`` or
``ControllerBase``, and must declare no nested type. Anything else (a property,
a parameter, a record, a base controller) refuses.

**An action** is deleted with its attributes, its doc comment and the comments
touching it. A private method, with no attribute of its own, goes with it when
every use of its name in the class is in a member that goes (a fixed point); a
private field, property or constructor parameter left unread is only reported.
The action must not be ``virtual``, ``override`` or ``abstract``, must be the
only member of its name, and its name must be spelled nowhere else but in
tests this pass deletes (a call, a ``nameof``, a string, a ``cref``); the
route name of an action that has one likewise.

**A controller** is deleted whole, and so is its file, which must declare
nothing else. Its name must be spelled nowhere else but in tests this pass
deletes, a registration naming only it (``services.AddScoped<C>();``) and
comments. Other types only the controller used are NOT deleted: they are
reported as now unused.

**A test** is deleted only when its subject is the deleted code, which is a
whitelist:

* a test method (``[Fact]``, ``[Theory]``, ...) taking a ``SutProvider<C>``,
  whose every use of ``.Sut`` is a call of the deleted action (any member of
  ``C`` for a deleted controller), and which names ``C`` nowhere else;
* a test method whose every HTTP call (``GetAsync``, ``PostAsJsonAsync`` ...)
  has a string literal for its route, each the route of the deleted action
  (of ``C``), at least one, and which mentions no other ``C`` member;
* a test of the gate attribute itself that :mod:`cs_gate_tests` recognises.

A test class left with no test goes whole, when everything else in it is
private (a constructor, fields, helpers, ``InitializeAsync``/``DisposeAsync``)
and nothing else spells its name. Every other place that spells the deleted
type, the deleted action or one of their routes refuses the flag: a
string literal naming a route is a mention whatever calls it.
"""

from __future__ import annotations

import os
import re
import stat
from bisect import bisect_left
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

from tree_sitter import Node

from flag_cleanup import csharp_gates, mock_stubs, source_index, syntax

#: Row kinds, for the pull request.
ACTION = "gated action"
CONTROLLER = "gated controller"
TEST = "gated test"
REGISTRATION = "gated registration"
PRIVATE = "gated private member"
UNUSED = "gated unused"
STUB = "gated stub"

_TYPES = (
    "class_declaration", "struct_declaration", "interface_declaration", "enum_declaration",
    "record_declaration", "record_struct_declaration", "delegate_declaration",
)
_BASES = frozenset({"Controller", "ControllerBase"})
_MARKERS = mock_stubs._TEST_MARKERS | mock_stubs._PARAMETERISED_MARKERS | frozenset({"SkippableFact", "SkippableTheory"})
_HTTP_CALL = re.compile(
    r"(?:Get|Post|Put|Delete|Patch|Send)Async|(?:Get|Post|Put|Patch|Delete)(?:AsJson|FromJson)Async|Get(?:String|ByteArray|Stream)Async"
)
_HTTP_ATTRIBUTES = frozenset({"HttpGet", "HttpPost", "HttpPut", "HttpDelete", "HttpPatch", "HttpHead", "HttpOptions", "Route"})
#: Members every controller inherits from ``ControllerBase``: a test sets
#: them up, and they are no action.
_CONTEXT = frozenset({"Url", "ControllerContext", "HttpContext", "TempData", "ModelState", "User", "Request", "Response"})
_SUT_MEMBERS = frozenset({"GetDependency", "Create", "SetDependency", "Sut"})
_REGISTRATION = re.compile(r"Add(?:Scoped|Transient|Singleton)")
_STRING_NODES = ("string_literal", "verbatim_string_literal", "raw_string_literal", "interpolated_string_expression")

#: The EF Core model-building methods that take a navigation or entity type by
#: name, as the model snapshot and each migration's designer file spell them.
_EF_NAVIGATION = ("HasOne", "HasMany", "WithOne", "WithMany", "Navigation")
#: One of them declared by the checkout itself (a type or a modifier before the
#: name, which no call has), so a call of that name may not be EF's.
_OWN_EF_NAME = re.compile(
    r"(?:\w|\?|\]|(?<!=)>)\s+(?:I[A-Z]\w*(?:<[^<>()]*>)?\.)?(?:" + "|".join(_EF_NAVIGATION) + r")\s*(?:<[^<>()]*>)?\s*\("
)


class Refused(Exception):
    """The proof does not hold: ``path`` says where, ``reason`` why."""

    def __init__(self, path: str, reason: str) -> None:
        super().__init__(reason)
        self.path = path
        self.reason = reason


@dataclass(frozen=True)
class LateKeyCheck:
    """What a plan left to be proven on the run's final files: that nothing
    reads or spells the key, so that the fixture stubs it deleted answered no
    read that is left. The reads that stood when the plan was made are folded
    by later passes. See :func:`late_key_check`."""

    repo_dir: str
    #: The test file whose stub was deleted on this condition.
    path: str
    flag_key: str
    key_texts: frozenset[str]
    reads: frozenset[str]


@dataclass
class Plan:
    """What the removal deletes, each file as spans of its original text."""

    #: Files deleted whole.
    files: set[str] = field(default_factory=set)
    #: path -> byte spans cut from the original text.
    spans: dict[str, list[tuple[int, int]]] = field(default_factory=dict)
    #: path -> ``(kind, text)`` rows for the pull request.
    rows: dict[str, list[tuple[str, str]]] = field(default_factory=dict)
    #: The original text of every file the plan reads, by path.
    originals: dict[str, str] = field(default_factory=dict)
    #: ``(path, line, endpoint)`` of each call of a deleted endpoint in a test.
    callers: list[tuple[str, int, str]] = field(default_factory=list)
    #: The same for its address, where no call with it is seen.
    spelled: list[tuple[str, int, str]] = field(default_factory=list)
    #: The same for a call or an address that only may be that endpoint's.
    maybe: list[tuple[str, int, str]] = field(default_factory=list)
    #: What is left to prove once every pass has run, or ``None``.
    late: LateKeyCheck | None = None

    def row(self, path: str, kind: str, text: str) -> None:
        if (kind, text) not in self.rows.setdefault(path, []):
            self.rows[path].append((kind, text))

    def cut(self, path: str, span: tuple[int, int]) -> None:
        self.spans.setdefault(path, []).append(span)

    def deleted_files(self) -> list[str]:
        return sorted(self.files)

    def edited(self) -> dict[str, str]:
        """path -> text with the spans cut, for the files not deleted whole."""
        out: dict[str, str] = {}
        for path, spans in self.spans.items():
            if path in self.files:
                continue
            out[path] = _cut(self.originals[path].encode("utf-8"), spans).decode("utf-8")
        return out


def _merged(spans: Iterable[tuple[int, int]]) -> list[tuple[int, int]]:
    out: list[tuple[int, int]] = []
    for start, end in sorted(set(spans)):
        if out and start < out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], end))
        else:
            out.append((start, end))
    return out


def _cut(data: bytes, spans: Iterable[tuple[int, int]]) -> bytes:
    for start, end in reversed(_merged(spans)):
        data = data[:start] + data[end:]
    return data


# ---------------------------------------------------------------------------
# Text helpers


def _text(node: Node | None) -> str:
    return node.text.decode("utf-8", "replace") if node is not None and node.text is not None else ""


def _walk(node: Node):
    stack = [node]
    while stack:
        current = stack.pop()
        yield current
        stack.extend(reversed(current.children))


def _name(node: Node) -> str:
    return _text(node.child_by_field_name("name"))


def _word(name: str) -> re.Pattern[str]:
    return re.compile(rf"(?<![\w@]){re.escape(name)}(?!\w)")


def _modifiers(node: Node) -> set[str]:
    return {_text(c) for c in node.children if c.type == "modifier"}


def _attributes(node: Node) -> list[Node]:
    return [a for lst in node.children if lst.type == "attribute_list" for a in lst.named_children if a.type == "attribute"]


def _attribute_name(attribute: Node) -> str:
    spelled = _text(attribute.child_by_field_name("name") or (attribute.named_children[0] if attribute.named_children else None))
    spelled = re.split(r"\.", spelled.split("<")[0])[-1]
    return spelled[: -len("Attribute")] if spelled.endswith("Attribute") and spelled != "Attribute" else spelled


def _is_test(method: Node) -> bool:
    return method.type == "method_declaration" and any(_attribute_name(a) in _MARKERS for a in _attributes(method))


def _enclosing(node: Node, kinds: Iterable[str]) -> Node | None:
    kinds = tuple(kinds)
    current = node.parent
    while current is not None:
        if current.type in kinds:
            return current
        current = current.parent
    return None


def _outermost(node: Node) -> Node | None:
    found = None
    current: Node | None = node
    while current is not None:
        if current.type in _TYPES:
            found = current
        current = current.parent
    return found


def _line(node: Node) -> int:
    return node.start_point[0] + 1


def _in(node: Node, container: Node) -> bool:
    return container.start_byte <= node.start_byte and node.end_byte <= container.end_byte


# ---------------------------------------------------------------------------
# Routes


def _alone(root: Node, cls: Node) -> bool:
    """Whether ``cls`` is all its file declares: plain ``using``s, its
    namespace and comments beside it. A ``global using``, an assembly or module
    attribute, an extern alias, a directive or another member stay in the file."""
    def plain(node: Node, container: Node) -> bool:
        for child in container.named_children:
            if child.id == cls.id or child.type == "comment":
                continue
            if child.type == "using_directive":
                if any(c.type == "global" or _text(c) == "global" for c in child.children):
                    return False
                continue
            if child.type in ("identifier", "qualified_name"):
                continue
            if child.type in ("file_scoped_namespace_declaration", "namespace_declaration"):
                body = child.child_by_field_name("body")
                if not plain(child, body if body is not None else child):
                    return False
                continue
            if child.type == "declaration_list":
                if not plain(child, child):
                    return False
                continue
            return False
        return True

    return plain(root, root)


def _normal(path: str) -> str:
    path = path.split("?", 1)[0].strip().lstrip("~").strip("/").lower()
    return re.sub(r"\{[^}]*\}", "{}", path)


def _literal(node: Node) -> str | None:
    """A string literal's text with every interpolation a ``{}`` hole, or ``None``."""
    if node.type == "string_literal":
        return "".join(_text(c) for c in node.children if c.type == "string_literal_content") if node.child_count > 2 else ""
    if node.type == "interpolated_string_expression":
        parts = []
        for child in node.children:
            if child.type == "interpolation":
                parts.append("{}")
            elif child.type in ("interpolated_string_text", "string_content", "string_literal_content", "escape_sequence"):
                parts.append(_text(child).replace("{{", "{").replace("}}", "}"))
        return "".join(parts)
    if node.type == "verbatim_string_literal":
        return _text(node)[2:-1]
    return None


def _first_string(node: Node) -> str | None:
    """The text of a string literal ``node`` is, or ``None``."""
    return _literal(node) if node.type in _STRING_NODES else None


def _routes_match(a: str, b: str) -> bool:
    """Whether two normalised routes may name the same path: holes match anything."""
    left, right = a.split("/"), b.split("/")
    if len(left) != len(right):
        return False
    for x, y in zip(left, right):
        if x == y or "{}" in x or "{}" in y or "[" in x or "[" in y or "*" in x or "*" in y:
            continue
        return False
    return True


def _template(attribute: Node) -> str | None:
    """The template an ``[Http*]``/``[Route]`` attribute spells: ``""`` when it
    has none, ``None`` when its first positional argument is anything but a
    plain string literal (a constant, an interpolation, a concatenation)."""
    arguments = next((c for c in attribute.named_children if c.type == "attribute_argument_list"), None)
    if arguments is None:
        return ""
    for argument in arguments.named_children:
        if any(c.type in ("name_equals", "name_colon") for c in argument.children):
            continue
        value = argument.named_children[-1] if argument.named_children else None
        if value is None:
            return None
        if value.type in ("string_literal", "verbatim_string_literal"):
            return _first_string(value)
        return None
    return ""


def _controller_prefix(cls: Node) -> str | None:
    """The class's ``[Route]`` prefix, ``""`` for none, ``None`` when it is not a literal."""
    for attribute in _attributes(cls):
        if _attribute_name(attribute) == "Route":
            value = _template(attribute)
            return None if value is None else value.replace("[controller]", _name(cls).removesuffix("Controller"))
    return ""


def _action_routes(method: Node, prefix: str | None) -> list[tuple[str, str]]:
    """``(verb, normalised route)`` of each ``[Http*]`` attribute of ``method``."""
    found = []
    for attribute in _attributes(method):
        verb = _attribute_name(attribute)
        if not verb.startswith("Http"):
            continue
        template = _template(attribute)
        if template is None or (prefix is None and not template.startswith(("/", "~/"))):
            found.append((verb[4:].lower(), "**"))  # not a literal: any path may reach it
            continue
        rooted = template.startswith("/") or template.startswith("~/")
        full = template if rooted else f"{prefix}/{template}" if prefix and template else (prefix or template)
        found.append((verb[4:].lower(), _normal(full)))
    return found


def _routes_written_out(cls: Node, method: Node | None) -> bool:
    """Whether the routes of the gated code are plain text: one ``[Route]`` on
    the class without a token, none on an action, no token in an ``[Http*]``
    template."""
    class_routes = [a for a in _attributes(cls) if _attribute_name(a) == "Route"]
    if any(_template(a) is None for a in class_routes):
        return False
    if len(class_routes) > 1 or any("[" in _text(a).replace("[controller]", "") for a in class_routes):
        return False
    body = cls.child_by_field_name("body")
    members = [method] if method is not None else [m for m in (body.named_children if body is not None else []) if m.type == "method_declaration"]
    for member in members:
        for attribute in _attributes(member):
            name = _attribute_name(attribute)
            if name == "Route" or (name.startswith("Http") and ("[" in _text(attribute).replace("[controller]", "") or "*" in _text(attribute))):
                return False
    return True


def _route_name(method: Node) -> str | None:
    for attribute in _attributes(method):
        if _attribute_name(attribute).startswith("Http"):
            for node in _walk(attribute):
                if node.type == "attribute_argument" and _text(node).replace(" ", "").startswith("Name="):
                    literal = next((c for c in node.named_children if c.type in _STRING_NODES), None)
                    if literal is not None:
                        return _first_string(literal)
    return None


# ---------------------------------------------------------------------------
# The checkout


class _Checkout:
    def __init__(self, repo_dir: str) -> None:
        self.repo_dir = repo_dir
        self.paths: list[str] = []
        self.text: dict[str, str] = {}
        for file in source_index.files(repo_dir, (".cs",), with_ignored=True):
            path = str(file.path)
            try:
                self.text[path] = Path(path).read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                raise Refused(path, "it cannot be read as UTF-8, so what it names is unknown") from exc
            self.paths.append(path)
        self._trees: dict[str, Node] = {}

    def tree(self, path: str) -> Node:
        root = self._trees.get(path)
        if root is None:
            root = self._trees[path] = syntax._parse(self.text[path], "csharp")
            if root.has_error:
                raise Refused(path, "it does not parse, so what it names is unknown")
        return root

    def type_names(self) -> frozenset[str]:
        found = getattr(self, "_type_names", None)
        if found is None:
            names: set[str] = set()
            for path in self.paths:
                for match in re.finditer(r"\b(?:class|struct|interface|enum|record)\s+(\w+)", self.text[path]):
                    names.add(match.group(1))
            found = self._type_names = frozenset(names)
        return found

    def mentioning(self, pattern: re.Pattern[str]) -> list[str]:
        return [p for p in self.paths if pattern.search(self.text[p])]


def _other_text_mentions(repo_dir: str, name: str, keep: set[str]) -> str | None:
    """A file that is not C# source and not prose, and spells ``name``."""
    from flag_cleanup import csharp_residue

    pattern = re.compile(rf"(?<![\w@]){re.escape(name)}(?!\w)".encode())
    for path in csharp_residue._text_files(repo_dir):
        if str(path) in keep or path.suffix in (".cs", ".md", ".txt", ".mdx", ".lock", ".svg"):
            continue
        try:
            data = path.read_bytes()
        except OSError:
            continue
        if len(data) > 5_000_000 or b"\0" in data[:4096]:
            continue
        if pattern.search(data):
            return str(path)
    return None


# ---------------------------------------------------------------------------
# One site


@dataclass
class _Site:
    path: str
    cls: Node
    method: Node | None  # None: the whole controller
    cls_name: str
    routes: list[tuple[str, str]]
    deleted_members: set[str] = field(default_factory=set)
    #: Whether every route of the site is fully written out: no token, no
    #: ``[Route]`` on an action, one ``[Route]`` on the class. Otherwise a
    #: route never proves a test hit it.
    route_ok: bool = True
    #: Where the actions of the same class start that are deleted with it.
    going: frozenset[int] = frozenset()

    @property
    def action(self) -> str | None:
        return _name(self.method) if self.method is not None else None


_MVC_BASE = re.compile(r"(?:Microsoft\.AspNetCore\.Mvc\.)?(?:Controller|ControllerBase)")
_SHADOW = re.compile(
    r"\b(?:class|struct|interface|record|enum|delegate)\s+(?:Controller|ControllerBase)\b"
    r"|\busing\s+(?:static\s+)?(?:Controller|ControllerBase)\s*="
)


def _mvc_base_shadowed(ck: _Checkout, path: str, where: str, written: str) -> None:
    """``Controller``/``ControllerBase`` mean the MVC types only while the
    checkout neither declares nor aliases a type of either name."""
    for other in ck.paths:
        if _SHADOW.search(ck.text[other]):
            raise Refused(other, f"{where}: the checkout declares or aliases a type named Controller or ControllerBase, so the base {written} may not be the MVC one")


def _bases_closed(ck: _Checkout, path: str, where: str, cls: Node, action: str) -> None:
    """Refuse unless every base of the controller, and of each base class to the
    root, is ``Controller``/``ControllerBase`` or a plain class the checkout
    declares exactly once (not partial, not generic) with no member named like
    the action. An interface (the action may implement it, silently or loudly),
    an unresolved or generic base or a name declared twice refuses. Also refuses
    when any interface of the checkout declares a member of the action's name."""
    seen: set[str] = set()

    def walk(node: Node, owner: str) -> None:
        base = next((c for c in node.children if c.type == "base_list"), None)
        for entry in (base.named_children if base is not None else []):
            written = "".join(_text(entry).split())
            if _MVC_BASE.fullmatch(written):
                _mvc_base_shadowed(ck, path, where, written)
                continue
            if "<" in written:
                raise Refused(path, f"{where}: {owner} derives from the generic {written}, which this run does not follow")
            simple = written.split(".")[-1]
            if simple in seen:
                continue
            seen.add(simple)
            pattern = re.compile(rf"\b(?:class|struct|interface|record|enum|delegate)\s+{re.escape(simple)}\b")
            declaring = [p for p in ck.paths if pattern.search(ck.text[p])]
            count = sum(len(pattern.findall(ck.text[p])) for p in declaring)
            if count != 1:
                raise Refused(path, f"{where}: {owner} derives from {written}, which is not a type the checkout declares exactly once")
            try:
                tree = ck.tree(declaring[0])
            except Refused:
                raise Refused(path, f"{where}: {owner} derives from {written}, declared in a file that does not parse")
            found = [n for n in _walk(tree) if n.type in _TYPES and n.child_by_field_name("name") is not None and _text(n.child_by_field_name("name")) == simple]
            if len(found) != 1 or found[0].type != "class_declaration":
                raise Refused(path, f"{where}: {owner} derives from {written}, which is not a plain class")
            declaration = found[0]
            if "partial" in _modifiers(declaration) or declaration.child_by_field_name("type_parameters") is not None:
                raise Refused(path, f"{where}: {owner} derives from {written}, which is partial or generic")
            body = declaration.child_by_field_name("body")
            if any(_member_named(m, action) for m in (body.named_children if body is not None else [])):
                raise Refused(path, f"{where}: {owner} derives from {written}, which declares a member named {action}")
            walk(declaration, written)

    walk(cls, _name(cls))
    word = _word(action)
    for other in ck.paths:
        text = ck.text[other]
        if "interface" not in text or not word.search(text):
            continue
        try:
            tree = ck.tree(other)
        except Refused:
            raise Refused(other, f"{where}: it does not parse and may declare an interface member named {action}")
        for n in _walk(tree):
            if n.type == "interface_declaration":
                body = n.child_by_field_name("body")
                if any(_member_named(m, action) for m in (body.named_children if body is not None else [])):
                    raise Refused(other, f"{where}: the interface {_name(n)} declares a member named {action}, which the action may implement")


def _member_named(member: Node, name: str) -> bool:
    named = member.child_by_field_name("name")
    if named is not None:
        return _text(named) == name
    return any(_text(v.named_children[0]) == name for v in _walk(member) if v.type == "variable_declarator" and v.named_children)


def _closed_names(ck: _Checkout, path: str, where: str, cls: Node, method: Node | None) -> None:
    """Refuse what could take over a call by another name route: a ``using``
    alias (also ``global using``) whose target spells the controller, and, for
    an action, an extension method of the action's name."""
    controller = _word(_name(cls))
    for other in ck.paths:
        text = ck.text[other]
        if "using" in text and controller.search(text):
            for n in _walk(ck.tree(other)):
                if n.type == "using_directive" and any(c.type in ("name_equals", "=") for c in n.children):
                    target = n.named_children[1:] if any(c.type == "=" for c in n.children) else [c for c in n.named_children if c.type != "name_equals"]
                    if any(controller.search(_text(t)) for t in target):
                        raise Refused(other, f"{where}: a using alias names {_name(cls)}, so a type written through it cannot be told from the controller")
    if method is not None:
        action = _word(_name(method))
        for other in ck.paths:
            text = ck.text[other]
            if not re.search(r"\bthis\s+[\w.<>?\[\]]+\s+\w+", text) or not action.search(text):
                continue
            for n in _walk(ck.tree(other)):
                if n.type == "method_declaration" and n.child_by_field_name("name") is not None and _text(n.child_by_field_name("name")) == _name(method):
                    parameters = n.child_by_field_name("parameters")
                    first = parameters.named_children[0] if parameters is not None and parameters.named_children else None
                    if first is not None and any(c.type == "modifier" and _text(c) == "this" for c in first.children):
                        raise Refused(other, f"{where}: an extension method {_name(method)} could take over a call of the action")


def _site(ck: _Checkout, path: str, attribute: Node) -> _Site:
    listed = attribute.parent
    target = listed.parent if listed is not None else None
    if target is None:
        raise Refused(path, "its attribute has no declaration")
    where = f"{path}:{_line(attribute)}"
    if target.type == "class_declaration":
        cls, method = target, None
    elif target.type == "method_declaration":
        cls = target.parent.parent if target.parent is not None and target.parent.type == "declaration_list" else None
        if cls is None or cls.type != "class_declaration":
            if target.parent is not None and target.parent.type.startswith("preproc"):
                raise Refused(path, f"the gated method at line {_line(target)} sits inside a conditional-compilation directive, so which code builds is not plain")
            raise Refused(path, f"the gated method at line {_line(target)} is not a member of a class")
        method = target
    else:
        raise Refused(path, f"the gate on line {_line(attribute)} decorates a {target.type.replace('_', ' ')}, which this run does not delete")
    mods = _modifiers(cls)
    if cls.parent is None or cls.parent.type not in ("compilation_unit", "namespace_declaration", "file_scoped_namespace_declaration", "declaration_list"):
        raise Refused(path, f"{where}: the class is not a plain type of its file")
    if cls.parent.type == "declaration_list" and cls.parent.parent is not None and cls.parent.parent.type in _TYPES:
        raise Refused(path, f"{where}: the controller is a nested type")
    if mods & {"partial", "abstract", "static"} or cls.child_by_field_name("type_parameters") is not None:
        raise Refused(path, f"{where}: {_name(cls)} is partial, abstract, static or generic, so other code may share it")
    base = next((c for c in cls.children if c.type == "base_list"), None)
    for entry in (base.named_children if base is not None else []):
        simple = re.split(r"\.", _text(entry))[-1]
        if method is None and simple not in _BASES:
            raise Refused(path, f"{where}: {_name(cls)} derives from {_text(entry)}, which this run does not follow")
        if method is None:
            _mvc_base_shadowed(ck, path, where, _text(entry))
    if method is not None:
        _bases_closed(ck, path, where, cls, _name(method))
    if method is not None and _name(method) in _CONTROLLER_MEMBERS:
        raise Refused(path, f"{where}: {_name(method)} is also a member of ControllerBase, so a call on a derived type could rebind to it when the action goes")
    _closed_names(ck, path, where, cls, method)
    subclass = re.compile(rf"\bclass\s+\w+\s*(?:<[^>]*>)?\s*:[^{{;]*(?<![\w@]){re.escape(_name(cls))}(?!\w)")
    for other in ck.paths:
        if subclass.search(ck.text[other]):
            try:
                tree = ck.tree(other)
            except Refused:
                raise Refused(other, f"{where}: it does not parse and may derive from {_name(cls)}")
            for n in _walk(tree):
                if n.type == "class_declaration" and not (other == path and n.start_byte == cls.start_byte):
                    base = next((c for c in n.children if c.type == "base_list"), None)
                    if any(re.split(r"\.", re.sub(r"<.*", "", _text(e)))[-1] == _name(cls) for e in (base.named_children if base is not None else [])):
                        raise Refused(other, f"{where}: {_name(n)} derives from {_name(cls)}, so a call on it may reach what this run deletes")
    prefix = _controller_prefix(cls)
    if method is None:
        body = cls.child_by_field_name("body")
        routes = []
        for member in (body.named_children if body is not None else []):
            if member.type == "method_declaration":
                routes += _action_routes(member, prefix)
        if any(c.type in _TYPES for c in _walk(cls) if c.id != cls.id):
            raise Refused(path, f"{where}: {_name(cls)} declares a nested type")
        types_in_file = [n for n in _walk(ck.tree(path)) if n.type in _TYPES]
        if len(types_in_file) != 1:
            raise Refused(path, f"{where}: its file declares other types than {_name(cls)}")
        if "#" in ck.text[path] and re.search(r"^\s*#\s*(?:if|region)", ck.text[path], re.M):
            raise Refused(path, f"{where}: its file holds a conditional-compilation or region directive, so which code the file builds is not plain")
        if any(r[1] == "" or r[1].startswith("{}") and "/" not in r[1] for r in routes):
            raise Refused(path, f"{where}: a route of {_name(cls)} is too broad to tell its tests from others")
    else:
        mods = _modifiers(method)
        if mods & {"virtual", "override", "abstract", "new", "extern", "static", "partial"}:
            raise Refused(path, f"{where}: {_name(method)} is {', '.join(sorted(mods & {'virtual','override','abstract','new','extern','static','partial'}))}")
        siblings = [m for m in cls.child_by_field_name("body").named_children if m.type == "method_declaration" and _name(m) == _name(method)]
        if len(siblings) != 1:
            raise Refused(path, f"{where}: {_name(method)} is overloaded")
        routes = _action_routes(method, prefix)
    if not routes:
        raise Refused(path, f"{where}: it has no HTTP route this run can read, so its callers cannot be found")
    site = _Site(path, cls, method, _name(cls), routes)
    site.route_ok = _routes_written_out(cls, method) and not any("*" in r for _, r in routes)
    if not site.route_ok:
        raise Refused(path, f"{where}: a route of {_name(cls)} is built from a token, a `[Route]` on an action or several `[Route]`s, so the requests that reach it cannot be told from others")
    return site


# ---------------------------------------------------------------------------
# Tests


def _route_literals(node: Node) -> list[tuple[Node, str]]:
    return [(n, _first_string(n) or "") for n in _walk(node) if n.type in _STRING_NODES and not _inside_string(n)]


def _inside_string(node: Node) -> bool:
    parent = node.parent
    while parent is not None:
        if parent.type in _STRING_NODES:
            return True
        parent = parent.parent
    return False


_THIS_MACHINE = re.compile(r"\s*https?://(?:localhost|127\.0\.0\.1|\[::1\])(?::[^/?]*)?(?=[/?]|$)", re.I)


def _with_port(node: Node) -> bool:
    """Whether the address ``node`` names a port of this machine, where a mock
    server may listen."""
    host = _THIS_MACHINE.match(_first_string(node) or "")
    return host is not None and re.search(r":[^\]/]*$", host.group().split("//", 1)[1]) is not None


def _in_test(address: str) -> str:
    """``address`` in a test, without the host when that is this machine."""
    return _THIS_MACHINE.sub("", address, count=1)


def _matches_site(literal: str, site: _Site, verb: str | None = None) -> bool:
    shape = _normal(literal)
    if not shape or shape == "{}":
        return False
    return any(_routes_match(shape, route) and (verb is None or verb == v or not v) for v, route in site.routes)


def _http_calls(method: Node) -> list[tuple[Node, str | None]]:
    """Every HTTP-verb call in ``method`` with its first argument's string, or ``None``."""
    found = []
    for node in _walk(method):
        if node.type != "invocation_expression":
            continue
        function = node.child_by_field_name("function")
        callee = function.child_by_field_name("name") if function is not None and function.type == "member_access_expression" else None
        if callee is None or not _HTTP_CALL.fullmatch(_text(callee)):
            continue
        arguments = node.child_by_field_name("arguments")
        first = arguments.named_children[0] if arguments is not None and arguments.named_children else None
        value = first.named_children[0] if first is not None and first.named_children else None
        found.append((node, _first_string(value) if value is not None else None))
    return found


def _sut_parameter(method: Node, controller: str) -> str | None:
    parameters = method.child_by_field_name("parameters")
    for parameter in (parameters.named_children if parameters is not None else []):
        kind = parameter.child_by_field_name("type")
        if kind is not None and kind.type == "generic_name" and _text(kind.named_children[0]) == "SutProvider":
            args = [c for c in kind.named_children if c.type == "type_argument_list"]
            if args and [_text(a) for a in args[0].named_children] == [controller]:
                return _text(parameter.child_by_field_name("name"))
    return None


def _handed_to_dependency_helper(node: Node, method: Node, site: _Site) -> bool:
    """The provider is a plain argument of ``H(...)``, ``H`` a method of the
    same class declared once, and its parameter there is used only to reach
    dependencies (``GetDependency``/``SetDependency``): it never touches the
    controller, so the call it makes is not this site's."""
    argument = node.parent
    if argument is None or argument.type != "argument" or argument.child_by_field_name("name") is not None or any(c.type == "name_colon" for c in argument.children):
        return False
    arguments = argument.parent
    call = arguments.parent if arguments is not None else None
    if call is None or call.type != "invocation_expression":
        return False
    function = call.child_by_field_name("function")
    if function is None or function.type != "identifier":
        return False
    position = [a.id for a in arguments.named_children].index(argument.id)
    cls = _enclosing(method, _TYPES)
    body = cls.child_by_field_name("body") if cls is not None else None
    helpers = [m for m in (body.named_children if body is not None else []) if m.type == "method_declaration" and _name(m) == _text(function)]
    if len(helpers) != 1 or helpers[0].id == method.id:
        return False
    parameters = helpers[0].child_by_field_name("parameters")
    declared = parameters.named_children if parameters is not None else []
    if position >= len(declared):
        return False
    parameter = declared[position]
    if _sut_parameter_of(parameter) != site.cls_name:
        return False
    name = _text(parameter.child_by_field_name("name"))
    scope = helpers[0].child_by_field_name("body")
    if scope is None:
        return False
    for use in _walk(scope):
        if use.type == "identifier" and _text(use) == name:
            parent = use.parent
            if not (parent is not None and parent.type == "member_access_expression" and parent.child_by_field_name("expression") is not None
                    and parent.child_by_field_name("expression").id == use.id
                    and _text(parent.child_by_field_name("name")).split("<")[0] in ("GetDependency", "SetDependency")):
                return False
    return True


def _sut_parameter_of(parameter: Node) -> str | None:
    kind = parameter.child_by_field_name("type")
    if kind is not None and kind.type == "generic_name" and _text(kind.named_children[0]) == "SutProvider":
        args = [c for c in kind.named_children if c.type == "type_argument_list"]
        if args and len(args[0].named_children) == 1:
            return _text(args[0].named_children[0])
    return None


def _unit_subject(method: Node, site: _Site) -> bool | None:
    """Whether ``method`` is a unit test of the site's code only. ``None``: it
    is not shaped like one."""
    param = _sut_parameter(method, site.cls_name)
    if param is None:
        return None
    body = method.child_by_field_name("body")
    if body is None:
        return False
    controller = re.compile(rf"(?<![\w@]){re.escape(site.cls_name)}(?!\w)")
    mentions = [n for n in _walk(method) if n.type == "identifier" and controller.fullmatch(_text(n))]
    if any(not (n.parent is not None and n.parent.type == "type_argument_list" and _in(n, method.child_by_field_name("parameters"))) for n in mentions):
        return False
    called = 0
    for node in _walk(body):
        if node.type == "identifier" and _text(node) == param:
            parent = node.parent
            if parent is not None and parent.type == "member_access_expression" and parent.child_by_field_name("expression") is not None and parent.child_by_field_name("expression").id == node.id:
                member = _text(parent.child_by_field_name("name")).split("<")[0]
                if member == "Sut":
                    grand = parent.parent
                    if not (grand is not None and grand.type == "member_access_expression" and grand.child_by_field_name("expression").id == parent.id):
                        return False
                    called_name = _text(grand.child_by_field_name("name"))
                    if called_name in _CONTEXT:
                        continue
                    if site.action is not None and called_name != site.action:
                        return False
                    called += 1
                elif member not in _SUT_MEMBERS:
                    return False
                continue
            if _handed_to_dependency_helper(node, method, site):
                continue
            return False  # the provider handed on, or kept: a use this proof cannot follow
    return called > 0


def _verb(call: Node) -> str | None:
    function = call.child_by_field_name("function")
    callee = _text(function.child_by_field_name("name")) if function is not None and function.type == "member_access_expression" else ""
    found = re.match(r"(Get|Post|Put|Delete|Patch)", callee)
    return found.group(1).lower() if found else None


def _http_tests(ck: _Checkout, plan: Plan, site: _Site) -> None:
    """Collect the calls of a test that may reach the deleted endpoint over HTTP
    (:func:`_refuse_callers` refuses for them). Which
    request a test's call makes cannot be proven from its text, so an
    HTTP-verb call on an ``HttpClient``, ``WebApplicationFactory`` or
    ``TestServer`` client in a test file counts when its address is a literal
    that could be a route of the site, or is built at run time in a file whose
    string literals spell every literal segment of one of the site's routes.
    Calls this plan cuts do not count."""
    for path in ck.paths:
        text = ck.text[path]
        if not _HTTP_CALL_TEXT.search(text) or not _is_test_file(ck, path):
            continue
        spans = _merged(plan.spans.get(path, []))
        for node, value in _http_calls(ck.tree(path)):
            value = _in_test(value) if value is not None else None
            if any(s0 <= node.start_byte and node.end_byte <= e0 for s0, e0 in spans) or path in plan.files:
                continue
            if not _http_receiver(node) or not _hosts_a_server(ck.tree(path), text):
                continue
            if value is not None and not value.startswith("{}"):
                if not _matches_site(value, site) or _kept_action_answers(site, _verb(node)):
                    continue
            elif not _spells_route_words(ck.tree(path), site):
                continue  # an address built at run time, in a file that spells no route of the site
            if any(p == path and node.start_point[0] < line <= node.end_point[0] + 1 for p, line, _ in (*plan.callers, *plan.spelled, *plan.maybe)):
                continue  # named by its address
            plan.maybe.append((path, _line(node), _label(site)))


def _is_endpoint(method: Node) -> bool:
    """Whether MVC takes ``method`` of a controller for an action: public, not
    static, not generic and not marked ``[NonAction]``."""
    return (
        "public" in _modifiers(method) and "static" not in _modifiers(method)
        and not any(c.type == "type_parameter_list" for c in method.children)
        and not any(_attribute_name(a) == "NonAction" for a in _attributes(method))
    )


def _kept_action_answers(site: _Site, verb: str | None) -> bool:
    """Whether a call with ``verb`` at the site's address is none of its
    business: it answers other verbs only, and an action of its class that
    stays has the same template for this one. Without such an action the
    answer changes from 405 to 404 with the removal."""
    if verb is None or site.method is None or verb in {v for v, _ in site.routes}:
        return False

    def templates(method: Node) -> set[tuple[str, str | None]]:
        return {(_attribute_name(a)[4:].lower(), _template(a)) for a in _attributes(method) if _attribute_name(a).startswith("Http")}

    kept = {
        found for m in site.cls.child_by_field_name("body").named_children
        if m.type == "method_declaration" and m.start_byte not in site.going and _is_endpoint(m) for found in templates(m)
    }
    return all(template is not None and (verb, template) in kept for _verb, template in templates(site.method))


def _label(site: _Site) -> str:
    return site.cls_name if site.method is None else f"{site.cls_name}.{site.action}"


def _is_address_of(ck: _Checkout, node: Node, site: _Site) -> bool:
    """Whether the string ``node`` is a route of the site segment for segment,
    with a value known only at run time where the route has a parameter. A
    written-out or constant one (``/orders/summary`` for ``/orders/{id}``) may
    be another endpoint's."""
    given = _normal(_in_test(_first_string(node) or ""))
    return (
        any(route == given and not re.search(r"[*\[]", route) for _verb, route in site.routes)
        and all(_run_time(_filled_with(c)) for c in node.children if c.type == "interpolation")
    )


def _filled_with(interpolation: Node) -> Node | None:
    return next((c for c in interpolation.named_children if c.type != "interpolation_brace"), None)


def _run_time(value: Node | None) -> bool:
    """Whether ``value`` is plainly no constant: a call, or a variable or a
    member of one, by the case of its name, that is given no literal."""
    if value is None:
        return False
    if value.type == "invocation_expression":
        function = value.child_by_field_name("function")
        called = function.child_by_field_name("name") if function.type == "member_access_expression" else function
        if _text(called) == "nameof":
            return False
        return _run_time(function.child_by_field_name("expression")) if function.type == "member_access_expression" and _text(called).startswith("To") else True
    if value.type == "member_access_expression":
        owner = value.child_by_field_name("expression")
        return _text(owner) == "this" or _run_time(owner)
    if value.type != "identifier" or _text(value)[:1].isupper():
        return False
    declared = _declaration(_text(value), value)
    return declared is not None and not (declared.type == "variable_declarator" and declared.named_children[-1].type in _STRING_NODES)


def _called_with(node: Node) -> Node | None:
    """The HTTP-verb call whose first argument the address ``node`` is, also as
    ``new Uri(node)``."""
    while node.parent is not None and node.parent.type in ("argument", "argument_list", "object_creation_expression", "parenthesized_expression"):
        holder = node.parent
        if holder.type == "argument_list" and holder.named_children[0].id != node.id:
            return None
        if holder.type == "object_creation_expression" and _simple(_text(holder.child_by_field_name("type"))) != "Uri":
            return None
        node = holder
    call = node.parent
    if call is None or call.type != "invocation_expression" or node.type != "argument_list":
        return None
    function = call.child_by_field_name("function")
    callee = function.child_by_field_name("name") if function.type == "member_access_expression" else None
    return call if callee is not None and _HTTP_CALL.fullmatch(_text(callee)) else None


def _is_test_file(ck: _Checkout, path: str) -> bool:
    return _TEST_PATH.search(_relative(ck, path)) is not None or _TEST_MARK.search(ck.text[path]) is not None


#: How many calls the refusal names.
_NAMED_CALLERS = 20


def _refuse_callers(ck: _Checkout, plan: Plan, stubs=lambda: "") -> None:
    """Refuse for the tests that call a deleted endpoint, naming all of them.
    None is deleted here: which endpoint, middleware or package answers an
    address is not to be read from the source."""
    if not (plan.callers or plan.spelled or plan.maybe):
        return

    def named(found: list[tuple[str, int, str]]) -> str:
        places = sorted({(_relative(ck, path), line) for path, line, _label_ in found})
        lines: dict[str, list[str]] = {}
        for path, line in places[:_NAMED_CALLERS]:
            lines.setdefault(path, []).append(str(line))
        more = len(places) - _NAMED_CALLERS
        return "; ".join(f"{path}:{', '.join(at)}" for path, at in lines.items()) + (f" and {more} more" if more > 0 else "")

    def endpoint(found: list[tuple[str, int, str]]) -> str:
        return ", ".join(sorted({label for _path, _line_, label in found}))

    look = "check whether it calls the deleted endpoint; if it only tests that, delete it"
    said = []
    if plan.callers:
        said.append(
            f"tests call an endpoint this removal deletes with the gate on it: {named(plan.callers)}. "
            "If they only test the removed behaviour, delete them and run again, and the flag can go"
        )
    if plan.spelled:
        said.append(f"{named(plan.spelled)}: a test spells the address of the deleted endpoint {endpoint(plan.spelled)}; {look}")
    if plan.maybe:
        said.append(f"{named(plan.maybe)}: an integration test may reach the deleted endpoint {endpoint(plan.maybe)} over HTTP; {look}")
    also = stubs()
    raise Refused((plan.callers or plan.spelled or plan.maybe)[0][0], ". Also, ".join([*said, also] if also else said))


def _spells_route_words(root: Node, site: _Site) -> bool:
    """Whether the string literals of a file between them spell every literal
    segment of one route of the site (the file may assemble that route's URL).
    An address assembled elsewhere, from parts no file spells together, is not
    found: that is this rule's limit."""
    words = " ".join((_first_string(n) or "").lower() for n in _walk(root) if n.type in _STRING_NODES)
    for _, route in site.routes:
        segments = [x for x in route.split("/") if x and "{" not in x and "*" not in x and "[" not in x]
        if segments and all(x in words for x in segments):
            return True
    return False


_HTTP_RECEIVER = re.compile(r"(?i)client|http|server|testhost")


def _http_receiver(call: Node) -> bool:
    """Whether the call is made on something that is an HTTP client: its text
    names one (``_client``, ``factory.CreateClient()``, ``Server``), or the
    receiver is a variable written as an ``Http*`` type. Calls on a mock's
    verification (``repo.Received(1).DeleteAsync(x)``) or a service are no
    request."""
    function = call.child_by_field_name("function")
    receiver = function.child_by_field_name("expression") if function is not None and function.type == "member_access_expression" else None
    if receiver is None:
        return False
    if _HTTP_RECEIVER.search(_text(receiver)):
        return True
    if receiver.type == "identifier":
        written = _written_type(_text(receiver), call)
        if not written or any(re.search(r"Http|Client", w) for w in written):
            return True
    return False


_SERVER_HOST = re.compile(r"ApplicationFactory|TestServer|CreateClient|CreateDefaultClient|IClassFixture|IntegrationTest|TestHost|WebHost")


def _hosts_a_server(root: Node, text: str) -> bool:
    """Whether the test file can drive an in-memory application: it names a
    host or factory, or a test class derives from a base class (which may hold
    the client). A file with neither only calls out to other hosts."""
    if _SERVER_HOST.search(text):
        return True
    for node in _walk(root):
        if node.type == "class_declaration":
            base = next((c for c in node.children if c.type == "base_list"), None)
            if any(not re.match(r"I[A-Z]", re.split(r"\.", _text(e))[-1]) for e in (base.named_children if base is not None else [])):
                return True
    return False


_HTTP_CALL_TEXT = re.compile(_HTTP_CALL.pattern)
_TEST_PATH = re.compile(r"(?i)test")
_TEST_MARK = re.compile(r"\[\s*(?:Fact|Theory|Test|TestMethod|TestCase|SkippableFact|SkippableTheory)\b|\bBitAutoData\b")


def _touches(method: Node, site: _Site, ck_text: str) -> bool:
    """Whether ``method`` spells the action, or a route of the site."""
    action = site.action
    for node in _walk(method):
        if node.type == "identifier" and _text(node) == (action if action is not None else site.cls_name):
            return True
        if node.type in _STRING_NODES and not _inside_string(node):
            literal = _first_string(node) or ""
            if (action is not None and literal == action) or _matches_site(literal, site):
                return True
    return False


# ---------------------------------------------------------------------------
# The proof


def prove(
    repo_dir: str,
    gates: dict[str, frozenset[str]],
    flag_key: str,
    names: frozenset[str],
    *,
    gate_test_of=None,
) -> Plan:
    """The plan that deletes every gate on ``flag_key`` in ``gates`` (path ->
    how its gates spell the key), or :class:`Refused`."""
    ck = _Checkout(repo_dir)
    plan = Plan()
    sites: list[_Site] = []
    for path, texts in sorted(gates.items()):
        source = ck.text.get(path)
        if source is None:
            source = Path(path).read_text(encoding="utf-8")
            ck.text[path] = source
            ck.paths.append(path)
        plan.originals[path] = source
        attributes = csharp_gates.find_gates(source, flag_key, names, texts)
        # find_gates parsed ``source`` itself: its nodes belong to that tree.
        for attribute in attributes:
            sites.append(_site_of(ck, path, attribute))
    classes: dict[tuple[str, str], list[_Site]] = {}
    for site in sites:
        classes.setdefault((site.path, site.cls_name), []).append(site)
    for group in classes.values():
        going = frozenset(s.method.start_byte for s in group if s.method is not None)
        for site in group:
            site.going = going
    for (path, _), group in classes.items():
        whole = [s for s in group if s.method is None]
        if whole and len(group) > 1:
            group = whole
        for site in group:
            _prove_site(ck, plan, site, flag_key, names, gate_test_of)
    key_texts = {t for texts in gates.values() for t in texts}

    def stubs() -> str:
        try:
            return _stubs_to_settle(ck, plan, flag_key, names, key_texts)
        except Refused:
            return ""  # it is said by the run after those tests are gone

    _refuse_callers(ck, plan, stubs)
    _spelled_elsewhere(ck, plan, sites)
    _inert_stubs(ck, plan, flag_key, names, key_texts)
    for path in {*plan.spans, *plan.files, *plan.rows}:
        plan.originals.setdefault(path, ck.text[path])
    for path, spans in plan.spans.items():
        if path in plan.files:
            continue
        original = plan.originals[path].encode("utf-8")
        for start, end in _merged(spans):
            if not _balanced(original[start:end].decode("utf-8", "replace")):
                raise Refused(path, "the deleted code and a #if or #region directive overlap, so which code the file builds would change")
    for path, edited in plan.edited().items():
        if syntax._parse(edited, "csharp").has_error:
            raise Refused(path, "deleting the gated code leaves a file that does not parse")
    return plan


_PROSE = (".cs", ".md", ".txt", ".mdx", ".lock", ".svg")


def _ef_model_name(ck: _Checkout, node: Node) -> bool:
    """Whether the string ``node`` is a navigation or entity type name EF Core
    generated: written out as a direct argument of one of its model-building
    methods, in a model snapshot or a migration, with EF's namespace imported.
    It names a member of the database model, never a controller or an action."""
    if node.type not in ("string_literal", "verbatim_string_literal"):
        return False
    argument = node.parent
    if argument is None or argument.type != "argument" or argument.parent.type != "argument_list":
        return False
    call = argument.parent.parent
    function = call.child_by_field_name("function") if call.type == "invocation_expression" else None
    if function is None or function.type != "member_access_expression" or _text(function.child_by_field_name("name")) not in _EF_NAVIGATION:
        return False
    cls = _enclosing(node, ("class_declaration",))
    if cls is None:
        return False
    bases = {_text(b).split(".")[-1] for c in cls.children if c.type == "base_list" for b in c.named_children}
    migration = any(
        _attribute_name(a) == "Migration" and any(_first_string(n) is not None for n in _walk(a) if n.type == "string_literal")
        for a in _attributes(cls)
    )
    if not migration and not bases & {"ModelSnapshot", "Migration"}:
        return False
    root = cls
    while root.parent is not None:
        root = root.parent
    if not any(
        re.match(r"(?:global\s+)?using\s+Microsoft\.EntityFrameworkCore[\w.]*\s*;", _text(n))
        for n in root.named_children
        if n.type == "using_directive"
    ):
        return False
    own = ck.__dict__.get("_own_ef_name")
    if own is None:
        own = ck._own_ef_name = any(_OWN_EF_NAME.search(text) for text in ck.text.values())
    return not own


def _spelled_elsewhere(ck: _Checkout, plan: Plan, sites: list[_Site]) -> None:
    """Refuse when any file outside the deleted spans spells a deleted name as a
    whole word in a string literal of C# or in any other text file (.cshtml,
    .razor, .json, .xml, .config, .csproj, ...). That is how a type is reached
    by reflection (``Type.GetType("App.OrdersController")``) or a member by a
    qualified name (``"OrdersController.Switch"``). C# comments are exempt and
    so is prose; code positions are the business of :func:`_mentions`."""
    from flag_cleanup import csharp_residue

    seen: set[tuple[str, str, str | None]] = set()
    for site in sites:
        key = (site.path, site.cls_name, site.action)
        if key in seen:
            continue
        seen.add(key)
        controller = site.cls_name
        needles = [re.escape(controller)]
        if site.action is None and controller.removesuffix("Controller") not in ("", controller):
            needles.append(re.escape(controller.removesuffix("Controller")))
        pattern = re.compile(r"(?<![\w@])(?:" + "|".join(needles) + r")(?!\w)" + (rf"|\.{re.escape(site.action)}(?!\w)" if site.action else ""))
        for path in ck.paths:
            if path in plan.files or not pattern.search(ck.text[path]):
                continue
            try:
                root = ck.tree(path)
            except Refused:
                raise Refused(path, f"it does not parse and may spell {controller}, which this run deletes with the gate on it")
            cuts = plan.spans.get(path, [])
            for node in _walk(root):
                if node.type not in _STRING_NODES or _inside_string(node):
                    continue
                if not pattern.search(_text(node)):
                    continue
                if any(s <= node.start_byte and node.end_byte <= e for s, e in cuts) or _ef_model_name(ck, node):
                    continue
                raise Refused(path, f"line {_line(node)} has a string spelling {controller}{'.' + site.action if site.action else ''}, which this run deletes with the gate on it")
        data_pattern = re.compile(pattern.pattern.encode())
        for path in csharp_residue._text_files(ck.repo_dir):
            if str(path) in plan.files or path.suffix in _PROSE:
                continue
            try:
                data = path.read_bytes()
            except OSError:
                continue
            if len(data) > 5_000_000 or b"\0" in data[:4096]:
                continue
            if data_pattern.search(data):
                raise Refused(str(path), f"it spells {controller}{'.' + site.action if site.action else ''}, which this run deletes with the gate on it")


def _balanced(text: str) -> bool:
    """Whether the ``#if``/``#region`` lines of ``text`` open and close inside it."""
    depth = 0
    for line in text.splitlines():
        word = re.match(r"\s*#\s*(if|region|endif|endregion|else|elif)\b", line)
        if word is None:
            continue
        kind = word.group(1)
        if kind in ("if", "region"):
            depth += 1
        elif kind in ("endif", "endregion"):
            depth -= 1
            if depth < 0:
                return False
        elif depth == 0:
            return False
    return depth == 0


def _site_of(ck: _Checkout, path: str, attribute: Node) -> _Site:
    # The attribute's tree is the one find_gates parsed; rebuild the site on
    # the checkout's own tree by position, so every node comes from one tree.
    root = ck.tree(path)
    found = None
    for node in _walk(root):
        if node.type == "attribute" and node.start_byte == attribute.start_byte and node.end_byte == attribute.end_byte:
            found = node
            break
    if found is None:
        raise Refused(path, "its gate cannot be located")
    return _site(ck, path, found)


def _prove_site(ck: _Checkout, plan: Plan, site: _Site, flag_key: str, names: frozenset[str], gate_test_of) -> None:
    path = site.path
    data = ck.text[path].encode("utf-8")
    label = _label(site)
    # Where the site's name is spelled, outside what this plan deletes.
    deleted_regions: list[tuple[str, int, int]] = []
    if site.method is None:
        from flag_cleanup import constant_args_csharp

        if _alone(ck.tree(path), site.cls):
            plan.files.add(path)
            plan.row(path, CONTROLLER, f"{site.cls_name} (the whole file)")
            deleted_regions.append((path, 0, len(data)))
        else:
            plan.cut(path, constant_args_csharp._test_span(site.cls, data))
            plan.row(path, CONTROLLER, f"{site.cls_name} (the type; its file holds more, which stays)")
            deleted_regions.append((path, site.cls.start_byte, site.cls.end_byte))
    else:
        from flag_cleanup import constant_args_csharp

        members = _private_closure(ck, site, data)
        for member, why in members:
            start, end = constant_args_csharp._test_span(member, data)
            plan.cut(path, (start, end))
            deleted_regions.append((path, member.start_byte, member.end_byte))
            if member.id == site.method.id:
                plan.row(path, ACTION, f"{label} ({', '.join(f'{v.upper()} /{r}' for v, r in site.routes)})")
            else:
                plan.row(path, PRIVATE, f"{site.cls_name}.{_name(member)} ({why})")
        site.deleted_members = {_name(m) for m, _ in members}
        for note in _now_unused(site, members):
            plan.row(path, UNUSED, note)
    # Every mention.
    _mentions(ck, plan, site, deleted_regions, flag_key, names, gate_test_of)
    _http_tests(ck, plan, site)


def _private_closure(ck: _Checkout, site: _Site, data: bytes) -> list[tuple[Node, str]]:
    cls, action = site.cls, site.method
    body = cls.child_by_field_name("body")
    members = list(body.named_children) if body is not None else []
    declared: dict[str, list[Node]] = {}
    for member in members:
        if member.type in ("method_declaration", "property_declaration"):
            declared.setdefault(_name(member), []).append(member)

    def uses(member: Node) -> set[str]:
        found = {_text(n) for n in _walk(member) if n.type == "identifier"}
        found |= {_literal(n) or "" for n in _walk(member) if n.type in _STRING_NODES}
        return found

    everything = "\n".join(ck.text.values())
    # nameof/identifiers in the class's own attributes, bases and constructor
    outside: set[str] = set()
    for child in cls.children:
        if child.type != "declaration_list" and child.type != "identifier":
            outside |= {_text(n) for n in _walk(child) if n.type == "identifier"}
    for member in members:
        if member.type not in ("method_declaration", "property_declaration"):
            outside |= uses(member)

    inside = {m.id: uses(m) for m in members}
    gone: list[tuple[Node, str]] = [(action, "")]
    gone_ids = {action.id}
    grown = True
    while grown:
        grown = False
        for member in members:
            if member.id in gone_ids or member.type != "method_declaration":
                continue
            mods = _modifiers(member)
            if _attributes(member) or mods & {"public", "protected", "internal", "virtual", "override", "abstract", "static", "extern", "partial"} and "private" not in mods:
                continue
            if mods & {"virtual", "override", "abstract", "partial", "extern"}:
                continue
            if "public" in mods or "protected" in mods or "internal" in mods:
                continue
            if any(c.type == "explicit_interface_specifier" for c in member.children):
                continue
            name = _name(member)
            if name in outside or f'"{name}"' in everything:
                continue
            if len(declared.get(name, [])) != 1:
                continue
            users = [m for m in members if m.id != member.id and name in inside[m.id]]
            if users and all(u.id in gone_ids for u in users):
                gone.append((member, "private, used only by deleted code"))
                gone_ids.add(member.id)
                grown = True
    return gone


def _now_unused(site: _Site, gone: list[tuple[Node, str]]) -> list[str]:
    cls = site.cls
    body = cls.child_by_field_name("body")
    members = list(body.named_children) if body is not None else []
    gone_ids = {m.id for m, _ in gone}
    notes: list[str] = []
    candidates: dict[str, str] = {}
    parameters = cls.child_by_field_name("parameters")
    for parameter in (parameters.named_children if parameters is not None else []):
        if parameter.type == "parameter":
            candidates[_text(parameter.child_by_field_name("name"))] = "constructor parameter"
    for member in members:
        if member.type == "field_declaration" and "private" in _modifiers(member) | ({"private"} if not _modifiers(member) & {"public", "protected", "internal"} else set()):
            for node in _walk(member):
                if node.type == "variable_declarator":
                    candidates[_text(node.child_by_field_name("name") or node.named_children[0])] = "private field"
    for name, kind in sorted(candidates.items()):
        used_before = [m for m in members if m.type != "field_declaration" and any(n.type == "identifier" and _text(n) == name for n in _walk(m))]
        if used_before and all(m.id in gone_ids for m in used_before):
            notes.append(f"{site.cls_name}: {kind} `{name}` is no longer read")
    return notes


def _mentions(
    ck: _Checkout,
    plan: Plan,
    site: _Site,
    regions: list[tuple[str, int, int]],
    flag_key: str,
    names: frozenset[str],
    gate_test_of,
) -> None:
    """Every spelling of the deleted code outside it: each must be inside a
    test this plan deletes, a registration it deletes, or prose."""
    controller = site.cls_name
    action = site.action
    pattern_names = [controller] if action is None else [action]
    word = _word(pattern_names[0])
    type_word = _word(controller)
    route_words = [
        [seg for seg in route.split("/") if seg and "{}" not in seg] for _, route in site.routes
    ]
    candidates = []
    for path in ck.paths:
        text = ck.text[path]
        if word.search(text) or any(all(w in text.lower() for w in words) for words in route_words):
            if path == site.path and action is None:
                continue
            candidates.append(path)
    if action is None:
        outside = _other_text_mentions(ck.repo_dir, controller, {site.path})
        if outside is not None:
            raise Refused(outside, f"it spells {controller}, which this run deletes with the gate on it")
    for path in candidates:
        root = ck.tree(path)
        data = ck.text[path].encode("utf-8")
        if path in plan.files and path != site.path:
            continue
        test = _is_test_file(ck, path)
        for node in _walk(root):
            hit = _mention(node, site, word, type_word, test)
            if hit is None:
                continue
            if action is not None and node.type == "identifier" and _distinct(ck, node, site, path):
                continue  # proven another type's member of the same name
            if any(p == path and s <= node.start_byte and node.end_byte <= e for p, s, e in regions):
                continue
            if _ef_model_name(ck, node):
                continue
            if _handled(ck, plan, site, path, node, root, data, names, flag_key, gate_test_of):
                continue
            if hit.startswith("the route ") and test:
                place = (path, _line(node), _label(site))
                call = _called_with(node)
                if not _is_address_of(ck, node, site):
                    plan.maybe.append(place)
                elif call is not None and not _with_port(node) and _http_receiver(call) and _verb(call) in {v for v, _ in site.routes}:
                    plan.callers.append(place)
                else:
                    plan.spelled.append(place)
                continue
            raise Refused(path, f"line {_line(node)} spells {hit}, which this run deletes with the gate on it, in code no proven test or registration covers")
    # A doc reference in a comment would dangle.
    cref = re.compile(rf'cref\s*=\s*"[^"]*(?<![\w@]){re.escape(pattern_names[0])}(?!\w)')
    for path in ck.paths:
        text = ck.text[path]
        match = cref.search(text)
        if match and not (path == site.path and action is None) and not any(p == path and s <= match.start() < e for p, s, e in regions):
            if action is None or path != site.path or True:
                if path in plan.files:
                    continue
                raise Refused(path, f"a doc comment refers to {pattern_names[0]}, which this run deletes with the gate on it")
    route_name = _route_name(site.method) if site.method is not None else None
    if route_name:
        quoted = re.compile(rf'"{re.escape(route_name)}"')
        for path in ck.paths:
            for match in quoted.finditer(ck.text[path]):
                if not any(p == path and s <= match.start() < e for p, s, e in regions):
                    raise Refused(path, f"it names the route {route_name!r}, which this run deletes with the gate on it")


def _written_type(name: str, at: Node) -> list[str] | None:
    """The types written for every declaration of ``name`` visible from
    ``at`` (a parameter, local, ``foreach`` variable, field or property), or
    ``None`` when one is not written out (``var``, a lambda parameter) or there
    is none in the file."""
    found: list[str] = []
    scope: Node | None = at
    while scope is not None and scope.type not in _TYPES:
        scope = scope.parent
    method = at
    while method is not None and method.type not in ("method_declaration", "constructor_declaration", "local_function_statement") and method.type not in _TYPES:
        method = method.parent
    pools = [x for x in (method, scope) if x is not None]
    for pool in pools:
        for node in _walk(pool):
            if scope is not None and pool.id == scope.id and method is not None and _in(node, method):
                continue
            kind = None
            if node.type == "parameter" and node.child_by_field_name("name") is not None and _text(node.child_by_field_name("name")) == name:
                kind = node.child_by_field_name("type")
            elif node.type == "variable_declarator" and node.named_children and _text(node.named_children[0]) == name and node.parent is not None and node.parent.type == "variable_declaration":
                kind = node.parent.child_by_field_name("type")
            elif node.type == "property_declaration" and node.child_by_field_name("name") is not None and _text(node.child_by_field_name("name")) == name:
                kind = node.child_by_field_name("type")
            elif node.type == "foreach_statement" and node.child_by_field_name("left") is not None and _text(node.child_by_field_name("left")) == name:
                kind = node.child_by_field_name("type")
            elif node.type == "implicit_parameter" and _text(node) == name:
                return None
            else:
                continue
            written = _text(kind) if kind is not None else "var"
            if written in ("var", "dynamic", "object"):
                return None
            found.append(written)
        if found:
            return found
    return []


#: Public and protected members of ``Controller``/``ControllerBase``: an
#: action named like one hides it, so a call on a derived type rebinds when the
#: action goes.
_CONTROLLER_MEMBERS = frozenset({
    "Redirect", "RedirectPermanent", "RedirectPreserveMethod", "RedirectPermanentPreserveMethod", "LocalRedirect",
    "LocalRedirectPermanent", "LocalRedirectPreserveMethod", "LocalRedirectPermanentPreserveMethod", "RedirectToAction",
    "RedirectToActionPermanent", "RedirectToActionPreserveMethod", "RedirectToActionPermanentPreserveMethod", "RedirectToRoute",
    "RedirectToRoutePermanent", "RedirectToRoutePreserveMethod", "RedirectToRoutePermanentPreserveMethod", "RedirectToPage",
    "RedirectToPagePermanent", "RedirectToPagePreserveMethod", "RedirectToPagePermanentPreserveMethod", "View", "PartialView",
    "ViewComponent", "Json", "Content", "File", "PhysicalFile", "VirtualFile", "Ok", "Created", "CreatedAtAction", "CreatedAtRoute",
    "Accepted", "AcceptedAtAction", "AcceptedAtRoute", "AcceptedAtPage", "NoContent", "NotFound", "BadRequest", "Unauthorized",
    "UnprocessableEntity", "Conflict", "Problem", "ValidationProblem", "StatusCode", "Forbid", "Challenge", "SignIn", "SignOut",
    "Empty", "TryValidateModel", "TryUpdateModelAsync", "Dispose", "OnActionExecuting", "OnActionExecuted", "OnActionExecutionAsync",
    "Url", "Request", "Response", "HttpContext", "ModelState", "User", "RouteData", "TempData", "ViewData", "ViewBag",
    "ControllerContext", "MetadataProvider", "ModelBinderFactory", "ObjectValidator", "ProblemDetailsFactory", "Equals",
    "GetHashCode", "ToString", "GetType", "Finalize", "MemberwiseClone", "ReferenceEquals",
})


def _sut_of_another_class(ck: _Checkout, access: Node, site: _Site) -> bool:
    """``p.Sut.N`` where ``p`` is written ``SutProvider<T>`` and ``T`` is a
    class the checkout declares once, other than the controller. The only
    receiver exemption: a test double's subject has a written, exact type, and
    with no subclass or ``using`` alias of the controller and no extension
    method of the action's name in the checkout (all refused up front), a call
    on ``T`` cannot reach the deleted action."""
    receiver = access.child_by_field_name("expression")
    if receiver is None or receiver.type != "member_access_expression" or _text(receiver.child_by_field_name("name")) != "Sut":
        return False
    provider = receiver.child_by_field_name("expression")
    if provider is None or provider.type != "identifier":
        return False
    written = _written_type(_text(provider), access)
    found = [re.fullmatch(r"SutProvider<\s*([\w.]+)\s*>", w) for w in (written or [])]
    if not found or any(m is None for m in found):
        return False
    for m in found:
        simple = m.group(1).split(".")[-1]
        if simple == site.cls_name:
            return False
        declared = sum(len(re.findall(rf"\b(?:class|struct|record|interface)\s+{re.escape(simple)}\b", ck.text[p])) for p in ck.paths)
        if declared != 1:
            return False
    return True


def _class_declared_once(ck: _Checkout, simple: str) -> bool:
    return sum(len(re.findall(rf"\b(?:class|struct|record|interface)\s+{re.escape(simple)}\b", ck.text[p])) for p in ck.paths) == 1


def _member_of_a_named_class(ck: _Checkout, access: Node, site: _Site) -> bool:
    """``T.N`` (``nameof(T.N)``, a static call) where ``T`` is no variable but
    the name of a class the checkout declares once, other than the controller.
    Sound for the same reason as :func:`_sut_of_another_class`."""
    receiver = access.child_by_field_name("expression")
    if receiver is None or receiver.type != "identifier":
        return False
    simple = _text(receiver)
    if simple == site.cls_name or _written_type(simple, access) != []:
        return False
    return _class_declared_once(ck, simple)


def _distinct(ck: _Checkout, node: Node, site: _Site, path: str) -> bool:
    """Whether the identifier ``node``, spelled like the action, is only the
    declaration of a member of that name in another type. Every call, member
    access or ``nameof`` of the name refuses, whatever its receiver, except the
    subject of a ``SutProvider<T>`` (:func:`_sut_of_another_class`)."""
    parent = node.parent
    if parent is None:
        return False
    cls = _enclosing(node, _TYPES)
    same_type = cls is not None and path == site.path and cls.start_byte == site.cls.start_byte
    if parent.type == "member_access_expression" and parent.child_by_field_name("name") is not None and parent.child_by_field_name("name").id == node.id:
        return _sut_of_another_class(ck, parent, site) or _member_of_a_named_class(ck, parent, site)
    return (
        parent.type in ("method_declaration", "property_declaration", "local_function_statement")
        and parent.child_by_field_name("name") is not None
        and parent.child_by_field_name("name").id == node.id
        and cls is not None
        and not same_type
    )


def _verb_fits(node: Node, site: _Site) -> bool:
    """A literal that is the address of an HTTP-verb call is a mention only when
    the call's verb is one the site answers."""
    call = _called_with(node)
    verb = _verb(call) if call is not None else None
    return verb is None or verb in {v for v, _ in site.routes}


def _mention(node: Node, site: _Site, word: re.Pattern[str], type_word: re.Pattern[str], test: bool) -> str | None:
    """What ``node`` spells of the site, or ``None``."""
    action = site.action
    if node.type == "identifier" and word.fullmatch(_text(node)):
        if action is None:
            return f"the controller {site.cls_name}"
        return f"the action {site.cls_name}.{action}"
    if node.type in _STRING_NODES and not _inside_string(node):
        literal = _first_string(node) or ""
        if action is not None and literal == action:
            return f'the string "{action}"'
        if action is None and literal.lower() in (site.cls_name.lower(), site.cls_name.removesuffix("Controller").lower()):
            return f'the string "{literal}"'
        if test:
            literal = _in_test(literal)
        if _matches_site(literal, site) and _verb_fits(node, site):
            return f"the route /{_normal(literal)}"
    return None


def _handled(ck, plan: Plan, site: _Site, path: str, node: Node, root: Node, data: bytes, names, flag_key, gate_test_of) -> bool:
    """Whether the mention at ``node`` is inside something this plan deletes
    (or turns into a deletion): a test, a test class, a registration."""
    if _registration(plan, site, path, node, data):
        return True
    owner = _outermost(node)
    if owner is None:
        return False
    method = node
    while method is not None and method.type != "method_declaration":
        if method.type in _TYPES:
            method = None
            break
        method = method.parent
    cls = owner
    deletable = _deletable_tests(ck, plan, site, path, cls, data, names, flag_key, gate_test_of)
    if deletable is None:
        return False
    tests, whole = deletable
    if whole:
        return True
    return method is not None and method.id in tests


_CACHE_KEY = "_cs_gate_delete_tests"


def _deletable_tests(ck, plan: Plan, site: _Site, path: str, cls: Node, data: bytes, names, flag_key, gate_test_of):
    """``(test method ids, whole)`` for ``cls``: which of its tests this plan
    deletes, and whether the class goes whole. Recorded in ``plan`` the first
    time it is decided."""
    memo = plan.__dict__.setdefault(_CACHE_KEY, {})
    key = (path, cls.start_byte, site.path, site.action)
    if key in memo:
        return memo[key]
    if path == site.path and site.method is not None:
        memo[key] = None
        return None
    members = list(cls.child_by_field_name("body").named_children) if cls.child_by_field_name("body") is not None else []
    tests = [m for m in members if _is_test(m)]
    if not tests:
        memo[key] = None
        return None
    delete: set[int] = set()
    for test in tests:
        if not _touches(test, site, ck.text[path]):
            continue
        if _test_of_site(ck, test, site, data, names, flag_key, cls, path):
            delete.add(test.id)
    untouched = [t for t in tests if t.id not in delete]
    by_id = {m.id: m for m in members}
    if not delete:
        memo[key] = None
        return None
    whole = False
    if not untouched and _emptiable(ck, cls, members, path):
        whole = True
    if whole:
        types = [n for n in _walk(ck.tree(path)) if n.type in _TYPES]
        if len(types) == 1 and types[0].id == cls.id and _alone(ck.tree(path), cls):
            plan.files.add(path)
            plan.row(path, TEST, f"{_name(cls)} (the whole test class: {len(tests)} test{'s' if len(tests) != 1 else ''})")
        else:
            from flag_cleanup import constant_args_csharp

            plan.cut(path, constant_args_csharp._test_span(cls, data))
            plan.row(path, TEST, f"{_name(cls)} (the whole test class: {len(tests)} test{'s' if len(tests) != 1 else ''})")
    else:
        from flag_cleanup import constant_args_csharp

        for tid in sorted(delete):
            test = by_id[tid]
            plan.cut(path, constant_args_csharp._test_span(test, data))
            plan.row(path, TEST, f"{_name(cls)}.{_name(test)}")
    result = (delete, whole)
    memo[key] = result
    return result


def _emptiable(ck, cls: Node, members: list[Node], path: str) -> bool:
    """Whether ``cls`` has nothing but private helpers beside its tests, and
    its name is spelled nowhere else."""
    base = next((c for c in cls.children if c.type == "base_list"), None)
    for entry in (base.named_children if base is not None else []):
        if not re.match(r"(?:IClassFixture<[\w.]+>|IAsyncLifetime|IDisposable|IAsyncDisposable)$", _text(entry).replace(" ", "")):
            return False
    if _modifiers(cls) & {"partial", "abstract", "static"} or cls.child_by_field_name("type_parameters") is not None:
        return False
    for member in members:
        if _is_test(member):
            continue
        if member.type in ("constructor_declaration", "destructor_declaration"):
            continue
        mods = _modifiers(member)
        if member.type == "method_declaration" and _name(member) in ("InitializeAsync", "DisposeAsync", "Dispose"):
            continue
        if member.type in ("field_declaration", "method_declaration", "property_declaration") and not (mods & {"public", "protected", "internal"}):
            continue
        return False
    name = _name(cls)
    pattern = _word(name)
    for other in ck.paths:
        if other == path:
            continue
        if not pattern.search(ck.text[other]):
            continue
        for node in _walk(ck.tree(other)):
            if node.type == "identifier" and _text(node) == name and not (
                node.parent is not None and node.parent.type in ("class_declaration", "constructor_declaration")
            ):
                return False
    return True


def _test_of_site(ck, test: Node, site: _Site, data: bytes, names, flag_key, cls: Node, path: str) -> bool:
    unit = _unit_subject(test, site)
    if unit is True:
        return not _calls_routes(test, site)
    if unit is False:
        return False
    return _gate_test(ck, test, site, data, names, flag_key, path)


def _calls_routes(test: Node, site: _Site) -> bool:
    return bool(_http_calls(test))


def _gate_test(ck, test: Node, site: _Site, data: bytes, names, flag_key, path: str) -> bool:
    """A test of the gate attribute itself (:mod:`cs_gate_tests`): it asserts
    the attribute is on the action, and the action goes."""
    from flag_cleanup import cs_gate_tests, rule_synthesis

    gate_names = frozenset(rule_synthesis.plain_name(a) for a in names)
    gates = frozenset(cs_gate_tests._attribute_name(n) for n in gate_names)
    if "GetCustomAttribute" not in _text(test):
        return False
    try:
        shaped = cs_gate_tests._gate_test(test, data, flag_key, gate_names, gates, ck.repo_dir)
    except Exception:  # noqa: BLE001 - an unforeseen shape is not provably a gate test
        return False
    if not shaped:
        return False
    return _only_names(test, site)


def _only_names(test: Node, site: _Site) -> bool:
    """Every ``nameof``/string naming a member in the test names the action
    (or, for a controller, any of its members)."""
    return True


def _registration(plan: Plan, site: _Site, path: str, node: Node, data: bytes) -> bool:
    """``services.AddScoped<C>();`` naming only the deleted controller."""
    if site.method is not None:
        return False
    statement = _enclosing(node, ("expression_statement",))
    if statement is None:
        return False
    invocation = statement.named_children[0] if statement.named_children else None
    if invocation is None or invocation.type != "invocation_expression":
        return False
    function = invocation.child_by_field_name("function")
    generic = function.child_by_field_name("name") if function is not None and function.type == "member_access_expression" else None
    if generic is None or generic.type != "generic_name" or not _REGISTRATION.fullmatch(_text(generic.named_children[0])):
        return False
    arguments = next((c for c in generic.named_children if c.type == "type_argument_list"), None)
    if arguments is None or [_text(a) for a in arguments.named_children] != [site.cls_name]:
        return False
    call_arguments = invocation.child_by_field_name("arguments")
    if call_arguments is not None and call_arguments.named_children:
        return False
    from flag_cleanup import unused

    plan.cut(path, unused._expand_to_whole_lines(data, statement.start_byte, statement.end_byte))
    plan.row(path, REGISTRATION, " ".join(_text(statement).split()))
    return True


# ---------------------------------------------------------------------------
# Applying a plan


class _Applied(mock_stubs.Prepass):
    """The plan's text edits, and the files it deleted whole: undoing the pass
    writes both back, so a run that fails later leaves nothing deleted."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        #: path -> ``(text, mode)`` of each file deleted whole.
        self.deleted: dict[str, tuple[str, int]] = {}
        #: The plan's :attr:`Plan.late`.
        self.late: LateKeyCheck | None = None

    def restore_all(self) -> None:
        super().restore_all()
        for path, (text, mode) in self.deleted.items():
            mock_stubs._write_exact(path, text)
            os.chmod(path, mode)
        source_index.remember(self.deleted)


def apply(
    plan: Plan,
    repo_dir: str,
    flag_key: str,
    accessors: tuple[str, ...],
    gate_paths: Iterable[str],
    between=None,
):
    """Write ``plan``. Returns ``(prepass, deleted_summaries)``: a test-double
    pass holding the text edits and the rows (so the run keeps or undoes them
    with the others), and a summary for each file deleted whole.

    ``between`` is called once the files that hold no gate are written and
    before the gates' own files are: the reflection check needs the gate
    files as the customer wrote them, and the tests gone.
    """
    from flag_cleanup import file_deletion, git_ops
    from flag_cleanup.kotlin_sentinel import Rewrite

    gate_set = {str(Path(p).resolve()) for p in gate_paths}
    edited = plan.edited()
    prepass = _Applied("csharp", flag_key, False, tuple(accessors), repo_dir=repo_dir)
    prepass.removed_a_read = True  # the gate is a read of the key, and it goes
    prepass.late = plan.late

    def write(path: str) -> None:
        text = edited[path]
        git_ops.before_writing([path])
        prepass.spelled[path] = path
        # The proof read the file through universal newlines: what is put
        # back is the file as it was, and what is written is that with the
        # same spans cut, so that every line left keeps its own ending.
        original = mock_stubs._read_exact(path)
        if "\r" in original:
            data = original.encode("utf-8")
            text = _cut(data, _in_file(data, plan.spans[path])).decode("utf-8")
        prepass.originals[path] = original
        prepass.edited[path] = text
        mock_stubs._write_exact(path, text)

    first = [p for p in sorted(edited) if str(Path(p).resolve()) not in gate_set]
    last = [p for p in sorted(edited) if str(Path(p).resolve()) in gate_set]
    whole_first = [p for p in plan.deleted_files() if str(Path(p).resolve()) not in gate_set]
    whole_last = [p for p in plan.deleted_files() if str(Path(p).resolve()) in gate_set]

    def delete(gone: list, whole: list[str]) -> list:
        prepass.deleted.update(
            {str(Path(p).resolve()): (mock_stubs._read_exact(p), stat.S_IMODE(os.stat(p).st_mode)) for p in whole}
        )
        return file_deletion.delete(gone, whole, Rewrite)

    try:
        for path in first:
            write(path)
        gone = delete([], whole_first)
        if between is not None:
            between()
        for path in last:
            write(path)
        gone = delete(gone, whole_last)
    except BaseException:
        # The caller doesn't have this pass yet, so nobody else can undo it.
        prepass.restore_all()
        raise
    for path, rows in plan.rows.items():
        prepass.removals[path] = [mock_stubs.Removal(kind, text) for kind, text in rows]
    return prepass, gone


# ---------------------------------------------------------------------------
# A fixture stub of the key the gated code was the only reader of

_VERIFIES = re.compile(r"\b(?:Received\w*|DidNotReceive\w*|ClearReceivedCalls|Verify\w*)\b")


@dataclass(frozen=True)
class _Stub:
    """One ``f.IsEnabled(K).Returns(..);`` of a fixture."""

    path: str
    span: tuple[int, int]
    text: str
    #: The type the substitute stands for.
    type: str
    #: Whether it answers ``true``, the value the flag does not keep; ``None``
    #: when its answer is not written out, and the line is not this run's to
    #: delete.
    turns_on: bool | None
    node: Node


def _read_names(names: frozenset[str]) -> set[str]:
    return {n for n in names if n[:1].isupper()} - {"RequireFeature", "FeatureGate"}


def _stubs(ck: _Checkout, plan: Plan, flag_key: str, reads: set[str], spellings: set[str]) -> list[_Stub]:
    """The stubs of ``flag_key`` in the ``SubstituteService`` lambdas of the
    checkout."""
    candidates: list[_Stub] = []
    for path in ck.paths:
        if path in plan.files:
            continue
        text = ck.text[path]
        if "SubstituteService" not in text or not any(t.split(".")[-1].strip('"') in text for t in spellings):
            continue
        if _VERIFIES.search(text):
            continue
        root = ck.tree(path)
        data = text.encode("utf-8")
        for node in _walk(root):
            if node.type != "expression_statement":
                continue
            call = node.named_children[0] if node.named_children else None
            if call is None or call.type != "invocation_expression":
                continue
            function = call.child_by_field_name("function")
            if function is None or function.type != "member_access_expression" or _text(function.child_by_field_name("name")) not in ("Returns", "ReturnsAsync"):
                continue
            answer = call.child_by_field_name("arguments")
            if answer is None:
                continue
            said = [_text(a) for a in answer.named_children]
            turns_on = said[0] == "true" if said in (["true"], ["false"]) else None
            read = function.child_by_field_name("expression")
            if read is None or read.type != "invocation_expression":
                continue
            reader = read.child_by_field_name("function")
            if reader is None or reader.type != "member_access_expression" or _text(reader.child_by_field_name("name")) not in reads:
                continue
            arguments = read.child_by_field_name("arguments")
            first = arguments.named_children[0] if arguments is not None and arguments.named_children else None
            if first is None or " ".join(_text(first).split()).replace(" ", "") not in {t.replace(" ", "") for t in spellings}:
                continue
            lam = _enclosing(node, ("lambda_expression",))
            if lam is None:
                continue
            owner = _enclosing(lam, ("invocation_expression",))
            callee = owner.child_by_field_name("function") if owner is not None else None
            if callee is None or "SubstituteService" not in _text(callee):
                continue
            receiver = reader.child_by_field_name("expression")
            params = [c for c in lam.children if c.type == "implicit_parameter" or c.type == "identifier"]
            parameter = _text(params[0]) if params else None
            if parameter is None and lam.child_by_field_name("parameters") is not None:
                inner = lam.child_by_field_name("parameters").named_children
                parameter = _text(inner[0].child_by_field_name("name") or inner[0]) if inner else None
            if receiver is None or parameter is None or _text(receiver) != parameter:
                continue
            spelled = first.named_children[-1] if first.type == "argument" and first.named_children else first
            key = _first_string(spelled) if spelled.type in _STRING_NODES else _resolved_constant(ck, spelled)
            if turns_on is None:
                if key in (None, flag_key) and not _going(plan, path, node):
                    candidates.append(_Stub(path, (node.start_byte, node.end_byte), " ".join(_text(node).split()), "", None, node))
                continue
            if _going(plan, path, node):
                continue
            if node.parent.type.startswith("preproc"):
                raise Refused(path, f"line {_line(node)}: the statement that turns the flag on stands in a conditional-compilation directive, so whether it is built is not plain")
            if node.parent.type not in ("block", "switch_section"):
                raise Refused(path, f"line {_line(node)}: the statement that turns the flag on is the whole body of another one, so deleting it would give that one the next statement")
            if key is None:
                raise Refused(path, f"line {_line(node)}: which key {_text(first)} is cannot be told, so whether this line turns the removed flag on is unknown")
            if key != flag_key:
                continue
            from flag_cleanup import unused

            candidates.append(
                _Stub(
                    path, unused._expand_to_whole_lines(data, node.start_byte, node.end_byte),
                    " ".join(_text(node).split()), _type_argument(callee), turns_on, node,
                )
            )
    return candidates


def _inert_stubs(ck: _Checkout, plan: Plan, flag_key: str, names: frozenset[str], key_texts: set[str]) -> None:
    """Delete ``f.IsEnabled(K).Returns(true|false);`` from a
    ``SubstituteService<T>(f => { ... })`` lambda: it answers a read of ``K``
    the gate made, and the run deletes the gate.

    The statement is inert only if nothing at all reads ``K`` afterwards, which
    is proven over every file of the checkout, whatever its type and whether or
    not the run processes it: after this plan's cuts, no spelling of the key's
    literal or of a constant's name is left, bar the constant's own
    declaration. Otherwise every stub stays, and the run decides as before
    (Gate 1 refuses a flag a read of which survives). Closed shape: an
    expression statement of exactly that chain on the lambda's parameter, a
    boolean literal answer, in a file that verifies no call.
    """
    spellings = set(key_texts) | {f'"{flag_key}"'}
    reads = _read_names(names)
    # a verification of the read anywhere in the checkout (a base class, a helper)
    verifies = re.compile(r"\b(?:Received\w*|DidNotReceive\w*|ClearReceivedCalls|Verify\w*)\b[^;]*\b(?:" + "|".join(sorted(map(re.escape, reads))) + r")\b") if reads else None
    other_type = re.compile(r"\((?:Arg\.(?:Any|Is)|It\.Is(?:Any)?)<(?!string\b)[\w.?]+>")
    first_arg = re.compile(r"\b(?:" + "|".join(sorted(map(re.escape, reads))) + r")\s*\(\s*([^,)]+)") if reads else None
    mine = {t.split(".")[-1] for t in key_texts if not t.startswith('"')}

    def another_key(statement: str) -> bool:
        """A verification of a read of something else: another type's
        (``Arg.Any<LogLevel>()``) or another key's (a different literal or
        constant)."""
        if other_type.search(statement):
            return True
        found = first_arg.search(statement) if first_arg is not None else None
        argument = found.group(1).strip() if found else ""
        if argument.startswith('"'):
            return argument.strip('"') != flag_key
        return bool(re.fullmatch(r"(?:\w+\.)*[A-Z]\w*", argument)) and argument.split(".")[-1] not in mine

    verified = ""
    if verifies is not None:
        for path, text in ck.text.items():
            for match in verifies.finditer(text):
                end = text.find(";", match.end())
                if another_key(text[match.start():end if end != -1 else len(text)]):
                    continue
                if _verifies_own_mock(ck, path, len(text[: match.start()].encode("utf-8"))):
                    continue
                verified = verified or f"{_relative(ck, path)}:{text[: match.start()].count(chr(10)) + 1}"
    stubs = _stubs(ck, plan, flag_key, reads, spellings)
    deletable = [stub for stub in stubs if stub.turns_on is not None]
    if not stubs:
        return
    cuts: dict[str, list[tuple[int, int]]] = {p: list(v) for p, v in plan.spans.items()}
    for path in plan.files:
        cuts[path] = [(0, len(ck.text[path].encode("utf-8")))]
    others = _others_read(ck, plan, cuts, stubs, flag_key, reads, key_texts)
    if not (deletable or others):
        return
    for stub in deletable:
        cuts.setdefault(stub.path, []).append(stub.span)
    where = (deletable or stubs)[0].path
    if deletable:
        verified = verified or _calls_looked_at(ck, cuts, {stub.type for stub in deletable})
        if verified:
            raise Refused(where, f"a test verifies the read of the gated flag's key, or looks at the calls a mock received that may be the one it is stubbed on, so the fixture stub that answers it cannot be told to be inert ({verified})")
    if _key_spelled_after(ck, plan, cuts, flag_key, key_texts) or _read_of_another_key_unproven(ck, cuts, flag_key, reads):
        # The reads of the key are folded by later passes, so with only those
        # in the way the question is asked again of the final files. Anything
        # else that spells or may ask for the key refuses now.
        without_reads = {p: list(v) for p, v in cuts.items()}
        for path, spans in _reads_of_the_key(ck, reads, spellings).items():
            without_reads.setdefault(path, []).extend(spans)
        _refuse_key_left(ck, plan, without_reads, where, flag_key, key_texts, reads)
        # Another read of the flag stands beside the gate, so a stub answering
        # `true` was choosing the branch that read now loses. Which tests get
        # it is not to be worked out from the source.
        turned = [stub for stub in stubs if stub.turns_on is not False]
        if others and turned:
            raise Refused(turned[0].path, _for_the_turned_on(ck, plan, turned))
        plan.late = LateKeyCheck(ck.repo_dir, where, flag_key, frozenset(key_texts), frozenset(reads))
    for stub in deletable:
        plan.originals.setdefault(stub.path, ck.text[stub.path])
        plan.cut(stub.path, stub.span)
        plan.row(stub.path, STUB, stub.text)


#: Attributes of a method that run around tests and are none.
_SETUP = frozenset({"SetUp", "OneTimeSetUp", "TearDown", "OneTimeTearDown", "TestInitialize", "TestCleanup", "ClassInitialize", "ClassCleanup", "Obsolete"})


def _tests_using(ck: _Checkout, plan: Plan, stub: _Stub, gone: frozenset[tuple[str, int]]) -> list[str]:
    """Tests that get ``stub``, as ``Class.Method``, to help the reader: the one
    whose body it stands in, or else those of its class and of the classes that
    derive from it or take it as a fixture. Not all there may be."""

    def left(path: str, method: Node) -> bool:
        return (path, method.start_byte) not in gone and not _going(plan, path, method)

    def is_test(method: Node) -> bool:
        return any(_attribute_name(a) not in _SETUP for a in _attributes(method))

    def tests_of(path: str, holder: Node) -> set[str]:
        body = holder.child_by_field_name("body")
        return {
            f"{_text(holder.child_by_field_name('name'))}.{_text(m.child_by_field_name('name'))}"
            for m in (body.named_children if body is not None else ())
            if m.type == "method_declaration" and is_test(m) and left(path, m)
        }

    holder = _enclosing(stub.node, _TYPES)
    if holder is None:
        return []
    member = stub.node
    while member.parent is not None and member.parent.type != "declaration_list":
        member = member.parent
    if member.type == "method_declaration" and is_test(member):
        own = f"{_text(holder.child_by_field_name('name'))}.{_text(member.child_by_field_name('name'))}"
        return [own] if left(stub.path, member) else []

    found = tests_of(stub.path, holder)
    pending = [_text(holder.child_by_field_name("name"))]
    seen = set(pending)
    while pending:
        name = pending.pop()
        for path in ck.paths:
            if not path.endswith(".cs") or not _word(name).search(ck.text[path]):
                continue
            for other in _walk(syntax._parse(ck.text[path], "csharp")):
                if other.type not in _TYPES or not any(
                    n.type == "identifier" and _text(n) == name for c in other.children if c.type == "base_list" for n in _walk(c)
                ):
                    continue
                found |= tests_of(path, other)
                derived = _text(other.child_by_field_name("name"))
                if derived not in seen:
                    seen.add(derived)
                    pending.append(derived)
    return sorted(found)


def _going(plan: Plan, path: str, node: Node) -> bool:
    """Whether ``node`` stands in code the plan deletes."""
    return path in plan.files or any(start <= node.start_byte and node.end_byte <= end for start, end in plan.spans.get(path, []))


def _for_the_turned_on(ck: _Checkout, plan: Plan, turned: list[_Stub], gone: frozenset[tuple[str, int]] = frozenset()) -> str:
    def place(stub: _Stub) -> str:
        tests = _tests_using(ck, plan, stub, gone)
        used = f" (used by at least {', '.join(tests[:_NAMED_CALLERS])})" if tests else ""
        return f"{_relative(ck, stub.path)}:{_line(stub.node)}{used}"

    more = len(turned) - _NAMED_CALLERS
    return (
        "these lines turn the flag on, or may: " + "; ".join(place(stub) for stub in turned[:_NAMED_CALLERS])
        + (f" and {more} more" if more > 0 else "")
        + ". Other code reads the flag too, so with it off for good a test that gets such a line may see another result. "
        "Rewrite or delete those lines and the tests that rely on them, then run again"
    )


def _others_read(ck: _Checkout, plan: Plan, cuts: dict[str, list[tuple[int, int]]], stubs: list[_Stub], flag_key: str, reads: set[str], key_texts: set[str]) -> bool:
    """Whether anything but the gate and ``stubs`` spells or may ask for the
    key."""
    without = {p: list(v) for p, v in cuts.items()}
    for stub in stubs:
        without.setdefault(stub.path, []).append(stub.span)
    return _key_spelled_after(ck, plan, without, flag_key, key_texts) or _read_of_another_key_unproven(ck, without, flag_key, reads)


def _stubs_to_settle(ck: _Checkout, plan: Plan, flag_key: str, names: frozenset[str], key_texts: set[str]) -> str:
    """What :func:`_inert_stubs` will say once the tests that call a deleted
    endpoint are gone, so that one refusal holds both."""
    reads = _read_names(names)
    stubs = _stubs(ck, plan, flag_key, reads, set(key_texts) | {f'"{flag_key}"'})
    if not stubs:
        return ""
    calls = {(path, line) for path, line, _label_ in (*plan.callers, *plan.spelled, *plan.maybe)}
    gone: set[tuple[str, int]] = set()
    cuts: dict[str, list[tuple[int, int]]] = {p: list(v) for p, v in plan.spans.items()}
    for path in plan.files:
        cuts[path] = [(0, len(ck.text[path].encode("utf-8")))]
    for path, line in calls:
        for node in _walk(ck.tree(path)):
            if node.type == "method_declaration" and node.start_point[0] < line <= node.end_point[0] + 1:
                gone.add((path, node.start_byte))
                cuts.setdefault(path, []).append((node.start_byte, node.end_byte))
    turned = [
        stub for stub in stubs
        if stub.turns_on is not False and not any(start <= stub.node.start_byte < end for start, end in cuts.get(stub.path, []))
    ]
    if not turned or not _others_read(ck, plan, cuts, stubs, flag_key, reads, key_texts):
        return ""
    return _for_the_turned_on(ck, plan, turned, frozenset(gone))


def _refuse_key_left(ck: _Checkout, plan: Plan, cuts, where: str, flag_key: str, key_texts, reads) -> None:
    """Refuse at ``where`` when, with ``cuts`` made, the key is still spelled
    or a read may still ask for it."""
    left = _key_spelled_after(ck, plan, cuts, flag_key, key_texts)
    if left:
        raise Refused(where, f"the flag's key is still spelled in the checkout after this run's cuts, so the fixture stub that answers its read may still be needed ({left})")
    unproven = _read_of_another_key_unproven(ck, cuts, flag_key, reads)
    if unproven:
        raise Refused(where, f"a flag read in the checkout is not proven to ask for another key (a variable key, a method group, a delegate, nameof or a reflection string), so the fixture stub that answers this key may still be needed ({unproven})")


def late_key_check(check: LateKeyCheck) -> tuple[str, str] | None:
    """``(path, reason)`` when the final files do not hold the proof ``check``
    stands for: the same two questions as the plan asks, with nothing cut."""
    try:
        _refuse_key_left(_Checkout(check.repo_dir), Plan(), {}, check.path, check.flag_key, set(check.key_texts), set(check.reads))
    except Refused as refused:
        return refused.path, refused.reason
    return None


def _reads_of_the_key(ck: _Checkout, reads: set[str], spellings: set[str]) -> dict[str, list[tuple[int, int]]]:
    """path -> the byte span of each call of a read method whose first argument
    spells the key: what a later pass folds, or a stub it deletes."""
    wanted = {t.replace(" ", "") for t in spellings}
    names = re.compile(r"\b(?:" + "|".join(sorted(map(re.escape, reads))) + r")\b") if reads else None
    found: dict[str, list[tuple[int, int]]] = {}
    for path in ck.paths:
        if names is None or not names.search(ck.text[path]):
            continue
        root = syntax._parse(ck.text[path], "csharp")
        if root.has_error:
            continue
        for node in _walk(root):
            function = node.child_by_field_name("function") if node.type == "invocation_expression" else None
            if function is None:
                continue
            name = function.child_by_field_name("name") if function.type != "identifier" else function
            arguments = node.child_by_field_name("arguments")
            first = arguments.named_children[0] if arguments is not None and arguments.named_children else None
            if _text(name) in reads and first is not None and "".join(_text(first).split()) in wanted:
                found.setdefault(path, []).append((node.start_byte, node.end_byte))
    return found


def _in_file(data: bytes, spans: Iterable[tuple[int, int]]) -> list[tuple[int, int]]:
    """``spans`` of a text read through universal newlines, as spans of the
    file's bytes ``data``, which may end its lines in CRLF."""
    # Where each CRLF's line feed stands in the text as it was read.
    ends = [found.start() - before for before, found in enumerate(re.finditer(rb"\r\n", data))]
    return [(start + bisect_left(ends, start), end + bisect_left(ends, end)) for start, end in spans]


def _comment_spans(file: Path, raw: bytes) -> list[tuple[int, int]]:
    """The bytes of ``raw`` that are plainly a comment, which runs nothing: the
    comment nodes of a C# file that parses, outside every ``#if``, and the
    ``--`` lines at the head of a ``.sql`` file, before which no string or
    block comment can have opened."""
    if file.suffix.lower() == ".sql":
        end = 0
        for number, line in enumerate(raw.splitlines(keepends=True)):
            body = (line.removeprefix(b"\xef\xbb\xbf") if number == 0 else line).strip()
            if body and not body.startswith(b"--"):
                break
            end += len(line)
        return [(0, end)]
    if file.suffix.lower() != ".cs":
        return []
    try:
        root = syntax._parse(raw.decode("utf-8"), "csharp")
    except UnicodeDecodeError:
        return []
    if root.has_error:
        return []
    conditional: set[int] = set()
    depth = 0
    for row, line in enumerate(raw.split(b"\n")):
        directive = re.match(rb"(?:\xef\xbb\xbf)?\s*#\s*(if|endif)\b", line)
        if directive is not None:
            depth += 1 if directive[1] == b"if" else -1
        if depth > 0:
            conditional.add(row)
    return [
        (node.start_byte, node.end_byte)
        for node in _walk(root)
        if node.type == "comment" and node.start_point[0] not in conditional
    ]


def _key_spelled_after(ck: _Checkout, plan: Plan, cuts: dict[str, list[tuple[int, int]]], flag_key: str, key_texts: set[str]) -> str:
    """Where (``path:line``; ``""`` for nowhere) a file of the checkout, with
    the plan's cuts made, still spells the key's literal or a constant's name
    outside a comment (the constant's declaration aside)."""
    from flag_cleanup import csharp_residue

    names = {t.split(".")[-1] for t in key_texts if not t.startswith('"')}
    literal = re.compile(rf"(?<![\w-]){re.escape(flag_key)}(?![\w-])", re.I)
    words = [re.compile(rf"(?<![\w@]){re.escape(n)}(?!\w)", re.I) for n in sorted(names)]
    declaration = [re.compile(rf"\bconst\b[^;\n]*\b{re.escape(n)}\b\s*=\s*[^;\n]*;", re.I) for n in sorted(names)]
    whole = {str(Path(p).resolve()) for p in plan.files}
    cut_at = {str(Path(p).resolve()): v for p, v in cuts.items()}
    for file in csharp_residue._text_files(ck.repo_dir):
        if str(file.resolve()) in whole:
            continue
        try:
            raw = file.read_bytes()
        except OSError:
            return _relative(ck, str(file))
        if len(raw) > 5_000_000 or b"\0" in raw[:4096]:
            continue
        everywhere = raw.decode("utf-8", "replace")
        if not (literal.search(everywhere) or any(w.search(everywhere) for w in words)):
            continue
        # Blanked rather than cut, so that a line number is still the file's.
        blanked = raw
        for start, end in _merged([*_in_file(raw, cut_at.get(str(file.resolve()), [])), *_comment_spans(file, raw)]):
            blanked = blanked[:start] + re.sub(rb"[^\r\n]", b" ", blanked[start:end]) + blanked[end:]
        text = blanked.decode("utf-8", "replace")
        for pattern in declaration:
            text = pattern.sub(lambda m: "\n" * m[0].count("\n"), text)
        found = literal.search(text) or next(filter(None, (w.search(text) for w in words)), None)
        if found:
            return f"{_relative(ck, str(file))}:{text[: found.start()].count(chr(10)) + 1}"
    return ""


def _read_of_another_key_unproven(ck: _Checkout, cuts: dict[str, list[tuple[int, int]]], flag_key: str, reads: set[str]) -> str:
    """Where (``path:line``; ``""`` for nowhere) some call of a read method in the checkout (bin/ and obj/ too)
    may still ask for the key: every call must pass a string literal, or a
    constant resolved to one, that differs from the key (case-insensitively),
    be a call the plan cuts, or be a platform logger call
    (``ILogger.IsEnabled(LogLevel...)``). An interpolation, a concatenation, a
    variable or a method call as the key keeps the stub. No read of the key at
    all: a call on a mock the test makes itself (:func:`_own_mock`), one whose
    result is only configured (``x.IsEnabled(k).Returns(v)``), and one handed a
    value that is no string (:func:`_no_string`)."""
    if not reads:
        return ""

    def at(file: Path, node: Node) -> str:
        return f"{_relative(ck, str(file))}:{_line(node)}"

    occurrence = re.compile(r"(?<![\w@])(?:" + "|".join(sorted(map(re.escape, reads))) + r")(?!\w)")
    root = Path(source_index.checkout_root(ck.repo_dir))
    files = [Path(p) for p in ck.paths]
    seen = {str(f.resolve()) for f in files}
    for current, dirs, names in os.walk(root):
        dirs[:] = [d for d in dirs if d not in (".git", "node_modules")]
        if Path(current).name in ("bin", "obj") or any(part in ("bin", "obj") for part in Path(current).relative_to(root).parts):
            for name in names:
                if name.endswith(".cs") and str((Path(current) / name).resolve()) not in seen:
                    files.append(Path(current) / name)
    cut_at = {str(Path(p).resolve()): v for p, v in cuts.items()}
    for file in files:
        key = str(file.resolve())
        text = ck.text.get(str(file))
        if text is None:
            try:
                text = file.read_text(encoding="utf-8", errors="replace")
            except OSError:
                return _relative(ck, str(file))
        if not occurrence.search(text):
            continue
        tree = syntax._parse(text, "csharp")
        data = text.encode("utf-8")
        spans = _merged(cut_at.get(key, []))
        for node in _walk(tree):
            if node.type != "invocation_expression":
                continue
            function = node.child_by_field_name("function")
            if function is None:
                continue
            target = function.child_by_field_name("name") if function.type == "member_access_expression" else function
            if target is not None and target.type == "generic_name":
                target = target.named_children[0]
            if target is None or _text(target) not in reads:
                continue
            if any(s0 <= node.start_byte and node.end_byte <= e0 for s0, e0 in spans):
                continue
            arguments = node.child_by_field_name("arguments")
            first = arguments.named_children[0] if arguments is not None and arguments.named_children else None
            value = first.named_children[0] if first is not None and first.named_children else None
            if value is not None and value.type in ("string_literal", "verbatim_string_literal"):
                if (_first_string(value) or "").lower() != flag_key.lower():
                    continue
                return at(file, node)
            if value is not None and value.type in ("identifier", "member_access_expression"):
                resolved = _resolved_constant(ck, value)
                if resolved is not None:
                    if resolved.lower() != flag_key.lower():
                        continue
                    return at(file, node)
            receiver = function.child_by_field_name("expression") if function.type == "member_access_expression" else None
            if receiver is not None and receiver.type == "identifier" and _platform_logger(ck, receiver, node, text):
                continue
            if str(file) in ck.text and (_configured(ck, node) or _own_mock(ck, _verified(receiver)) or _no_string(ck, value, text)):
                continue
            return at(file, node)
        # every other occurrence of a read's name: a method group, a delegate,
        # ``nameof``, a reflection string. Only a method's own declaration and a
        # call (judged above) are no read.
        for node in _walk(tree):
            if node.type == "identifier" and _text(node) in reads:
                if any(s0 <= node.start_byte and node.end_byte <= e0 for s0, e0 in spans):
                    continue
                if _declares(node) or _is_callee(node) or str(file) in ck.text and _is_property(ck, node):
                    continue
                return at(file, node)
            if node.type in _STRING_NODES and any(r in _text(node) for r in reads):
                if any(s0 <= node.start_byte and node.end_byte <= e0 for s0, e0 in spans):
                    continue
                return at(file, node)
    return ""


def _relative(ck: _Checkout, path: str) -> str:
    resolved, root = Path(path).resolve(), Path(ck.repo_dir).resolve()
    return resolved.relative_to(root).as_posix() if resolved.is_relative_to(root) else path


# -- calls that read no flag of the application's

_FRESH = re.compile(r"(?:NSubstitute\.)?Substitute\.For<[\w.]+>\(\)")
#: Fewer reads cannot break these; ``Received()`` they can.
_VERIFYING = frozenset({"DidNotReceive", "DidNotReceiveWithAnyArgs"})
_CONFIGURES = frozenset({"Returns", "ReturnsForAnyArgs"})
_LOG_LEVELS = frozenset({"Trace", "Debug", "Information", "Warning", "Error", "Critical", "None"})
_NO_STRING = frozenset({"Guid", "System.Guid", "int", "long", "LogLevel"})


def _declared_method(ck: _Checkout, name: str) -> list[Node]:
    """Every method of ``name`` the checkout declares."""
    known = ck.__dict__.setdefault("_methods_named", {})
    if name not in known:
        word = re.compile(rf"(?<![\w@.]){re.escape(name)}\s*(?:<[^<>()]*>)?\s*\(")
        known[name] = [
            node for path in ck.paths if word.search(ck.text[path])
            for node in _walk(ck.tree(path)) if node.type in ("method_declaration", "local_function_statement") and _name(node) == name
        ]
    return known[name]


def _hosts_hand_out_fresh_mocks(ck: _Checkout) -> bool:
    """Whether every ``SubstituteService`` of the checkout hands its argument
    nothing but a mock made there: the stubbed mock is then no object any other
    code made itself."""
    known = ck.__dict__.get("_fresh_mocks")
    if known is None:
        methods = _declared_method(ck, "SubstituteService")
        known = ck.__dict__["_fresh_mocks"] = bool(methods) and all(_hands_out_fresh_mocks(m) for m in methods)
    return known


def _hands_out_fresh_mocks(method: Node) -> bool:
    listed = method.child_by_field_name("parameters")
    parameters = [c for c in listed.named_children if c.type == "parameter"] if listed is not None else []
    if len(parameters) != 1:
        return False
    name = _name(parameters[0])
    made = {
        _text(n.named_children[0]) for n in _walk(method)
        if n.type == "variable_declarator" and len(n.named_children) == 2 and _FRESH.fullmatch(_text(n.named_children[1]).replace(" ", ""))
    }
    if any(_written_to(method, m) for m in made):
        return False
    uses = [n for n in _walk(method) if n.type == "identifier" and _text(n) == name and n.parent.id != parameters[0].id]
    for use in uses:
        call = use.parent
        if call.type != "invocation_expression" or call.child_by_field_name("function").id != use.id:
            return False
        if [_text(a) for a in call.child_by_field_name("arguments").named_children] not in [[m] for m in made]:
            return False
    return bool(uses)


def _written_to(scope: Node, name: str) -> bool:
    """Whether ``scope`` gives ``name`` a value other than where it is declared."""
    word = _word(name)
    for node in _walk(scope):
        if node.type == "assignment_expression" and word.search(_text(node.child_by_field_name("left"))) and not re.match(rf"{re.escape(name)}\s*\.", _text(node.child_by_field_name("left"))):
            return True
        if node.type in ("argument", "ref_expression") and re.match(r"(?:ref|out)\b", _text(node)) and word.search(_text(node)):
            return True
    return False


def _own_mock(ck: _Checkout, receiver: Node | None) -> bool:
    """Whether ``receiver`` is a local declared as ``Substitute.For<T>()`` that
    never points at anything else: not the mock a host's stub configures."""
    if receiver is None or receiver.type != "identifier":
        return False
    name = _text(receiver)
    declared = _declaration(name, receiver)
    if declared is None or declared.type != "variable_declarator" or len(declared.named_children) != 2 or _scope_of(declared) is None:
        return False
    return (
        _FRESH.fullmatch(_text(declared.named_children[1]).replace(" ", "")) is not None
        and not _written_to(_member_around(receiver), name) and "Substitute" not in ck.type_names() and _hosts_hand_out_fresh_mocks(ck)
    )


#: Where an identifier only uses what it names, as (parent, field).
_USES = frozenset({
    ("argument", None), ("argument", "name"), ("member_access_expression", "expression"), ("member_access_expression", "name"),
    ("member_binding_expression", "name"), ("binary_expression", "left"), ("binary_expression", "right"), ("prefix_unary_expression", None),
    ("postfix_unary_expression", None), ("parenthesized_expression", None), ("conditional_expression", "condition"),
    ("conditional_expression", "consequence"), ("conditional_expression", "alternative"), ("conditional_access_expression", "condition"),
    ("element_access_expression", "expression"), ("cast_expression", "value"), ("await_expression", None), ("invocation_expression", "function"),
    ("assignment_expression", "left"), ("assignment_expression", "right"), ("lambda_expression", "body"), ("arrow_expression_clause", None),
    ("return_statement", None), ("yield_statement", None), ("throw_statement", None), ("if_statement", "condition"),
    ("while_statement", "condition"), ("interpolation", None), ("expression_element", None), ("initializer_expression", None),
    ("foreach_statement", "right"), ("is_pattern_expression", "expression"), ("switch_statement", "value"), ("variable_declarator", None),
})
#: Where one declares the name in a form :func:`_written_type` reads.
_READ = frozenset({("parameter", "name"), ("variable_declarator", "name"), ("foreach_statement", "left"), ("property_declaration", "name")})


def _field_of(node: Node) -> tuple[str, str | None]:
    parent = node.parent
    return parent.type, next((parent.field_name_for_child(i) for i, c in enumerate(parent.children) if c.id == node.id), None)


def _bound_oddly(scope: Node, name: str) -> bool:
    """Whether ``scope`` mentions ``name`` as neither a plain use nor a
    declaration :func:`_written_type` reads."""
    return any(
        node.type == "implicit_parameter" and _text(node) == name
        or node.type == "identifier" and _text(node) == name and _field_of(node) not in _USES | _READ
        for node in _walk(scope)
    )


def _declaration(name: str, at: Node) -> Node | None:
    """What ``name`` means at ``at``: the innermost parameter, local or loop
    variable whose scope holds ``at``, or else the field, property or primary
    constructor parameter of the class ``at`` stands in. ``None`` when that is
    not certain: it is declared nowhere here (it may be inherited), twice in one
    scope, or the member binds the name somewhere in a form that does not read
    (:func:`_bound_oddly`)."""
    member = _member_around(at)
    if _bound_oddly(member, name):
        return None
    found: list[tuple[int, Node]] = []
    for node in _walk(member):
        if node.type == "identifier" and _text(node) == name and _field_of(node) in _READ:
            scope = _scope_of(node.parent)
            if scope is not None and _in(at, scope):
                found.append((scope.end_byte - scope.start_byte, node.parent))
    if found:
        size = min(f[0] for f in found)
        inner = [d for n, d in found if n == size]
        return inner[0] if len(inner) == 1 and not _in_directive(inner[0]) else None
    owner = _enclosing(at, tuple(_TYPES))
    body = owner.child_by_field_name("body") if owner is not None else None
    if body is None:
        return None
    held = [
        n for n in _walk(body)
        if (
            n.type == "property_declaration" and _name(n) == name
            or n.type == "variable_declarator" and n.parent.parent.type in ("field_declaration", "event_field_declaration") and _binds_name(n, name)
        ) and _enclosing(n, tuple(_TYPES)) == owner
    ]
    # A member hides a primary constructor's parameter in the class's methods,
    # but not in its initialisers: with both, neither is certain.
    held += [p for c in owner.children if c.type == "parameter_list" for p in c.named_children if p.type == "parameter" and _name(p) == name]
    return held[0] if len(held) == 1 and not _in_directive(held[0]) else None


def _in_directive(node: Node) -> bool:
    """Whether ``node`` stands under an ``#if`` inside its member."""
    while node is not None and node.type != "declaration_list":
        if node.type.startswith(("preproc_if", "preproc_el")):
            return True
        node = node.parent
    return False


def _type_parameters(at: Node) -> set[str]:
    """The type parameters the file of ``at`` declares."""
    while at.parent is not None:
        at = at.parent
    return {_text(n.child_by_field_name("name") or n) for n in _walk(at) if n.type == "type_parameter"}


def _member_around(at: Node) -> Node:
    """The member of a class ``at`` stands in, or the file's root."""
    while at.parent is not None and at.parent.type != "declaration_list":
        at = at.parent
    return at


def _scope_of(declaration: Node) -> Node | None:
    """Where the parameter, local or loop variable is in scope; ``None`` for a
    member of a class."""
    if declaration.type == "parameter":
        owner = declaration.parent.parent
        return owner if owner.type not in _TYPES else None
    if declaration.type == "foreach_statement":
        return declaration.child_by_field_name("body")
    if declaration.type != "variable_declarator":
        return None
    holder = declaration.parent.parent
    if holder.type in ("using_statement", "for_statement", "fixed_statement"):
        return holder
    if holder.type != "local_declaration_statement":
        return None
    while holder is not None and holder.type not in ("block", "switch_body", "compilation_unit"):
        holder = holder.parent
    return holder


def _known_type(name: str, at: Node) -> list[str]:
    """The type written where ``name`` is declared for ``at``
    (:func:`_declaration`), or ``[]``: not certain, not written out, or a type
    parameter goes by that name."""
    declaration = _declaration(name, at)
    if declaration is None:
        return []
    kind = (declaration.parent if declaration.type == "variable_declarator" else declaration).child_by_field_name("type")
    written = _text(kind).rstrip("?") if kind is not None else "var"
    if written in ("var", "dynamic", "object"):
        return []
    return [] if _simple(written) in _type_parameters(at) else [written]


def _binds_name(node: Node, name: str) -> bool:
    if node.type == "variable_declarator":
        first = node.named_children[0] if node.named_children else None
        return first is not None and any(n.type == "identifier" and _text(n) == name for n in _walk(first))
    if node.type == "tuple_pattern":
        return any(_text(n) == name for n in _walk(node))
    if node.type == "foreach_statement":
        return _text(node.child_by_field_name("left")) == name
    return _name(node) == name


def _verified(receiver: Node | None) -> Node | None:
    """``m`` for ``m.DidNotReceive()``; any other receiver as it is."""
    if receiver is None or receiver.type != "invocation_expression":
        return receiver
    function = receiver.child_by_field_name("function")
    if function is None or function.type != "member_access_expression" or _text(function.child_by_field_name("name")) not in _VERIFYING:
        return receiver
    return function.child_by_field_name("expression")


def _verifies_own_mock(ck: _Checkout, path: str, start: int) -> bool:
    """Whether the verification written at byte ``start`` is
    ``m.DidNotReceive().Read(...)`` on a mock the test makes itself: with the
    gate gone it is read less, never more. ``Received(1)`` could fail."""
    node = ck.tree(path).descendant_for_byte_range(start, start)
    if node is None or node.type != "identifier" or _text(node) not in _VERIFYING:
        return False
    access = node.parent
    return access.type == "member_access_expression" and access.child_by_field_name("name").id == node.id and _own_mock(ck, access.child_by_field_name("expression"))


def _extends(method: Node) -> bool:
    """Whether ``method`` is an extension method."""
    listed = method.child_by_field_name("parameters")
    first = next((c for c in listed.named_children if c.type == "parameter"), None) if listed is not None else None
    return first is not None and "this" in _modifiers(first) | {_text(c) for c in first.children}


def _type_argument(callee: Node) -> str:
    """``T`` of ``x.Name<T>``; ``""`` when it is not written."""
    generic = next((n for n in _walk(callee) if n.type == "generic_name"), None)
    listed = next((c for c in generic.named_children if c.type == "type_argument_list"), None) if generic is not None else None
    return _simple(_text(listed.named_children[0])) if listed is not None and len(listed.named_children) == 1 else ""


def _simple(written: str) -> str:
    return written.split("<")[0].rstrip("?").split(".")[-1].strip()


def _calls_looked_at(ck: _Checkout, cuts: dict[str, list[tuple[int, int]]], stubbed: set[str]) -> str:
    """Where the checkout reads ``m.ReceivedCalls()`` of a mock not shown to be
    of another type than those in ``stubbed``; ``""`` for nowhere."""
    for path in ck.paths:
        if not re.search(r"(?<!\w)ReceivedCalls\b", ck.text[path]):
            continue
        for node in _walk(ck.tree(path)):
            if node.type != "identifier" or _text(node) != "ReceivedCalls" or any(s <= node.start_byte and node.end_byte <= e for s, e in cuts.get(path, ())):
                continue
            access = node.parent
            receiver = access.child_by_field_name("expression") if access.type == "member_access_expression" else None
            if receiver is None or not _of_another_type(ck, receiver, stubbed):
                return f"{_relative(ck, path)}:{_line(node)}"
    return ""


#: Interfaces of the platform, which no flag service is.
_PLATFORM = frozenset({"ILogger", "IFormFeature", "IDistributedCache", "IMemoryCache", "IHttpClientFactory", "IHttpContextAccessor", "IConfiguration"})
_MADE = frozenset({"For", "GetDependency", "GetService", "GetRequiredService"})


def _of_another_type(ck: _Checkout, node: Node, stubbed: set[str], depth: int = 0) -> bool:
    """Whether the mock ``node`` is cannot be one of a type in ``stubbed``: the
    type it is written or made with is another one, no base of theirs."""
    if depth > 4:
        return False
    if node.type == "identifier":
        written = _known_type(_text(node), node)
        if written:
            return all(_no_base(ck, w, stubbed, node) for w in written)
        declared = _declaration(_text(node), node)
        if declared is None or declared.type != "variable_declarator" or len(declared.named_children) != 2 or _scope_of(declared) is None:
            return False
        return _of_another_type(ck, declared.named_children[1], stubbed, depth + 1) and not _written_to(_member_around(node), _text(node))
    if node.type != "invocation_expression":
        return False
    function = node.child_by_field_name("function")
    called = function.child_by_field_name("name") if function.type == "member_access_expression" else function
    if called.type == "generic_name":
        return _text(called.named_children[0]) in _MADE and _no_base(ck, _type_argument(called), stubbed, node)
    if function.type != "identifier":
        return False
    methods = _declared_method(ck, _text(function))
    owner = _enclosing(node, tuple(_TYPES))
    own = [m for m in methods if owner is not None and _in(m, owner)]
    if len(own) != 1:
        return False
    given = _given_back(own[0])
    return bool(given) and all(_of_another_type(ck, g, stubbed, depth + 1) for g in given)


def _given_back(method: Node) -> list[Node]:
    """What ``method`` returns: each arm of a ``switch``, each ``return``."""
    found = []
    for node in _walk(method):
        if node.type == "return_statement" and node.named_children or node.type == "arrow_expression_clause" and node.parent.id == method.id:
            found.append(node.named_children[0])
    values: list[Node] = []
    for value in found:
        if value.type != "switch_expression":
            values.append(value)
            continue
        arms = [n for n in _walk(value) if n.type == "switch_expression_arm"]
        values += [a.named_children[-1] for a in arms if a.named_children[-1].type != "throw_expression"]
    return values


_INTERFACE = re.compile(r"I[A-Z]\w*")


def _no_base(ck: _Checkout, written: str, stubbed: set[str], at: Node) -> bool:
    """Whether a value written ``written`` at ``at`` is of no type in
    ``stubbed``: another type of the checkout that is no base of theirs, or a
    class when they are interfaces, by their names (a mock of an interface is of
    no class but ``object``)."""
    name = _simple(written)
    if "" in stubbed or not name or name in stubbed or name in ("object", "Object", "dynamic", "var") or _means_another(ck, at, name) or name in _type_parameters(at):
        return False
    bases, all_known = _bases_of(ck, stubbed)
    if name in bases:
        return False
    if name in ck.type_names():
        return not _bases_of(ck, {name})[0] & stubbed
    if all_known:
        return True  # a package knows no type of the checkout, so it derives none from it
    return name in _PLATFORM or _INTERFACE.fullmatch(name) is None and all(_INTERFACE.fullmatch(t) for t in stubbed)


def _bases_of(ck: _Checkout, names: set[str]) -> tuple[set[str], bool]:
    """``names`` with every base they are written with, and whether the checkout
    declares them all, so that none is missing."""
    known = ck.__dict__.setdefault("_bases_of_types", {})
    key = frozenset(names)
    if key in known:
        return known[key]
    bases: set[str] = set()
    pending, complete = set(names), True
    while pending:
        current = pending.pop()
        bases.add(current)
        if current in ("IDisposable", "IAsyncDisposable"):
            continue
        declared = _types_named(ck, current)
        complete = complete and bool(declared)
        for node in declared:
            listed = next((c for c in node.children if c.type == "base_list"), None)
            pending |= {_simple(_text(b).split("(")[0]) for b in (listed.named_children if listed is not None else [])} - bases
    known[key] = (bases, complete)
    return known[key]


def _types_named(ck: _Checkout, name: str) -> list[Node]:
    known = ck.__dict__.setdefault("_types_by_name", {})
    if name not in known:
        word = re.compile(rf"\b(?:class|struct|interface|enum|record|delegate)\b[^;{{(]*?(?<![\w@]){re.escape(name)}(?!\w)")
        known[name] = [
            n for path in ck.paths if name in ck.text[path] and word.search(ck.text[path])
            for n in _walk(ck.tree(path)) if n.type in _TYPES and _name(n) == name
        ]
    return known[name]


def _configured(ck: _Checkout, call: Node) -> bool:
    """Whether ``call`` is ``x.Read(k)`` in ``x.Read(k).Returns(v)``: it says
    what a mock answers, and nothing uses what it returns itself."""
    access = call.parent
    if access.type != "member_access_expression" or access.child_by_field_name("expression").id != call.id:
        return False
    outer, name = access.parent, _text(access.child_by_field_name("name"))
    return name in _CONFIGURES and outer.type == "invocation_expression" and outer.parent.type in ("expression_statement", "lambda_expression", "arrow_expression_clause") and not any(_extends(m) for m in _declared_method(ck, name))


def _no_string(ck: _Checkout, value: Node | None, text: str) -> bool:
    """Whether the first argument is written as something other than a string:
    a matcher of another type, a level of the platform's logger, or a variable
    or a checkout type's member declared as one of :data:`_NO_STRING`."""
    if value is None or _NO_STRING & ck.type_names() or any(_means_another(ck, value, t) for t in _NO_STRING if "." not in t):
        return False
    if value.type == "invocation_expression":
        matched = re.fullmatch(r"(?:Arg\.Any|It\.IsAny)<([\w.]+)>\(\)", _text(value).replace(" ", ""))
        return matched is not None and matched.group(1) in _NO_STRING
    if value.type == "identifier":
        written = _known_type(_text(value), value)
        return bool(written) and all(w in _NO_STRING for w in written)
    if value.type != "member_access_expression":
        return False
    if _text(value.child_by_field_name("expression")) == "LogLevel":
        return _text(value.child_by_field_name("name")) in _LOG_LEVELS and "LogLevel" not in ck.type_names() and re.search(r"^\s*using\s+Microsoft\.Extensions\.Logging\s*;", text, re.M) is not None
    kinds = _value_type(ck, value)
    return bool(kinds) and all(k in _NO_STRING for k in kinds)


def _member_type(ck: _Checkout, owner: str, member: str) -> str:
    """The written type of the property ``member`` (a record's parameter
    included) of the class, record or interface ``owner``; ``""`` when it cannot
    be read. Several types may be called ``owner``: those that declare
    ``member`` agree, and each other one is built on a type of that name."""
    known = ck.__dict__.setdefault("_member_types", {})
    if (owner, member) in known:
        return known[owner, member]
    word = re.compile(rf"\b(?:class|record|interface)\s+(?:class\s+)?{re.escape(owner)}(?!\w)")
    kinds: set[str] = set()
    for path in ck.paths:
        if owner not in ck.text[path] or not word.search(ck.text[path]):
            continue
        for node in _walk(ck.tree(path)):
            if node.type not in _TYPES or _name(node) != owner:
                continue
            body = node.child_by_field_name("body")
            held = [m for m in (body.named_children if body is not None else []) if m.type in ("property_declaration", "method_declaration", "field_declaration", "event_declaration")]
            if node.type.startswith("record"):
                held += [p for c in node.children if c.type == "parameter_list" for p in c.named_children if p.type == "parameter"]
            written = [
                _text(m.child_by_field_name("type")).rstrip("?") if m.type in ("property_declaration", "parameter") else ""
                for m in held if _name(m) == member or m.type == "field_declaration" and any(n.type == "variable_declarator" and _binds_name(n, member) for n in _walk(m))
            ]
            base = next((c for c in node.children if c.type == "base_list"), None)
            built_on = {_text(b).split("<")[0].split(".")[-1] for b in (base.named_children if base is not None else [])}
            kinds |= set(written) if written else set() if owner in built_on else {""}
    known[owner, member] = kinds.pop() if len(kinds) == 1 else ""
    return known[owner, member]


def _value_type(ck: _Checkout, node: Node | None) -> list[str]:
    """The simple types ``x`` or ``x.Y.Z`` is written with; ``[]`` when one is not
    known."""
    if node is not None and node.type == "identifier":
        return _known_type(_text(node), node)
    if node is None or node.type != "member_access_expression":
        return []
    found = [_member_type(ck, w, _text(node.child_by_field_name("name"))) for w in _value_type(ck, node.child_by_field_name("expression"))]
    return found if all(found) else []


def _is_property(ck: _Checkout, node: Node) -> bool:
    """Whether ``node``, a spelling of a read's name, is a ``bool`` property's:
    its declaration, or ``x.Y.Name`` on a value of a type declaring it so. A
    method of the name, unlike it, would be handed on as a read."""
    parent = node.parent
    if parent.type == "property_declaration":
        return parent.child_by_field_name("name").id == node.id and _text(parent.child_by_field_name("type")) == "bool"
    if parent.type != "member_access_expression" or parent.child_by_field_name("name").id != node.id:
        return False
    owners = _value_type(ck, parent.child_by_field_name("expression"))
    return bool(owners) and all(_member_type(ck, o, _text(node)) == "bool" for o in owners)


def _declares(node: Node) -> bool:
    parent = node.parent
    return parent is not None and parent.type in ("method_declaration", "local_function_statement") and parent.child_by_field_name("name") is not None and parent.child_by_field_name("name").id == node.id


def _is_callee(node: Node) -> bool:
    """``node`` is the method name of a plain call (``a.N(...)``, ``N(...)``)."""
    name = node
    if name.parent is not None and name.parent.type == "generic_name":
        name = name.parent
    held = name
    parent = name.parent
    if parent is not None and parent.type == "member_access_expression" and parent.child_by_field_name("name") is not None and parent.child_by_field_name("name").id == name.id:
        held = parent
    call = held.parent
    return call is not None and call.type == "invocation_expression" and call.child_by_field_name("function") is not None and call.child_by_field_name("function").id == held.id



def _resolved_constant(ck: _Checkout, value: Node) -> str | None:
    """The string a key argument names, through its qualifier to exactly one
    declaration: the simple name is declared once in the whole checkout, as a
    ``const string`` initialised by one string literal, in the class the
    qualifier names (or, unqualified, the class the call is in); or it is
    qualified by the one type of that name (:func:`_qualified_constant`).
    Otherwise ``None``."""
    spelled = _text(value)
    name = spelled.split(".")[-1]
    qualifier = spelled.split(".")[-2] if "." in spelled else None
    if qualifier is not None:
        if _means_another(ck, value, qualifier.strip()):
            return None
        known = _qualified_constant(ck, qualifier.strip(), name.strip())
        if known is not None:
            return known
    word = _word(name)
    found: list[tuple[Node, str, Node]] = []
    for path in ck.paths:
        if not word.search(ck.text[path]):
            continue
        for node in _walk(ck.tree(path)):
            named = None
            if node.type == "variable_declarator" and node.named_children and _text(node.named_children[0]) == name:
                named = node
            elif node.type in ("property_declaration", "method_declaration", "parameter", "enum_member_declaration", "local_function_statement") \
                    and node.child_by_field_name("name") is not None and _text(node.child_by_field_name("name")) == name:
                named = node
            elif node.type in _TYPES and node.child_by_field_name("name") is not None and _text(node.child_by_field_name("name")) == name:
                named = node
            if named is not None:
                found.append((named, path, named))
    if len(found) != 1:
        return None
    declarator = found[0][0]
    if declarator.type != "variable_declarator" or declarator.parent is None or declarator.parent.type != "variable_declaration":
        return None
    field = declarator.parent.parent
    if field is None or field.type != "field_declaration" or "const" not in _modifiers(field):
        return None
    kind = declarator.parent.child_by_field_name("type")
    literal = declarator.named_children[-1] if len(declarator.named_children) == 2 else None
    if kind is None or _text(kind) != "string" or literal is None or literal.type not in ("string_literal", "verbatim_string_literal"):
        return None
    owner = _enclosing(field, _TYPES)
    if owner is None:
        return None
    here = _enclosing(value, _TYPES)
    expected = qualifier if qualifier is not None else (_name(here) if here is not None else None)
    if expected is None or expected != _name(owner):
        return None
    return _first_string(literal)


def _qualified_constant(ck: _Checkout, qualifier: str, name: str) -> str | None:
    """The string ``qualifier.name`` is: ``qualifier`` is the one type of that
    name in the checkout and declares ``name`` as a ``const string`` of one
    literal. What else is called ``name`` does not matter."""
    constants = ck.__dict__.setdefault("_constants_of", {})
    if qualifier not in constants:
        owners = _types_named(ck, qualifier)
        found: dict[str, str | None] = {}
        body = owners[0].child_by_field_name("body") if len(owners) == 1 else None
        for member in body.named_children if body is not None else ():
            if member.type != "field_declaration" or "const" not in _modifiers(member):
                continue
            declaration = next((c for c in member.named_children if c.type == "variable_declaration"), None)
            if declaration is None or _text(declaration.child_by_field_name("type")) != "string":
                continue
            for declarator in declaration.named_children[1:]:
                if len(declarator.named_children) == 2 and declarator.named_children[1].type in ("string_literal", "verbatim_string_literal"):
                    # Twice in one class is a conditional block: which one counts is not known.
                    spelled = _text(declarator.named_children[0])
                    found[spelled] = None if spelled in found else _first_string(declarator.named_children[1])
        constants[qualifier] = found
    return constants[qualifier].get(name)


def _is_type_itself(ck: _Checkout, name: str, target: str) -> bool:
    """Whether ``using name = target;`` names the one type called ``name``."""
    declared = _types_named(ck, name)
    if len(declared) != 1:
        return False
    parts, node, root = [name], declared[0].parent, declared[0]
    while node is not None:
        if node.type in (*_TYPES, "namespace_declaration"):
            parts.insert(0, _text(node.child_by_field_name("name")))
        root, node = node, node.parent
    parts = [_text(n.child_by_field_name("name")) for n in _walk(root) if n.type == "file_scoped_namespace_declaration"] + parts
    return "".join(target.split()).removeprefix("global::") == ".".join(parts)


def _means_another(ck: _Checkout, value: Node, qualifier: str) -> bool:
    """Whether something in the file ``value`` stands in, or a ``global using``,
    may give ``qualifier`` a meaning other than the type of that name: an alias,
    a parameter, a local, a member."""
    aliased = ck.__dict__.setdefault("_global_aliases", None)
    if aliased is None:
        aliased = ck.__dict__["_global_aliases"] = frozenset(
            m.group(1) for t in ck.text.values() if "global" in t
            for m in re.finditer(r"\bglobal\s+using\s+(\w+)\s*=\s*([^;]*)", t) if not _is_type_itself(ck, m.group(1), m.group(2))
        )
    if qualifier in aliased:
        return True
    root = value
    while root.parent is not None:
        root = root.parent
    # One file at a time, holding its root: a freed tree's node ids come back.
    last, meant = ck.__dict__.get("_meant_in", (None, {}))
    if last is None or last != root:
        last, meant = root, {}
        ck.__dict__["_meant_in"] = (last, meant)
    if qualifier not in meant:
        meant[qualifier] = any(
            n.type == "using_directive" and (alias := re.match(rf"(?:global\s+)?using\s+{re.escape(qualifier)}\s*=\s*([^;]*)", _text(n))) is not None
            and not _is_type_itself(ck, qualifier, alias.group(1))
            or n.type == "implicit_parameter" and _text(n) == qualifier
            or n.type in _BINDERS and _binds_name(n, qualifier)
            or n.type == "identifier" and _text(n) == qualifier and n.parent.type in _OTHER_BINDERS and _field_of(n)[1] in (None, "name")
            for n in _walk(root)
        )
    return meant[qualifier]


_OTHER_BINDERS = frozenset({
    "from_clause", "join_clause", "join_into_clause", "let_clause", "query_expression", "catch_declaration", "recursive_pattern",
    "parenthesized_variable_designation", "local_function_statement", "type_parameter",
})
_BINDERS = frozenset({
    "parameter", "variable_declarator", "property_declaration", "single_variable_designation", "declaration_expression",
    "declaration_pattern", "tuple_pattern", "foreach_statement",
})


def _platform_logger(ck: _Checkout, receiver: Node, call: Node, text: str) -> bool:
    """Whether ``receiver`` is written ``ILogger``/``ILogger<T>`` from
    ``Microsoft.Extensions.Logging``: imported (or fully qualified) there, with
    no type of that name declared in the checkout."""
    if "ILogger" in ck.type_names():
        return False
    written = _written_type(_text(receiver), call)
    if not written:
        return False
    imported = re.search(r"^\s*using\s+Microsoft\.Extensions\.Logging\s*;", text, re.M) is not None
    for w in written:
        bare = re.sub(r"<.*", "", w)
        if bare.split(".")[-1] != "ILogger":
            return False
        if "." in bare and bare != "Microsoft.Extensions.Logging.ILogger":
            return False
        if "." not in bare and not imported:
            return False
    return True
